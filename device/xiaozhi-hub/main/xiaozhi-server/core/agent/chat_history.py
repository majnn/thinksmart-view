"""聊天记录落盘：按设备和模型存进 data/chat.db（SQLite），网关重启、连接断开后都还在。

原来对话只在内存里（每个模型一份，见 llm_router），连接一断就没了；发给模型时整份全发，不截断。现在：

- 每轮结束、回复被打断改写（reply_progress）、连接关闭时，把对话里新增和改过的消息同步进库（sync）。
  系统提示、工具调用示例（is_temporary）不存；"[系统提示] 已达到最大工具调用次数"这种网关自己塞的话也不存；
- 普通 HTTP 模型：新连接（或切到这个模型）时从库里载入这台设备这个模型最近 max_messages 条（load），
  每次发给模型时再按"最近 max_messages 条 + 约 max_tokens 个 token"截一个窗口（select_window）。
  窗口只从用户的话开始切，工具调用、工具结果和后面的回复跟着它那句话走，不会拆开；
- 被窗口截掉的部分在后台增量总结成一段记忆（summarize），放进系统提示的 <memory>。记忆按设备一份，
  这台设备所有普通 API 模型共用（记的是关于用户的事）；管理后台能查看、手改、清空（set_memory，马上生效）。
  只拿库里的真实对话去总结：上游 mem_local_short 把整份 dialogue 交给模型，工具调用示例（假对话）会混进记忆；
- Claude Code、Grok Bot 的上下文和记忆在它们自己的会话里（网关只发最后一句），这里只存记录给屏幕显示，
  不载入、不截断、不总结、不注入记忆；
- 清除（clear）：只清本机——删库里这台设备的记录、清空记忆、清在线连接里网关这边的对话；
  Claude Code、Grok Bot 自己的会话和记忆不碰。

配置（config.yaml 的 chat_history）：enabled、max_messages、max_tokens、summary、summary_min、summary_chars、
summary_llm（总结用哪个 LLM 条目，空则用当前模型）、display_limit。
"""

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from config.config_loader import get_project_dir
from config.logger import setup_logging

TAG = __name__
logger = setup_logging()

DEFAULTS = {
    "enabled": True,
    "max_messages": 30,     # 每次最多带最近这么多条（用户、助手、工具消息都算）
    "max_tokens": 8000,     # 再加一道 token 上限（估算值）
    "summary": True,        # 截掉的部分总结成记忆
    "summary_min": 6,       # 截掉、还没总结的攒到这么多条才总结一次，免得每轮都调一次模型
    "summary_chars": 500,   # 记忆最多多少字
    "summary_llm": "",      # 总结用哪个 LLM 条目；空 = 当前这个模型
    "display_limit": 100,   # 给屏幕显示时每个模型最多返回多少条
    "retain_messages": 300, # 每个设备+模型最多保留的已总结历史消息条数（防 eMMC 无限增长）
}
# 上下文在自己会话里的类型（本机外部 Agent 已移除，保留集合便于统一处理）
AGENT_KINDS = set()
HINT_PREFIX = "[系统提示]"
CUT_MARK = "……"  # reply_progress 给被打断的回复加的结尾
SUMMARY_BATCH = 200  # 一次最多总结这么多条（第一次上线时库里可能已经有很长的记录）
SUMMARY_PROMPT = """你负责给一个语音助手维护关于用户的长期记忆。下面给你【已有记忆】和【较早的对话】，这些对话之后不会再发给助手。
请把两者合并成新的记忆：保留用户的个人信息、偏好、正在做的事、约定和待办、聊天中得出的关键结论；去掉寒暄、重复和已经过时的内容。
用简洁的中文要点，每条一行，总共不超过 {chars} 字。只根据给你的对话内容写，不要编造，不要解释，只输出记忆本身；没有值得记的就输出"无"。"""

_db = None
_db_lock = threading.Lock()
_sync_lock = threading.RLock()
_summarizing = set()  # 正在总结的设备
_summarizing_lock = threading.Lock()


# ---------- 配置 ----------

def settings(config: Optional[dict]) -> dict:
    merged = dict(DEFAULTS)
    merged.update((config or {}).get("chat_history") or {})
    return merged


def _conn_config(conn) -> dict:
    server = getattr(conn, "server", None)
    return getattr(server, "config", None) or getattr(conn, "config", None) or {}


def device_of(conn) -> Optional[str]:
    """只给带 device-id 的连接存：没有的话只有一次性的 session_id，存了也没人能再取回来。"""
    return getattr(conn, "device_id", None) or None


def model_kind(config: dict, name: str) -> str:
    entry = (config.get("LLM") or {}).get(name)
    return entry.get("type", name) if isinstance(entry, dict) else str(name or "")


def is_agent(config: dict, name: str) -> bool:
    return model_kind(config, name) in AGENT_KINDS


# ---------- 数据库 ----------

class ChatDB:
    class _Batch:
        def __init__(self, db_obj):
            self._db = db_obj

        def __enter__(self):
            self._db._lock.acquire()
            try:
                self._db._conn.execute("BEGIN IMMEDIATE")
            except BaseException:
                self._db._lock.release()
                raise
            return self._db

        def __exit__(self, exc_type, exc, tb):
            try:
                if exc_type is None:
                    self._db._conn.execute("COMMIT")
                else:
                    self._db._conn.execute("ROLLBACK")
            finally:
                self._db._lock.release()
            return False

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._mem_cache = {}
        self._prog_cache = {}
        self._data_ver = None
        # 聊天记录和记忆只给自己看（同目录的 .config.yaml 也是 600）。先建好库文件、设好权限，
        # SQLite 新建 -wal、-shm 时照库文件的权限来；以前按默认 umask 建出来的也一并改掉
        self.path.touch(mode=0o600, exist_ok=True)
        self._private()
        try:
            self._ino = self.path.stat().st_ino
        except OSError:
            self._ino = None
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA wal_autocheckpoint=256")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device TEXT NOT NULL,
                model TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT,
                tool_calls TEXT,
                tool_call_id TEXT,
                created REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS messages_device_model ON messages (device, model, id);
            CREATE TABLE IF NOT EXISTS device_memory (
                device TEXT PRIMARY KEY,
                summary TEXT NOT NULL DEFAULT '',
                version INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT '',
                updated REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memory_progress (
                device TEXT NOT NULL,
                model TEXT NOT NULL,
                upto INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (device, model)
            );
            """
        )
        self._migrate()
        self._private()

    def _private(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(f"{self.path}{suffix}", 0o600)
            except FileNotFoundError:
                pass

    def _migrate(self) -> None:
        """早期按"设备 + 模型"各存一份记忆（memories 表）：合并成每台设备一份，进度按模型留着。"""
        if not self._conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
            return
        rows = self._conn.execute("SELECT device, model, summary, upto, updated FROM memories ORDER BY device, updated").fetchall()
        merged = {}
        self._conn.execute("BEGIN")
        for device, model, summary, upto, updated in rows:
            parts, last = merged.get(device, ([], 0))
            if summary:
                parts.append(summary)
            merged[device] = (parts, max(last, updated))
            self._conn.execute("INSERT OR REPLACE INTO memory_progress (device, model, upto) VALUES (?,?,?)",
                               (device, model, upto))
        for device, (parts, updated) in merged.items():
            self._conn.execute("INSERT OR REPLACE INTO device_memory (device, summary, version, source, updated) "
                               "VALUES (?,?,1,'summary',?)", (device, "\n".join(parts), updated))
        self._conn.execute("DROP TABLE memories")
        self._conn.execute("COMMIT")
        logger.bind(tag=TAG).info(f"记忆合并成每台设备一份：{len(merged)} 台设备")

    def _exec(self, sql: str, args=()):
        with self._lock:
            return self._conn.execute(sql, args)

    def _fetchall(self, sql: str, args=()):
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def _fetchone(self, sql: str, args=()):
        with self._lock:
            return self._conn.execute(sql, args).fetchone()

    def _execute_write(self, sql: str, args=()):
        with self._lock:
            cur = self._conn.execute(sql, args)
            return cur.lastrowid, cur.rowcount

    def insert(self, device, model, role, content, tool_calls=None, tool_call_id=None, created=None) -> int:
        lastrowid, _ = self._execute_write(
            "INSERT INTO messages (device, model, role, content, tool_calls, tool_call_id, created) VALUES (?,?,?,?,?,?,?)",
            (device, model, role, content, json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
             tool_call_id, created if created is not None else time.time()))
        return lastrowid

    def update_content(self, msg_id: int, content) -> None:
        self._execute_write("UPDATE messages SET content=? WHERE id=?", (content, msg_id))

    def delete_ids(self, ids) -> None:
        ids = list(ids)
        if not ids:
            return
        with self._lock:
            for idx in range(0, len(ids), 500):
                chunk = ids[idx:idx + 500]
                self._conn.execute(f"DELETE FROM messages WHERE id IN ({','.join('?' * len(chunk))})", chunk)

    def recent(self, device, model, limit: int) -> List[dict]:
        rows = self._fetchall(
            "SELECT id, role, content, tool_calls, tool_call_id, created FROM messages "
            "WHERE device=? AND model=? ORDER BY id DESC LIMIT ?", (device, model, int(limit)))
        return [_row(r) for r in reversed(rows)]

    def recent_display(self, device, model, limit: int) -> List[dict]:
        rows = self._fetchall(
            "SELECT id, role, content, created FROM messages "
            "WHERE device=? AND model=? AND role IN ('user', 'assistant') "
            "AND (tool_calls IS NULL OR tool_calls = '') ORDER BY id DESC LIMIT ?",
            (device, model, int(limit)),
        )
        return [{"id": r[0], "role": r[1], "content": r[2], "tool_calls": None, "created": r[3]} for r in reversed(rows)]

    def after(self, device, model, after_id: int, limit: int = None) -> List[dict]:
        sql = ("SELECT id, role, content, tool_calls, tool_call_id, created FROM messages "
               "WHERE device=? AND model=? AND id>? ORDER BY id")
        args = [device, model, int(after_id)]
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [_row(r) for r in self._fetchall(sql, args)]

    def exists(self, msg_id: int) -> bool:
        return self._fetchone("SELECT 1 FROM messages WHERE id=?", (int(msg_id),)) is not None

    def models(self, device) -> List[str]:
        return [r[0] for r in self._fetchall("SELECT DISTINCT model FROM messages WHERE device=?", (device,))]

    def batch(self):
        return self._Batch(self)

    def _sync_ext_ver_locked(self) -> None:
        r = self._conn.execute("PRAGMA data_version").fetchone()
        dv = r[0] if r else None
        if dv != self._data_ver:
            self._data_ver = dv
            self._mem_cache.clear()
            self._prog_cache.clear()

    def memory(self, device) -> dict:
        """这台设备的记忆：{summary, version, source, updated}。version 每写一次加 1（总结时据此判断期间有没有被改过）；
        source：summary（自动总结）、manual（后台手改）、cleared（被清空）。"""
        with self._lock:
            self._sync_ext_ver_locked()
            cached = self._mem_cache.get(device)
            if cached is not None:
                return dict(cached)
            r = self._conn.execute("SELECT summary, version, source, updated FROM device_memory WHERE device=?", (device,)).fetchone()
            val = {"summary": r[0], "version": r[1], "source": r[2], "updated": r[3]} if r else \
                {"summary": "", "version": 0, "source": "", "updated": None}
            self._mem_cache[device] = dict(val)
            return val

    def progress(self, device) -> Dict[str, int]:
        """每个模型的消息总结到了哪条（id）。"""
        with self._lock:
            self._sync_ext_ver_locked()
            cached = self._prog_cache.get(device)
            if cached is not None:
                return dict(cached)
            rows = self._conn.execute("SELECT model, upto FROM memory_progress WHERE device=?", (device,)).fetchall()
            val = {m: u for m, u in rows}
            self._prog_cache[device] = dict(val)
            return val

    def set_memory(self, device, summary: str, source: str, expect_version: int = None, progress: dict = None,
                   verify_ids=None) -> bool:
        """写记忆（版本加 1）和总结进度。expect_version 不为空时，记忆期间被改过（版本变了）就不写，返回 False。"""
        v_ids = sorted({int(x) for x in (verify_ids or ()) if x is not None})
        with self._lock:
            c = self._conn
            c.execute("BEGIN IMMEDIATE")
            try:
                r = c.execute("SELECT version FROM device_memory WHERE device=?", (device,)).fetchone()
                version = r[0] if r else 0
                if expect_version is not None and version != expect_version:
                    c.execute("ROLLBACK")
                    return False
                if v_ids:
                    q_marks = ",".join("?" * len(v_ids))
                    cnt_row = c.execute(
                        f"SELECT COUNT(*) FROM messages WHERE device=? AND id IN ({q_marks})",
                        (device, *v_ids),
                    ).fetchone()
                    if not cnt_row or cnt_row[0] != len(v_ids):
                        c.execute("ROLLBACK")
                        return False
                c.execute("INSERT INTO device_memory (device, summary, version, source, updated) VALUES (?,?,?,?,?) "
                          "ON CONFLICT (device) DO UPDATE SET summary=excluded.summary, version=excluded.version, "
                          "source=excluded.source, updated=excluded.updated",
                          (device, summary, version + 1, source, time.time()))
                for model, upto in (progress or {}).items():
                    c.execute("INSERT INTO memory_progress (device, model, upto) VALUES (?,?,?) "
                              "ON CONFLICT (device, model) DO UPDATE SET upto=excluded.upto", (device, model, int(upto)))
                c.execute("COMMIT")
                self._mem_cache.pop(device, None)
                if progress:
                    self._prog_cache.pop(device, None)
                return True
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def memory_devices(self) -> List[str]:
        rows = self._fetchall("SELECT device FROM device_memory UNION SELECT DISTINCT device FROM messages")
        return sorted(r[0] for r in rows)

    def clear(self, device) -> int:
        """删这台设备的记录、总结进度，记忆清空（留着那一行并把版本加 1：正在进行的总结写不回来）。"""
        with self._lock:
            c = self._conn
            c.execute("BEGIN IMMEDIATE")
            try:
                n = c.execute("DELETE FROM messages WHERE device=?", (device,)).rowcount
                c.execute("DELETE FROM memory_progress WHERE device=?", (device,))
                r = c.execute("SELECT version FROM device_memory WHERE device=?", (device,)).fetchone()
                next_ver = (int(r[0]) + 1) if (r and r[0] is not None) else 1
                c.execute(
                    "INSERT INTO device_memory(device, summary, version, source, updated) VALUES(?, '', ?, 'cleared', ?) "
                    "ON CONFLICT(device) DO UPDATE SET summary='', version=excluded.version, source='cleared', updated=excluded.updated",
                    (device, next_ver, time.time()),
                )
                c.execute("COMMIT")
                self._mem_cache.pop(device, None)
                self._prog_cache.pop(device, None)
                if n > 0:
                    try:
                        fl = c.execute("PRAGMA freelist_count").fetchone()
                        if fl and int(fl[0] or 0) > 64:
                            c.execute("VACUUM")
                            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except sqlite3.Error:
                        pass
                return n
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def clear_model(self, device: str, model: str) -> int:
        """只清这台设备在单个模型下的聊天记录与该模型总结进度。"""
        with self._lock:
            c = self._conn
            c.execute("BEGIN IMMEDIATE")
            try:
                n = c.execute("DELETE FROM messages WHERE device=? AND model=?", (device, model)).rowcount
                c.execute("DELETE FROM memory_progress WHERE device=? AND model=?", (device, model))
                c.execute("COMMIT")
                self._prog_cache.pop(device, None)
                return n
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def existing_ids(self, ids) -> set:
        id_list = [int(i) for i in ids if i is not None]
        if not id_list:
            return set()
        marks = ",".join("?" * len(id_list))
        rows = self._fetchall(f"SELECT id FROM messages WHERE id IN ({marks})", tuple(id_list))
        return {int(r[0]) for r in rows}

    def clear_memory(self, device) -> None:
        """只清记忆：总结清空，但总结进度留着，截掉的旧对话不会再被总结回来。"""
        rows = self._fetchall("SELECT model, MAX(id) FROM messages WHERE device=? GROUP BY model", (device,))
        progress = {m: int(max_id) for m, max_id in rows if max_id is not None}
        if self.memory(device)["version"] or progress:
            self.set_memory(device, "", "cleared", progress=progress)

    def prune_old(self, device: str, model: str, keep_recent: int = 300, max_id: Optional[int] = None) -> int:
        """裁剪已总结或超上限的旧消息，防止 chat.db 在 eMMC 上无限增长（绝不删 max_id 之后的未总结消息）。"""
        keep = max(1, int(keep_recent))
        row = self._fetchone(
            "SELECT id FROM messages WHERE device=? AND model=? ORDER BY id DESC LIMIT 1 OFFSET ?",
            (device, model, keep - 1),
        )
        if not row:
            return 0
        bound = int(row[0]) - 1
        if max_id is not None:
            bound = min(bound, int(max_id))
        if bound <= 0:
            return 0
        _, rowcount = self._execute_write(
            "DELETE FROM messages WHERE device=? AND model=? AND id<=?",
            (device, model, bound),
        )
        return rowcount

    def close(self) -> None:
        with self._lock:
            self._mem_cache.clear()
            self._prog_cache.clear()
            self._conn.close()


def _row(r) -> dict:
    return {"id": r[0], "role": r[1], "content": r[2], "tool_calls": json.loads(r[3]) if r[3] else None,
            "tool_call_id": r[4], "created": r[5]}


_db_auto = False


def db() -> ChatDB:
    global _db, _db_auto
    with _db_lock:
        if _db is not None and _db_auto:
            try:
                cur_ino = _db.path.stat().st_ino
            except OSError:
                cur_ino = None
            if cur_ino is not None and _db._ino is not None and cur_ino != _db._ino:
                old_db = _db
                try:
                    old_db.close()
                except Exception:
                    pass
                _db = ChatDB(old_db.path)
        if _db is None:
            _db = ChatDB(Path(get_project_dir()) / "data" / "chat.db")
            _db_auto = True
        return _db


def set_db(instance: Optional[ChatDB]) -> None:
    """测试用：换成临时库。"""
    global _db, _db_auto
    with _db_lock:
        _db = instance
        _db_auto = False


# ---------- 截断窗口 ----------

def estimate_tokens(text) -> int:
    """粗估 token：中文等非 ASCII 字符按 1 个算，ASCII 按 4 个字符 1 个算。不同模型的分词不一样，只求量级对。"""
    if not text:
        return 0
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    if text.isascii():
        return (len(text) + 3) // 4
    ascii_n = len(text.encode("ascii", "ignore"))
    wide = len(text) - ascii_n
    return wide + (ascii_n + 3) // 4


def _msg_tokens(m) -> int:
    if isinstance(m, dict):
        return estimate_tokens(m.get("content")) + estimate_tokens(m.get("tool_calls")) + 4
    c = getattr(m, "content", None)
    tc = getattr(m, "tool_calls", None)
    cached = getattr(m, "_tok_cache", None)
    if cached is not None and cached[0] is c and cached[1] is tc and tc is None:
        return cached[2]
    val = estimate_tokens(c) + estimate_tokens(tc) + 4
    if tc is None:
        try:
            m._tok_cache = (c, None, val)
        except Exception:
            pass
    return val


def select_window(messages: list, max_messages: int, max_tokens: int) -> int:
    """返回窗口从第几条开始：按"一句用户的话 + 它后面的回复、工具调用和结果"成组，从新往旧装，
    超过条数或 token 上限就停。最新的一组总是带上（哪怕它自己就超了）。messages 是 Message 或 dict。"""
    if not messages:
        return 0
    role = (lambda m: m.get("role")) if isinstance(messages[0], dict) else (lambda m: m.role)
    content = (lambda m: m.get("content")) if isinstance(messages[0], dict) else (lambda m: m.content)
    starts = [
        i for i, m in enumerate(messages)
        if role(m) == "user" and not (isinstance(content(m), str) and content(m).startswith("[系统提示]"))
    ]
    if not starts or starts[0] != 0:
        starts.insert(0, 0)
    start, count, tokens = len(messages), 0, 0
    for s in reversed(starts):
        group = messages[s:start]
        n, t = len(group), sum(_msg_tokens(m) for m in group)
        if start < len(messages) and ((max_messages > 0 and count + n > max_messages)
                                      or (max_tokens > 0 and tokens + t > max_tokens)):
            break
        start, count, tokens = s, count + n, tokens + t
    # 窗口开头不能是助手或工具消息（截出来的残组）：往后挪到第一句用户的话（[device_call] 显式标记的开场语保留）
    while (
        start < len(messages)
        and role(messages[start]) != "user"
        and not getattr(messages[start], "keep_head", False)
        and start != starts[-1]
    ):
        nxt = next((s for s in starts if s > start), None)
        if nxt is None:
            break
        start = nxt
    return start


# ---------- 载入、同步 ----------

def _storable(m) -> bool:
    if m.role == "system" or m.is_temporary:
        return False
    if m.role == "user" and isinstance(m.content, str) and m.content.startswith(HINT_PREFIX):
        return False
    return True


def load(conn, dialogue, name: str) -> None:
    """把这台设备这个模型的记录接到对话上（新连接、第一次切到这个模型时调用）。"""
    from core.utils.dialogue import Message

    config = _conn_config(conn)
    cfg = settings(config)
    device = device_of(conn)
    if not cfg["enabled"] or not device or not name:
        return
    with _sync_lock:
        if getattr(dialogue, "chat_key", None) == (device, name):
            return
        if is_agent(config, name):
            dialogue.chat_key = (device, name)
            dialogue.chat_ids = set()
            return  # 只存不载入
        dialogue.window = (int(cfg["max_messages"]), int(cfg["max_tokens"]))
        try:
            rows = db().recent(device, name, max(int(cfg["max_messages"]), 1))
        except Exception as e:
            logger.bind(tag=TAG).error(f"读取聊天记录失败: {type(e).__name__}")
            return
        while rows and rows[0]["role"] != "user":
            rows.pop(0)
        dialogue.chat_key = (device, name)
        dialogue.chat_ids = set()
        loaded = []
        today_ymd = time.strftime("%Y-%m-%d")
        for r in rows:
            m = Message(role=r["role"], content=r["content"], tool_calls=r["tool_calls"], tool_call_id=r["tool_call_id"])
            m.db_id, m.db_content, m.db_created = r["id"], r["content"], r.get("created")
            if m.role == "user" and isinstance(m.db_created, (int, float)) and m.db_created > 0:
                try:
                    lt = time.localtime(float(m.db_created))
                    ymd = time.strftime("%Y-%m-%d", lt)
                    m._turn_hm = time.strftime("%H:%M", lt) if ymd == today_ymd else time.strftime("%m-%d %H:%M", lt)
                except Exception:
                    pass
            dialogue.chat_ids.add(r["id"])
            loaded.append(m)
        # 接在系统提示和示例后面（顺序其实无所谓：发给模型时系统提示、示例、对话分三段取）
        dialogue.dialogue[:] = [m for m in dialogue.dialogue if not _storable(m)] + loaded + \
            [m for m in dialogue.dialogue if _storable(m)]
        if loaded:
            logger.bind(tag=TAG).info(f"设备 {device} 模型 {name}：载入 {len(loaded)} 条聊天记录")


def sync(conn, dialogue=None) -> None:
    """把对话里新增、改过、删掉的消息同步进库。"""
    if not settings(_conn_config(conn))["enabled"]:
        return
    dialogue = dialogue or getattr(conn, "dialogue", None)
    key = getattr(dialogue, "chat_key", None)
    if not key:
        return
    device, name = key
    with _sync_lock:
        try:
            store = db()
            storable_msgs = [m for m in list(dialogue.dialogue) if _storable(m)]
            prog_id = int(store.progress(device).get(name, 0) or 0)
            probe_last = 0
            probe_ids = set()
            has_changes = False
            for m in storable_msgs:
                mid = getattr(m, "db_id", None)
                if mid is None or (mid < probe_last and mid > prog_id) or m.content != getattr(m, "db_content", None):
                    has_changes = True
                    break
                if mid > probe_last:
                    probe_last = mid
                probe_ids.add(mid)
            if not has_changes and not (dialogue.chat_ids - probe_ids):
                return
            with store.batch():
                last_id = 0
                present = set()
                for m in storable_msgs:
                    msg_id = getattr(m, "db_id", None)
                    if msg_id is None:
                        ts = getattr(m, "db_created", None)
                        if ts is None:
                            ts = time.time()
                        m.db_id = store.insert(
                            device, name, m.role, m.content, m.tool_calls, m.tool_call_id, created=ts
                        )
                        m.db_content = m.content
                        m.db_created = ts
                        dialogue.chat_ids.add(m.db_id)
                    elif msg_id < last_id and msg_id > prog_id:
                        # 跨轮延迟返回的工具消息插入到了已落库消息之前：重插后续未总结消息以保证 ORDER BY id 与内存顺序一致
                        ts = getattr(m, "db_created", None)
                        m.db_id = store.insert(
                            device, name, m.role, m.content, m.tool_calls, m.tool_call_id, created=ts
                        )
                        m.db_content = m.content
                        dialogue.chat_ids.add(m.db_id)
                    elif m.content != getattr(m, "db_content", None):
                        store.update_content(msg_id, m.content)
                        m.db_content = m.content
                    if m.db_id is not None and m.db_id > last_id:
                        last_id = m.db_id
                    present.add(m.db_id)
                gone = dialogue.chat_ids - present
                if gone:
                    store.delete_ids(gone)
                    dialogue.chat_ids -= gone
        except Exception as e:
            logger.bind(tag=TAG).error(f"保存聊天记录失败: {type(e).__name__}")


def sync_all(conn) -> None:
    """连接关闭时：这个连接里每个模型的对话都同步一遍。"""
    st = getattr(conn, "hub_route", None) or {}
    seen = set()
    for d in [getattr(conn, "dialogue", None)] + list((st.get("dialogues") or {}).values()):
        if d is not None and id(d) not in seen:
            seen.add(id(d))
            sync(conn, d)


# ---------- 记忆 ----------
# 记的是"关于用户"的事，同一台设备的所有普通 API 模型共用一份（切模型后也知道）；Claude Code、Grok Bot 不总结、不注入。
# 记录本身仍按设备 + 模型分开存、分开截窗口；总结进度按模型记（memory_progress），一次总结把各模型截掉的部分一起合进去。
# 同一台设备同一时间只跑一个总结（_summarizing 按设备）；写回时比对版本，期间被后台手改或清除过就丢弃这次结果。

def memory_for(conn) -> str:
    key = getattr(getattr(conn, "dialogue", None), "chat_key", None)
    config = _conn_config(conn)
    if not key or not settings(config)["summary"] or is_agent(config, key[1]):
        return ""
    try:
        return db().memory(key[0])["summary"]
    except Exception as e:
        logger.bind(tag=TAG).error(f"读取记忆失败: {e}")
        return ""


def _transcript(rows: List[dict]) -> str:
    lines, model = [], None
    for r in rows:
        if r.get("model") != model:
            model = r.get("model")
            lines.append(f"（和 {model} 的对话）")
        content = _display_text(r["content"]) if r["role"] in ("user", "assistant") else (r["content"] or "")
        if r["role"] == "user":
            lines.append(f"用户：{content}")
        elif r["role"] == "assistant" and r["tool_calls"]:
            names = "、".join(((c.get("function") or {}).get("name") or "") for c in r["tool_calls"] if isinstance(c, dict))
            lines.append(f"助手调用了工具：{names}")
        elif r["role"] == "assistant":
            lines.append(f"助手：{content}")
        elif r["role"] == "tool":
            lines.append(f"工具结果：{content[:300]}")
    return "\n".join(lines)


def pending_summary(device: str, cfg: dict, config: dict):
    """各普通 API 模型被窗口截掉、还没总结的消息：(rows（带 model，按模型再按 id 排）, 已有记忆)。"""
    store = db()
    mem = store.memory(device)
    progress = store.progress(device)
    batch = []
    for name in sorted(store.models(device)):
        if is_agent(config, name):
            continue
        rows = store.after(
            device, name, progress.get(name, 0),
            limit=SUMMARY_BATCH + max(int(cfg["max_messages"]) * 2, 60),
        )
        start = select_window(rows, int(cfg["max_messages"]), int(cfg["max_tokens"]))
        batch += [{**r, "model": name} for r in rows[:start]]
    if len(batch) > SUMMARY_BATCH:
        cut = SUMMARY_BATCH
        while cut > 0 and batch[cut]["role"] != "user" and batch[cut]["model"] == batch[cut - 1]["model"]:
            cut -= 1
        batch = batch[:cut if cut > 0 else SUMMARY_BATCH]
    return batch, mem


def _looks_like_error(text: str) -> bool:
    """有的模型（上游的 AliBL、Dify 等）出错时不抛异常，而是输出一句【……异常】这样的提示。
    总结结果是一行用【】整个括起来的话，或以"异常】"结尾，就当成出错，不能拿它替换记忆。"""
    if text.startswith("【") and text.endswith("】") and "\n" not in text:
        return True
    return text.endswith("异常】")


def summarize_now(llm, device: str, cfg: dict, config: dict) -> bool:
    """同步执行一次总结。返回有没有更新记忆。"""
    rows, mem = pending_summary(device, cfg, config)
    if not rows:
        return False
    prompt = (f"【已有记忆】\n{mem['summary'] or '无'}\n\n【较早的对话】\n{_transcript(rows)}")
    sys_p = SUMMARY_PROMPT.format(chars=cfg["summary_chars"])
    text = ""
    try:
        from core.utils import mac_failover as _mf
        pri_t = _mf._target(getattr(llm, "base_url", ""))
        _, def_t = _mf._default_llm_info(config)
        is_mac_pri = bool(pri_t and def_t and pri_t == def_t and _mf.has_backup("llm"))
    except Exception:
        _mf = None
        is_mac_pri = False
    if is_mac_pri and _mf.use_backup("llm"):
        bak_llm = _mf.backup_llm()
        if bak_llm is not None:
            try:
                text = (bak_llm.response_no_stream(sys_p, prompt) or "").strip()
            except Exception:
                text = ""
        if not text:
            text = llm.response_no_stream(sys_p, prompt)
            if text and not _looks_like_error(text):
                _mf.note_ok("llm")
    else:
        try:
            text = llm.response_no_stream(sys_p, prompt)
            if is_mac_pri and text and not _looks_like_error(text):
                _mf.note_ok("llm")
        except Exception as sum_exc:
            if is_mac_pri and _mf._llm_failover_worthy(sum_exc):
                _mf.mark_failed("llm", type(sum_exc).__name__)
                bak_llm = _mf.backup_llm()
                if bak_llm is not None:
                    text = bak_llm.response_no_stream(sys_p, prompt)
                else:
                    raise
            else:
                raise
    text = (text or "").strip()
    if not text:
        return False
    if _looks_like_error(text):
        logger.bind(tag=TAG).warning(f"设备 {device}：总结用的模型返回了出错提示（{len(text)} 字），保留原来的记忆")
        return False
    if text in ("无", "无。"):
        text = mem["summary"]
    limit = int(cfg["summary_chars"]) * 2
    store = db()
    progress = {}
    for r in rows:
        progress[r["model"]] = max(progress.get(r["model"], 0), r["id"])
    row_ids = [r["id"] for r in rows]
    if not store.exists(row_ids[-1]):
        return False  # 这批记录已被清除
    if not store.set_memory(
        device, text[:limit], "summary", expect_version=mem["version"], progress=progress, verify_ids=row_ids
    ):
        logger.bind(tag=TAG).info(f"设备 {device}：总结期间记忆被修改或清除，这次的结果不要了")
        return False
    keep_n = max(int(cfg.get("retain_messages", 300)), int(cfg["display_limit"]), int(cfg["max_messages"]))
    for m_name, upto_id in progress.items():
        store.prune_old(device, m_name, keep_recent=keep_n, max_id=upto_id)
    logger.bind(tag=TAG).info(f"设备 {device}：总结了 {len(rows)} 条较早的对话（{'、'.join(progress)}），记忆 {len(text)} 字")
    return True


def maybe_summarize(conn) -> None:
    """一轮结束后：截掉的旧对话攒够了，就在后台总结一次。"""
    key = getattr(getattr(conn, "dialogue", None), "chat_key", None)
    config = _conn_config(conn)
    cfg = settings(config)
    if not key:
        return
    if not cfg["summary"] or is_agent(config, key[1]):
        try:
            keep_n = max(int(cfg.get("retain_messages", 300)), int(cfg["display_limit"]), int(cfg["max_messages"]))
            db().prune_old(key[0], key[1], keep_recent=keep_n, max_id=None)
        except Exception:
            pass
        return
    device = key[0]
    with _summarizing_lock:
        if device in _summarizing:
            return
        _summarizing.add(device)

    def run():
        try:
            rows, _ = pending_summary(device, cfg, config)
            if len(rows) < int(cfg["summary_min"]):
                return
            llm = _summary_llm(conn, key[1], cfg)
            if llm is not None:
                summarize_now(llm, device, cfg, config)
        except Exception as e:
            logger.bind(tag=TAG).error(f"总结聊天记录失败: {type(e).__name__}")
        finally:
            try:
                hard_cap = max(int(cfg.get("retain_messages", 300)) * 4, int(cfg["display_limit"]) * 4, 1200)
                db().prune_old(device, key[1], keep_recent=hard_cap, max_id=None)
            except Exception:
                pass
            with _summarizing_lock:
                _summarizing.discard(device)

    threading.Thread(target=run, name="chat-summary", daemon=True).start()


def set_memory(device: str, summary: str, expect_version: int = None):
    """管理后台手改记忆：马上生效（每次请求都从库里读），正在进行的总结写不回来。

    expect_version：打开编辑时的版本；期间自动总结更新过就不保存。返回 (保存了没有, 现在的记忆)。"""
    summary = (summary or "").strip()
    ok = db().set_memory(device, summary, "manual" if summary else "cleared", expect_version=expect_version)
    if ok:
        logger.bind(tag=TAG).info(f"设备 {device}：记忆已在管理后台{'修改' if summary else '清空'}（{len(summary)} 字）")
    return ok, db().memory(device)


def describe_memories(config: dict) -> list:
    """管理后台用：每台存过记录或记忆的设备，[{device, memory, models: [{entry, label, count, agent}]}]。"""
    from core.agent import llm_router

    store = db()
    out = []
    for device in store.memory_devices():
        counts = store._fetchall("SELECT model, COUNT(*) FROM messages WHERE device=? GROUP BY model", (device,))
        out.append({"device": device, "memory": store.memory(device),
                    "models": [{"entry": m, "label": llm_router.model_label(m), "count": n, "agent": is_agent(config, m)}
                               for m, n in counts]})
    return out


def _summary_llm(conn, name: str, cfg: dict):
    from core.agent import llm_router

    target = cfg.get("summary_llm") or name
    config = _conn_config(conn)
    if is_agent(config, target) or not llm_router.model_ready(config, target):
        return None
    return llm_router.get_instance(conn, target)


# ---------- 显示 ----------

def _display_text(content) -> str:
    """用户的话可能是带说话人的 JSON（{"speaker", "content"}），只取正文。"""
    text = content if isinstance(content, str) else str(content or "")
    if text.startswith("{") and text.endswith("}"):
        try:
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("content"), str):
                return data["content"]
        except ValueError:
            pass
    return text


def history(device: str, limit: int, models: List[str] = None) -> Dict[str, list]:
    """给屏幕显示的记录：{模型: [{id, role, text, time, interrupted}]}，只有用户的话和助手的回复。"""
    from core.utils.textUtils import check_emoji

    store = db()
    out = {}
    for name in models or store.models(device):
        items = []
        # 优先仅查询无 tool_calls 的 user/assistant 行，免扫大体积 tool JSON
        rows_iter = (
            store.recent_display(device, name, limit + 16)
            if hasattr(store, "recent_display")
            else store.recent(device, name, limit * 3)
        )
        for r in rows_iter:
            if r["role"] not in ("user", "assistant") or r["tool_calls"]:
                continue
            text = _display_text(r["content"])
            if not text or text.startswith(HINT_PREFIX):
                continue
            interrupted = r["role"] == "assistant" and text.endswith(CUT_MARK)
            if r["role"] == "assistant":
                text = check_emoji(text).strip()
                if interrupted and text != CUT_MARK:
                    text = text[:-len(CUT_MARK)]
            items.append({"id": r["id"], "role": "user" if r["role"] == "user" else "bot", "text": text,
                          "time": r["created"], "interrupted": interrupted})
        if items:
            out[name] = items[-limit:]
    return out


# ---------- 清除 ----------

def _clear_dialogue(dialogue) -> None:
    with _sync_lock:
        dialogue.dialogue[:] = [m for m in dialogue.dialogue if not _storable(m)]
        if getattr(dialogue, "chat_key", None):
            dialogue.chat_ids = set()


def clear_dialogues(connections, model: Optional[str] = None) -> None:
    """清在线连接里网关这边各模型的对话（留系统提示和示例）。Claude Code、Grok Bot 自己的会话不碰。"""
    from core.utils import reply_progress, turn_gen
    for conn in connections:
        turn_gen.bump(conn)
        st = getattr(conn, "hub_route", None) or {}
        dialogues = [getattr(conn, "dialogue", None)] + list((st.get("dialogues") or {}).values())
        for d in dialogues:
            if d is not None:
                key = getattr(d, "chat_key", None)
                if model and key and key[1] != model:
                    continue
                _clear_dialogue(d)
        with reply_progress._lock:
            reply_turns = getattr(conn, "reply_turns", None)
            if reply_turns:
                for t in reply_turns.values():
                    if isinstance(t, dict):
                        t_dlg = t.get("dialogue")
                        t_key = getattr(t_dlg, "chat_key", None) if t_dlg is not None else None
                        if model and t_key and t_key[1] != model:
                            continue
                        t["drop"] = True
                        t["interrupted"] = True


def reconcile_online(conn, dialogue, model_name: str = "") -> None:
    """热重载后核对在线对话缓存：若库里对应消息已被外部后台清空或恢复覆盖，则从 chat.db 重新装载。"""
    if dialogue is None:
        return
    key = getattr(dialogue, "chat_key", None)
    if key is None:
        if model_name:
            load(conn, dialogue, model_name)
        return
    ids = getattr(dialogue, "chat_ids", None)
    if not ids:
        return
    try:
        store = db()
        alive = store.existing_ids(ids)
        tail = store.recent(key[0], key[1], 1) if hasattr(store, "recent") else None
    except Exception:
        return
    last_mem = next((m for m in reversed(getattr(dialogue, "dialogue", ())) if _storable(m)), None)
    tail_mismatch = False
    if tail is not None:
        if not tail:
            tail_mismatch = True
        else:
            last_row = tail[-1]
            if last_row["id"] != max(ids) or (
                last_mem is not None
                and getattr(last_mem, "db_id", None) == last_row["id"]
                and getattr(last_mem, "db_content", last_mem.content) != last_row["content"]
            ):
                tail_mismatch = True
    if max(ids) not in alive:
        need_reload = True
    else:
        need_reload = tail_mismatch
    if need_reload:
        if conn is not None:
            conn._session_pinned_memory = None
            conn._session_pinned_memory_ver = None
        _clear_dialogue(dialogue)
        dialogue.chat_key = None
        load(conn, dialogue, key[1])
    elif len(alive) != len(ids) and isinstance(ids, set):
        ids.intersection_update(alive)


def clear(device: str, config: dict, memory_only: bool = False, connections=None, model: Optional[str] = None) -> dict:
    """清除这台设备在网关本机存的聊天记录（全部或指定模型）和记忆。connections：在线连接列表。"""
    from core.agent import llm_router

    store = db()
    if memory_only:
        store.clear_memory(device)
        logger.bind(tag=TAG).info(f"设备 {device}：已清除记忆")
        return {"deleted": 0, "agents": []}
    if model:
        with _sync_lock:
            deleted = store.clear_model(device, model)
            clear_dialogues(connections or [], model=model)
        logger.bind(tag=TAG).info(f"设备 {device} 模型 {model}：已清除 {deleted} 条聊天记录")
        return {"deleted": deleted, "agents": []}
    agents = sorted({llm_router.model_label(m) for m in store.models(device) if is_agent(config, m)})
    with _sync_lock:
        deleted = store.clear(device)
        clear_dialogues(connections or [])
    logger.bind(tag=TAG).info(f"设备 {device}：已清除本机存的 {deleted} 条聊天记录和记忆")
    return {"deleted": deleted, "agents": agents}
