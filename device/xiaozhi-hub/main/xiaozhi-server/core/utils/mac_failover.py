"""[ThinkSmart 2026-11-30 Claude] 小智的备用线路（设计约定：识别、合成用豆包，大模型用 DeepSeek 官方）。

平时照旧用 Mac 上的识别（MacASR）、合成（IndexStreamTTS）和经 Mac 网关的大模型。
Mac 连不上（关机、睡眠、那边断网）或者接口出错时，这一句 / 这一轮当场改用备用；
之后每 10 秒探测一次 Mac，通了就自动切回。没填备用 Key 时，识别和大模型照旧，什么都不做。

合成还有最后一道备用（r141）：内置声音（EdgeTTS，不用 Key）。没填豆包、或者豆包也没念出来时用它，
平时用的就是内置声音时没有这一道。不想自动换，把下面的 enabled 设成 false（后台「备用线路」的开关）。
平时用的不是 Mac 而是别家接口（OpenAITTS）或内置声音时也走这里，只是不定时探测：过 60 秒下一句先试平时用的。

配置在 data/.config.yaml 顶层的 failover 段（管理后台不改这一段；脱敏备份会去掉其中的 Key），
用 /usr/local/sbin/thinksmart-set-failover-keys 写入，改了不用重启（按文件修改时间重新读）：

failover:
  enabled: true
  asr: {appid: .., access_token: .., resource_id: volc.seedasr.sauc.duration}   # 新版控制台可只填 api_key
  tts: {appid: .., access_token: .., resource_id: seed-tts-2.0, speaker: zh_female_xiaohe_uranus_bigtts}
  llm: {base_url: https://api.deepseek.com, model_name: deepseek-chat, api_key: sk-..}

现在用的是 Mac 还是备用，写在 /run/user/1000/thinksmart-failover.json（只有状态和时间，没有 Key）。
"""

import asyncio
import contextlib
import gzip
import io
import json
import os
import socket
import stat
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

TAG = __name__
try:
    from config.logger import setup_logging

    _logger = setup_logging()
except Exception:  # 单独运行（录入 Key 的检查脚本）时没有 hub 的日志配置
    import logging

    _logger = None
    _plain = logging.getLogger("mac_failover")


def _log(level: str, msg: str) -> None:
    try:
        if _logger is not None:
            getattr(_logger.bind(tag=TAG), level)(msg)
        else:
            getattr(_plain, level)(msg)
    except Exception:
        pass


KINDS = ("asr", "tts", "llm")
LABELS = {"asr": "语音识别", "tts": "语音合成", "llm": "大模型"}
BACKUP_LABELS = {"asr": "豆包识别", "tts": "豆包合成", "llm": "DeepSeek 官方"}
BUILTIN_VOICE_LABEL = "内置声音"
BUILTIN_TTS_TIMEOUT = 12.0  # 秒：内置声音念一句最多等多久（平时约 1 秒）
PROBE_INTERVAL = 10.0  # 秒：探测 Mac 的间隔
PROBE_TIMEOUT = 2.0  # 秒：TCP 连接超时
PROBE_DOWN_AFTER = 2  # 连续几次连不上才算断（防一次丢包就切）
FAIL_TTL = 60.0  # 秒：一次请求出错后，这段时间内直接用备用

ASR_WS = os.environ.get("THINKSMART_FAILOVER_ASR_WS", "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream")
TTS_WS = os.environ.get("THINKSMART_FAILOVER_TTS_WS", "wss://openspeech.bytedance.com/api/v3/tts/bidirection")
DEFAULT_ASR_RESOURCE = "volc.seedasr.sauc.duration"
DEFAULT_TTS_RESOURCE = "seed-tts-2.0"
DEFAULT_SPEAKER = "zh_female_xiaohe_uranus_bigtts"
TTS_RATES = (8000, 16000, 22050, 24000, 32000, 44100, 48000)

_HUB_DIR = Path(__file__).resolve().parents[2]
CONFIG_PATH = os.environ.get("THINKSMART_FAILOVER_CONFIG") or str(_HUB_DIR / "data" / ".config.yaml")
STATUS_PATH = os.environ.get("THINKSMART_FAILOVER_STATUS", "/run/user/1000/thinksmart-failover.json")


# ---------------------------------------------------------------- 配置 --------------------------------------------
_cfg_lock = threading.Lock()
_cfg_cache = {"sig": None, "full": {}, "parsed": {}}


def _parse_backup_entry(fo, kind: str):
    if not isinstance(fo, dict) or fo.get("enabled") is False:
        return None
    c = fo.get(kind)
    if not isinstance(c, dict):
        return None
    if kind in ("asr", "tts"):
        if not (_filled(c.get("api_key")) or (_filled(c.get("appid")) and _filled(c.get("access_token")))):
            return None
    elif kind == "llm":
        if not (_filled(c.get("api_key")) and _filled(c.get("base_url")) and _filled(c.get("model_name"))):
            return None
    else:
        return None
    return c


def _load() -> dict:
    try:
        st = os.stat(CONFIG_PATH)
    except OSError:
        return {}
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _cfg_lock:
        if _cfg_cache["sig"] == sig:
            return _cfg_cache["full"]
    full = {}
    try:
        import yaml

        with open(CONFIG_PATH, encoding="utf-8") as f:
            full = yaml.load(f, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {}
    except Exception as e:
        _log("warning", f"读备用线路配置失败: {type(e).__name__}")
    if not isinstance(full, dict):
        full = {}
    fo = full.get("failover")
    parsed = {k: _parse_backup_entry(fo, k) for k in ("asr", "tts", "llm")}
    with _cfg_lock:
        _cfg_cache.update(sig=sig, full=full, parsed=parsed)
    return full


def _filled(value) -> str:
    """配置里的"你的…"、"（选填）…"、YOUR_xxx 这类占位文字当作没填。"""
    text = "" if value is None else str(value).strip()
    if not text or "你" in text or text.startswith("（选填）"):
        return ""
    if text.upper().startswith(("YOUR_", "REPLACE_WITH_")) or text.upper() in ("CHANGE_ME", "__REDACTED__"):
        return ""
    return text


def backup_cfg(kind: str):
    """这一类的备用配置（填好了才返回），没填或者关掉了返回 None。"""
    if kind not in ("asr", "tts", "llm"):
        return None
    full = _load()
    if not full:
        return None
    with _cfg_lock:
        if _cfg_cache["full"] is full and kind in _cfg_cache["parsed"]:
            return _cfg_cache["parsed"][kind]
    return _parse_backup_entry(full.get("failover"), kind)


def _selected_entry(kind: str):
    """平时用的是哪一项：(名字, 这一项的配置)。data/.config.yaml 里没写的看 config.yaml；两处都没写返回 (None, {})。"""
    full, base = _load(), _load_base_cfg()
    name = None
    for src in (full, base):
        sel = src.get("selected_module") if isinstance(src, dict) else None
        if isinstance(sel, dict) and sel.get(kind):
            name = str(sel[kind])
            break
    return name, (_merged_entry(kind, name, full, base) if name else {})


def _merged_entry(kind: str, name: str, full: dict, base: dict) -> dict:
    out = {}
    for src in (base, full):
        group = src.get(kind) if isinstance(src, dict) else None
        entry = group.get(name) if isinstance(group, dict) else None
        if isinstance(entry, dict):
            out.update(entry)
    return out


def builtin_voice_cfg():
    """[r141] 内置声音（EdgeTTS）能当备用时返回它的配置。平时用的就是它、关了备用线路、或者不知道平时用哪个，返回 None。"""
    full = _load()
    fo = full.get("failover")
    if isinstance(fo, dict) and fo.get("enabled") is False:
        return None
    name, entry = _selected_entry("TTS")
    if not name or name == "EdgeTTS" or str(entry.get("type") or "").strip().lower() == "edge":
        return None
    cfg = {"voice": "zh-CN-XiaoxiaoNeural", "volume": "+50"}
    cfg.update({k: v for k, v in _merged_entry("TTS", "EdgeTTS", full, _load_base_cfg()).items() if v not in (None, "")})
    cfg["type"] = "edge"
    return cfg


def has_backup(kind: str) -> bool:
    return backup_cfg(kind) is not None or (kind == "tts" and builtin_voice_cfg() is not None)


def backup_label(kind: str) -> str:
    return BUILTIN_VOICE_LABEL if kind == "tts" and backup_cfg("tts") is None else BACKUP_LABELS[kind]


# ---------------------------------------------------------------- 状态与探测 ----------------------------------------
_state_lock = threading.Lock()
_status_lock = threading.Lock()
_state = {k: {"probe_fail": 0, "probe_down": False, "fail_until": 0.0, "using": False, "since": 0.0, "reason": ""}
          for k in KINDS}
_targets = {}  # kind -> (host, port)
_probe = {"started": False}
_cloud = set()  # 平时用的不是 Mac 的那几类（不探测，日志里也不说 Mac）


def _redact_fo_err(msg: str) -> str:
    s = str(msg or "")
    fo = _load().get("failover")
    if isinstance(fo, dict):
        for sub in fo.values():
            if isinstance(sub, dict):
                for sk in ("api_key", "access_token", "token"):
                    val = sub.get(sk)
                    if isinstance(val, str) and len(val.strip()) >= 6:
                        s = s.replace(val.strip(), "***")
    return s[:160]


def _gunzip_bounded(raw: bytes, max_bytes: int = 2 * 1024 * 1024) -> bytes:
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        out = gz.read(max_bytes + 1)
    if len(out) > max_bytes:
        raise ValueError("gzip payload exceeds limit")
    return out


def _target(url: str):
    try:
        u = urlsplit(str(url or ""))
        if not u.hostname:
            return None
        return u.hostname.lower(), u.port or (443 if u.scheme in ("https", "wss") else 80)
    except ValueError:
        return None


def register_primary(kind: str, url) -> None:
    """主线路（Mac）的地址，探测用。由各个 provider 在用到时报上来。"""
    t = _target(url)
    if not t or kind not in KINDS:
        return
    was_using = False
    with _state_lock:
        _cloud.discard(kind)
        prev = _targets.get(kind)
        _targets[kind] = t
        if prev is not None and prev != t:
            st = _state[kind]
            st["probe_fail"] = 0
            st["probe_down"] = False
            st["fail_until"] = 0.0
            was_using = bool(st["using"])
    if was_using:
        _set_using(kind, False)


def primary_is_cloud(kind: str) -> None:
    """[r141] 平时用的是别家接口或内置声音，不是 Mac：不定时去探测，之前登记过的 Mac 地址也不再管用。"""
    if kind not in KINDS:
        return
    with _state_lock:
        if kind in _cloud and kind not in _targets:
            return
        _cloud.add(kind)
        if _targets.pop(kind, None) is None:
            return
        st = _state[kind]
        st["probe_fail"], st["probe_down"], st["fail_until"] = 0, False, 0.0
        was_using = bool(st["using"])
    if was_using:
        _set_using(kind, False)


def _write_status() -> None:
    with _status_lock:
        tmp = ""
        try:
            d = os.path.dirname(STATUS_PATH)
            if not d or not os.path.isdir(d) or os.path.islink(d) or os.path.islink(STATUS_PATH):
                return
            with _state_lock:
                snap = {k: {"using": "backup" if v["using"] else "mac", "since": int(v["since"]) or None,
                            "reason": v["reason"]} for k, v in _state.items()}
            snap["updated"] = int(time.time())
            snap["updated_at"] = snap["updated"]
            tmp = f"{STATUS_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(tmp, flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            if os.path.islink(STATUS_PATH):
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                return
            os.replace(tmp, STATUS_PATH)
            tmp = ""
        except Exception:
            if tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)


def refresh_status() -> None:
    """[ThinkSmart r106] 服务启动时调一次。状态文件只在切换那一刻写：正用着备用时服务重启过，文件里就一直留着
    “备用”，后台照着显示旧的。有旧文件才重写，没有就不建（重启后一律从主线路开始，连不上会再切）。"""
    if os.path.isfile(STATUS_PATH):
        _write_status()


def _set_using(kind: str, using: bool, reason: str = "") -> None:
    with _state_lock:
        st = _state[kind]
        if st["using"] == using:
            return
        st.update(using=using, since=time.time(), reason=reason)
    cloud = kind in _cloud
    if using:
        _log("warning", f"{'平时用的' if cloud else 'Mac 的'}{LABELS[kind]}连不上（{reason}），改用备用：{backup_label(kind)}")
    elif cloud:
        _log("info", f"{LABELS[kind]}换回平时用的")
    else:
        _log("info", f"Mac 的{LABELS[kind]}恢复了，切回 Mac")
    _write_status()


def _tcp_ok(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT):
            return True
    except OSError:
        return False


def _probe_loop() -> None:
    while True:
        try:
            with _state_lock:
                targets = dict(_targets)
            results = {}
            for kind, tgt in targets.items():
                if not has_backup(kind):
                    with _state_lock:
                        st = _state[kind]
                        st["probe_fail"] = 0
                        st["probe_down"] = False
                        st["fail_until"] = 0.0
                        was_u = bool(st["using"])
                    if was_u:
                        _set_using(kind, False)
                    continue
                if tgt not in results:
                    results[tgt] = _tcp_ok(*tgt)
                ok = results[tgt]
                with _state_lock:
                    st = _state[kind]
                    if ok:
                        st["probe_fail"] = 0
                        st["probe_down"] = False
                        clear = time.monotonic() >= st["fail_until"]
                    else:
                        st["probe_fail"] += 1
                        st["probe_down"] = st["probe_fail"] >= PROBE_DOWN_AFTER
                        clear = False
                    down = st["probe_down"]
                if down:
                    _set_using(kind, True, "探测连不上")
                elif clear:
                    _set_using(kind, False)
            with _state_lock:  # 不探测的那几类：记着的故障过了时限，下一句会先试平时用的，状态也跟着改回来
                over = [k for k in KINDS if k not in _targets and _state[k]["using"]
                        and time.monotonic() >= _state[k]["fail_until"]]
            for kind in over:
                _set_using(kind, False)
        except Exception as e:
            _log("debug", f"探测 Mac 出错: {type(e).__name__}")
        time.sleep(PROBE_INTERVAL)


def _ensure_probe() -> None:
    if _probe["started"] or os.environ.get("THINKSMART_FAILOVER_PROBE", "1") == "0":
        return
    with _state_lock:
        if _probe["started"]:
            return
        _probe["started"] = True
    threading.Thread(target=_probe_loop, name="mac-failover-probe", daemon=True).start()


def use_backup(kind: str) -> bool:
    """这一次是否直接用备用：填了备用，并且 Mac 探测不通或者刚出过错。"""
    if not has_backup(kind):
        return False
    _ensure_probe()
    with _state_lock:
        st = _state[kind]
        return bool(st["probe_down"] or time.monotonic() < st["fail_until"])


def mark_failed(kind: str, reason: str = "请求出错", ttl: float = FAIL_TTL) -> None:
    if kind not in KINDS or not has_backup(kind):
        return
    _ensure_probe()
    with _state_lock:
        _state[kind]["fail_until"] = time.monotonic() + ttl
    _set_using(kind, True, reason)


def note_ok(kind: str) -> None:
    """主线路这一次成功了。"""
    if kind not in KINDS:
        return
    with _state_lock:
        st = _state[kind]
        st["fail_until"] = 0.0
        st["probe_fail"] = 0
        st["probe_down"] = False
        using = st["using"]
    if using:
        _set_using(kind, False)


# ---------------------------------------------------------------- 豆包公共 ------------------------------------------
def _doubao_headers(c: dict, default_resource: str) -> dict:
    rid = str(c.get("resource_id") or default_resource)
    if _filled(c.get("api_key")):  # 新版控制台只有一个 API Key
        return {"X-Api-Key": str(c["api_key"]).strip(), "X-Api-Resource-Id": rid,
                "X-Api-Connect-Id": str(uuid.uuid4())}
    return {"X-Api-App-Key": str(c["appid"]).strip(), "X-Api-Access-Key": str(c["access_token"]).strip(),
            "X-Api-Resource-Id": rid, "X-Api-Connect-Id": str(uuid.uuid4())}


async def _ws_connect(url: str, headers: dict, timeout: float):
    import websockets

    try:
        return await websockets.connect(url, additional_headers=headers, open_timeout=timeout, close_timeout=2,
                                        max_size=50_000_000, ping_interval=None, compression=None)
    except TypeError:  # 旧版 websockets 用 extra_headers
        return await websockets.connect(url, extra_headers=headers, open_timeout=timeout, close_timeout=2,
                                        max_size=50_000_000, ping_interval=None, compression=None)


# ---------------------------------------------------------------- 豆包识别（一次给完整的一句） -----------------------
def _sauc_header(msg_type: int, flags: int = 0) -> bytes:
    # 协议版本 1、头长 1×4 字节；JSON 序列化、gzip 压缩
    return bytes([0x11, (msg_type << 4) | flags, (0x1 << 4) | 0x1, 0x00])


def _sauc_parse(res):
    """解析豆包识别服务的回包，返回 (kind, obj, is_last)。kind 是 ok / error。"""
    if isinstance(res, str) or len(res) < 8:
        return "error", {"msg": str(res)[:200] if isinstance(res, str) else "short"}, True
    msg_type, flags, comp = res[1] >> 4, res[1] & 0x0F, res[2] & 0x0F
    if msg_type == 0x0F:
        code = int.from_bytes(res[4:8], "big")
        size = int.from_bytes(res[8:12], "big")
        raw = res[12:12 + size] if 0 < size <= len(res) - 12 else res[12:]
        with contextlib.suppress(Exception):
            if comp == 0x1 and raw:
                raw = _gunzip_bounded(raw)
        return "error", {"code": code, "msg": raw.decode("utf-8", "replace")[:200]}, True
    off = 4 + (4 if flags & 0x1 else 0)  # 有序号时跳过 4 字节序号
    size = int.from_bytes(res[off:off + 4], "big")
    raw = res[off + 4:off + 4 + size]
    if comp == 0x1 and raw:
        raw = _gunzip_bounded(raw)
    obj = json.loads(raw.decode("utf-8")) if raw else {}
    return "ok", obj if isinstance(obj, dict) else {}, bool(flags & 0x2)


async def doubao_asr_once(c: dict, pcm16k: bytes, timeout: float = 10.0) -> str:
    """把一整句 16kHz 16 位单声道 PCM 交给豆包大模型识别（流式输入模式），返回文字。出错抛异常。"""
    pcm16k = bytes(pcm16k[:len(pcm16k) & ~1])
    req = {
        "user": {"uid": "thinksmart-failover"},
        "audio": {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1},
        "request": {"model_name": "bigmodel", "enable_itn": True, "enable_punc": True, "show_utterances": False},
    }
    if not _filled(c.get("api_key")):
        req["app"] = {"appid": str(c["appid"]).strip(), "token": str(c["access_token"]).strip()}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    ws = await asyncio.wait_for(_ws_connect(ASR_WS, _doubao_headers(c, DEFAULT_ASR_RESOURCE), 4.0), 5.0)
    try:
        body = gzip.compress(json.dumps(req).encode("utf-8"), compresslevel=1)
        await asyncio.wait_for(ws.send(_sauc_header(0x1) + len(body).to_bytes(4, "big") + body), 5.0)
        kind, obj, _ = _sauc_parse(await asyncio.wait_for(ws.recv(), 5.0))
        if kind == "error":
            raise RuntimeError(f"豆包识别拒绝: {obj.get('code')} {obj.get('msg')}")
        step = 6400  # 200 毫秒一包
        chunks = [pcm16k[i:i + step] for i in range(0, len(pcm16k), step)] or [b""]
        for i, ch in enumerate(chunks):
            left = deadline - loop.time()
            if left <= 0:
                raise asyncio.TimeoutError()
            data = gzip.compress(ch, compresslevel=1)
            last = i == len(chunks) - 1
            await asyncio.wait_for(
                ws.send(_sauc_header(0x2, 0x2 if last else 0x0) + len(data).to_bytes(4, "big") + data),
                min(5.0, left),
            )
        text = ""
        while True:
            left = deadline - loop.time()
            if left <= 0:
                raise asyncio.TimeoutError()
            kind, obj, last = _sauc_parse(await asyncio.wait_for(ws.recv(), left))
            if kind == "error":
                raise RuntimeError(f"豆包识别出错: {obj.get('code')} {obj.get('msg')}")
            result = obj.get("result")
            if isinstance(result, list):
                result = result[0] if result else {}
            if isinstance(result, dict) and result.get("text"):
                text = str(result["text"])
            if last:
                break
        return text.strip()
    finally:
        with contextlib.suppress(Exception):
            await ws.close()


async def backup_asr(pcm16k: bytes):
    """备用识别：返回文字（可能是空字符串），没配备用或者也失败了返回 None。"""
    c = backup_cfg("asr")
    if c is None or not pcm16k:
        return None
    t0 = time.monotonic()
    try:
        text = await doubao_asr_once(c, pcm16k)
        _log("info", f"备用识别（豆包）完成，{time.monotonic() - t0:.2f} 秒")
        return text
    except Exception as e:
        _log("warning", f"备用识别（豆包）也失败了: {type(e).__name__} {_redact_fo_err(e)}")
        return None


def backup_asr_sync(pcm16k: bytes, timeout: float = 10.0):
    """同步备用识别（供 /kiosk/asr 调用）；没配备用或失败返回 None。"""
    c = backup_cfg("asr")
    if c is None or not pcm16k:
        return None
    out = {}

    def run():
        try:
            out["text"] = asyncio.run(asyncio.wait_for(doubao_asr_once(c, pcm16k, timeout=timeout), timeout + 1.0))
        except Exception as e:
            out["err"] = e

    t0 = time.monotonic()
    t = threading.Thread(target=run, name="failover-asr", daemon=True)
    t.start()
    t.join(timeout + 1.5)
    if t.is_alive():
        _log("warning", "备用识别（豆包）超时")
        return None
    if "err" in out:
        _log("warning", f"备用识别（豆包）也失败了: {type(out['err']).__name__} {_redact_fo_err(out['err'])}")
        return None
    if "text" in out:
        _log("info", f"备用识别（豆包）完成，{time.monotonic() - t0:.2f} 秒")
        return out["text"]
    return None


# ---------------------------------------------------------------- 豆包合成（双向流式） -------------------------------
EV_START_CONN, EV_FINISH_CONN = 1, 2
EV_CONN_STARTED, EV_CONN_FAILED, EV_CONN_FINISHED = 50, 51, 52
EV_START_SESSION, EV_FINISH_SESSION = 100, 102
EV_SESSION_STARTED, EV_SESSION_FINISHED, EV_SESSION_FAILED = 150, 152, 153
EV_TASK, EV_SENTENCE_START, EV_SENTENCE_END, EV_TTS_RESP = 200, 350, 351, 352


def _tts_frame(event: int, payload: bytes, session_id=None, json_body: bool = True) -> bytes:
    # 头：版本 1、头长 1；完整客户端请求 + 带事件号；JSON（建连那一包不标序列化）、不压缩
    hdr = bytes([0x11, (0x1 << 4) | 0x4, ((0x1 if json_body else 0x0) << 4) | 0x0, 0x00])
    opt = int(event).to_bytes(4, "big", signed=True)
    if session_id is not None:
        sid = str(session_id).encode("utf-8")
        opt += len(sid).to_bytes(4, "big", signed=True) + sid
    return hdr + opt + len(payload).to_bytes(4, "big", signed=True) + payload


def _tts_parse(res):
    """解析豆包合成服务的回包，返回 (kind, event, data)。kind 是 audio / event / error / other。"""
    if isinstance(res, str) or len(res) < 4:
        return "error", -1, (res.encode("utf-8", "replace") if isinstance(res, str) else b"")[:200]
    msg_type, flags = res[1] >> 4, res[1] & 0x0F
    if msg_type == 0x0F:
        size = int.from_bytes(res[8:12], "big")
        return "error", int.from_bytes(res[4:8], "big"), res[12:12 + max(0, size)][:400]
    if not flags & 0x4:
        return "other", 0, b""
    off = 4
    event = int.from_bytes(res[off:off + 4], "big", signed=True)
    off += 4

    def chunk(o):
        n = max(0, int.from_bytes(res[o:o + 4], "big", signed=True))
        return res[o + 4:o + 4 + n], o + 4 + n

    if event == EV_CONN_STARTED:
        return "event", event, b""
    if event in (EV_CONN_FAILED, EV_CONN_FINISHED):
        data, _ = chunk(off)
        return "event", event, data[:400]
    if event in (EV_SESSION_STARTED, EV_SESSION_FINISHED, EV_SESSION_FAILED):
        _, off = chunk(off)  # session id
        data, _ = chunk(off)  # 说明 JSON
        return "event", event, data[:400]
    _, off = chunk(off)  # session id
    data, _ = chunk(off)
    return ("audio" if msg_type == 0x0B else "event"), event, data


def tts_rate(sample_rate) -> int:
    try:
        sr = int(sample_rate)
    except (TypeError, ValueError):
        return 24000
    return sr if sr in TTS_RATES else 24000


async def doubao_tts_stream(c: dict, text: str, sample_rate=24000, timeout: float = 8.0):
    """豆包大模型语音合成（双向流式），一段一段给出 16 位单声道 PCM（采样率 tts_rate(sample_rate)）。"""
    speaker = str(c.get("speaker") or DEFAULT_SPEAKER)
    audio_params = {"format": "pcm", "sample_rate": tts_rate(sample_rate)}
    rate = c.get("speech_rate")
    if isinstance(rate, int) and not isinstance(rate, bool) and -50 <= rate <= 100:
        audio_params["speech_rate"] = rate

    def body(event, txt=""):
        return json.dumps({"user": {"uid": "thinksmart-failover"}, "event": event, "namespace": "BidirectionalTTS",
                           "req_params": {"text": txt, "speaker": speaker, "audio_params": audio_params}},
                          ensure_ascii=False).encode("utf-8")

    session_id = uuid.uuid4().hex
    overall_deadline = time.monotonic() + max(15.0, timeout * 2.5)
    ws = await asyncio.wait_for(_ws_connect(TTS_WS, _doubao_headers(c, DEFAULT_TTS_RESOURCE), 4.0), 5.0)
    try:
        await asyncio.wait_for(ws.send(_tts_frame(EV_START_CONN, b"{}", json_body=False)), timeout)
        kind, ev, data = _tts_parse(await asyncio.wait_for(ws.recv(), timeout))
        if ev != EV_CONN_STARTED:
            raise RuntimeError(f"豆包合成建连失败: {kind} {ev} {data[:160].decode('utf-8', 'replace')}")
        await asyncio.wait_for(ws.send(_tts_frame(EV_START_SESSION, body(EV_START_SESSION), session_id)), timeout)
        kind, ev, data = _tts_parse(await asyncio.wait_for(ws.recv(), timeout))
        if ev != EV_SESSION_STARTED:
            raise RuntimeError(f"豆包合成开会话失败: {kind} {ev} {data[:160].decode('utf-8', 'replace')}")
        await asyncio.wait_for(ws.send(_tts_frame(EV_TASK, body(EV_TASK, text), session_id)), timeout)
        await asyncio.wait_for(ws.send(_tts_frame(EV_FINISH_SESSION, b"{}", session_id)), timeout)
        got = False
        while True:
            rem_dl = overall_deadline - time.monotonic()
            if rem_dl <= 0:
                if got:
                    break
                raise asyncio.TimeoutError("豆包合成整体超时")
            kind, ev, data = _tts_parse(await asyncio.wait_for(ws.recv(), min(timeout, rem_dl)))
            if kind == "audio" and ev == EV_TTS_RESP:
                if data:
                    got = True
                    yield data
                continue
            if kind == "error" or ev in (EV_SESSION_FAILED, EV_CONN_FAILED):
                if not got:
                    raise RuntimeError(f"豆包合成出错: {kind} {ev} {data[:160].decode('utf-8', 'replace')}")
                break
            if ev == EV_SESSION_FINISHED:
                break
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.send(_tts_frame(EV_FINISH_CONN, b"{}")), 2.0)
    finally:
        with contextlib.suppress(Exception):
            await ws.close()


def _has_speakable_chars(text: str) -> bool:
    import re as _re
    return bool(_re.search(r"[\w\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", str(text or "")))


def _pcm_from_thread(make, timeout: float, label: str):
    """在单独的线程和事件循环里跑一次合成（调用的地方可能自己就在事件循环里），失败或超时返回 None。"""
    out = {}

    def run():
        try:
            out["pcm"] = asyncio.run(asyncio.wait_for(make(), timeout))
        except Exception as e:
            out["err"] = e

    t = threading.Thread(target=run, name="failover-tts", daemon=True)
    t.start()
    t.join(timeout + 1.0)
    if t.is_alive():
        _log("warning", f"{label}超时")
        return None
    if "err" in out:
        _log("warning", f"{label}失败: {type(out['err']).__name__} {_redact_fo_err(out['err'])}")
        return None
    return out.get("pcm") or None


async def _doubao_tts_pcm(c: dict, text: str, sample_rate) -> bytes:
    buf = bytearray()
    async with contextlib.aclosing(doubao_tts_stream(c, text, sample_rate)) as stream:
        async for ch in stream:
            buf.extend(ch)
            if len(buf) > 16 * 1024 * 1024:
                raise ValueError("failover TTS PCM exceeds 16 MiB")
    return bytes(buf[:len(buf) & ~1])


_builtin = {"fail_until": 0.0, "cfg": None, "voice": None}


def _builtin_voice(c: dict):
    if _builtin["voice"] is None or _builtin["cfg"] != c:
        from core.utils import tts as tts_utils

        _builtin.update(voice=tts_utils.create_instance("edge", c, True), cfg=c)
    return _builtin["voice"]


def _decode_builtin(audio, inst, sr: int) -> bytes:
    from core.utils import pcm_gain
    from core.utils.util import decode_audio_bytes

    pcm = decode_audio_bytes(audio, inst.audio_file_type, sr) if audio else b""
    return pcm_gain.apply_gain(pcm, inst.post_gain, sr) if pcm else b""


async def builtin_tts_pcm(text: str, sample_rate=24000) -> bytes:
    """[r141] 用内置声音（EdgeTTS）念一句，返回 16 位单声道 PCM（采样率 tts_rate(sample_rate)）。

    没有可用的返回空；它自己也连不上时，记 60 秒不再试（没网时每一句都去等，回答会拖得很久）。"""
    c = builtin_voice_cfg()
    if c is None or not text or not _has_speakable_chars(text) or time.monotonic() < _builtin["fail_until"]:
        return b""
    try:
        inst = _builtin_voice(c)
        audio = await asyncio.wait_for(inst.text_to_speak(text, None), BUILTIN_TTS_TIMEOUT)
        pcm = await asyncio.to_thread(_decode_builtin, audio, inst, tts_rate(sample_rate))
        if not pcm:
            raise RuntimeError("没有返回音频")
    except Exception as e:
        _builtin["fail_until"] = time.monotonic() + FAIL_TTL
        _log("warning", f"内置声音也没念出来: {type(e).__name__} {_redact_fo_err(e)}")
        return b""
    _builtin["fail_until"] = 0.0
    return pcm


def backup_tts_pcm_sync(text: str, sample_rate=24000, timeout: float = 15.0):
    """同步拿一整段备用合成的 PCM（采样率 tts_rate(sample_rate)）：先豆包，再内置声音；都没有或都失败返回 None。"""
    if not text or not _has_speakable_chars(text):
        return None
    c = backup_cfg("tts")
    if c is not None:
        pcm = _pcm_from_thread(lambda: _doubao_tts_pcm(c, text, sample_rate), timeout, "备用合成（豆包）")
        if pcm:
            return pcm
    if builtin_voice_cfg() is None:
        return None
    return _pcm_from_thread(lambda: builtin_tts_pcm(text, sample_rate), BUILTIN_TTS_TIMEOUT + 2.0, "内置声音")


# ---------------------------------------------------------------- 大模型 ------------------------------------------
_llm_lock = threading.Lock()
_llm_cache = {"key": None, "inst": None}


def _close_llm_inst(inst) -> None:
    if inst is None:
        return
    if callable(getattr(inst, "shutdown", None)):
        with contextlib.suppress(Exception):
            inst.shutdown()
        return
    hc = getattr(inst, "_http_client", None)
    if hc is not None and callable(getattr(hc, "close", None)):
        with contextlib.suppress(Exception):
            hc.close()


def make_llm(c: dict):
    """按备用配置建一个大模型实例（和平时的 openai 类型条目同一套代码）。"""
    entry = {"type": "openai", "base_url": str(c["base_url"]).strip(), "model_name": str(c["model_name"]).strip(),
             "api_key": str(c["api_key"]).strip(),
             "use_proxy": bool(c.get("use_proxy", False)),
             "max_retries": 1,
             "timeout": {"connect": 5.0, "read": 55.0, "write": 10.0, "pool": 5.0}}
    for k in ("max_tokens", "temperature", "top_p", "extra_body"):
        if c.get(k) is not None:
            entry[k] = c[k]
    from core.utils import llm as llm_utils

    return llm_utils.create_instance("openai", entry)


def backup_llm():
    """备用大模型的实例（按配置缓存），没配返回 None。"""
    c = backup_cfg("llm")
    if c is None:
        old_inst = None
        with _llm_lock:
            old_inst = _llm_cache.get("inst")
            _llm_cache.update(key=None, inst=None)
        _close_llm_inst(old_inst)
        return None
    key = json.dumps(c, sort_keys=True, default=str)
    with _llm_lock:
        if _llm_cache["key"] == key and _llm_cache["inst"] is not None:
            return _llm_cache["inst"]
    inst = make_llm(c)
    to_close = None
    with _llm_lock:
        if _llm_cache["key"] == key and _llm_cache["inst"] is not None:
            to_close = inst
            inst = _llm_cache["inst"]
        else:
            to_close = _llm_cache.get("inst")
            _llm_cache.update(key=key, inst=inst)
    _close_llm_inst(to_close)
    return inst


def abort_llm(conn) -> None:
    """打断时同步中断正在流式输出的备用大模型连接（不触发实例化）。"""
    with _llm_lock:
        inst = _llm_cache.get("inst")
    if inst is not None and callable(getattr(inst, "abort", None)):
        with contextlib.suppress(Exception):
            inst.abort(conn)


_base_cfg_cache = {"sig": None, "full": {}}


def _load_base_cfg() -> dict:
    if os.environ.get("THINKSMART_FAILOVER_CONFIG"):
        return {}
    bp = _HUB_DIR / "config.yaml"
    try:
        st = os.stat(bp)
    except OSError:
        return {}
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _cfg_lock:
        if _base_cfg_cache["sig"] == sig:
            return _base_cfg_cache["full"]
    full = {}
    try:
        import yaml

        with open(bp, encoding="utf-8") as f:
            full = yaml.load(f, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {}
    except Exception:
        full = {}
    if not isinstance(full, dict):
        full = {}
    with _cfg_lock:
        _base_cfg_cache.update(sig=sig, full=full)
    return full


def _default_llm_info(conn=None):
    fast_sources = (
        _load(),
        conn if isinstance(conn, dict) else None,
        getattr(getattr(conn, "server", None), "config", None),
        getattr(conn, "config", None),
    )
    base_loaded = None

    def _iter_sources():
        nonlocal base_loaded
        for s in fast_sources:
            if isinstance(s, dict):
                yield s
        if base_loaded is None:
            base_loaded = _load_base_cfg()
        if isinstance(base_loaded, dict) and base_loaded:
            yield base_loaded

    def_name = None
    for src in _iter_sources():
        cand = (src.get("selected_module") or {}).get("LLM")
        if cand:
            def_name = str(cand)
            break
    if def_name:
        for src in _iter_sources():
            entry = (src.get("LLM") or {}).get(def_name)
            if isinstance(entry, dict):
                t = _target(entry.get("base_url") or entry.get("url") or "")
                if t:
                    return def_name, t
    for src in _iter_sources():
        name = (src.get("selected_module") or {}).get("LLM")
        entry = (src.get("LLM") or {}).get(name) if name else None
        if isinstance(entry, dict):
            t = _target(entry.get("base_url") or entry.get("url") or "")
            if t:
                return str(name), t
    return def_name, None


def _primary_llm_target(conn=None):
    return _default_llm_info(conn)[1]


def _primary_llm_netloc(conn=None):
    t = _primary_llm_target(conn)
    if not t:
        return None
    host, port = t
    return f"{host}:{port}"


def _llm_failover_worthy(e: BaseException) -> bool:
    try:
        import openai
    except Exception:
        return False
    if isinstance(e, (openai.APIConnectionError, openai.APITimeoutError)):
        return True
    if hasattr(openai, "APIResponseValidationError") and isinstance(e, openai.APIResponseValidationError):
        return True
    if isinstance(e, openai.APIStatusError):
        code = int(getattr(e, "status_code", 0) or 0)
        return code >= 500 or code in (401, 402, 403, 404, 408, 429)
    try:
        import httpx

        if isinstance(e, (httpx.TransportError, httpx.DecodingError)):
            return True
    except Exception:
        pass
    return isinstance(e, OSError)


def _close(gen) -> None:
    fn = getattr(gen, "close", None)
    if callable(fn):
        with contextlib.suppress(Exception):
            fn()


def wrap_llm(conn, primary, gen, remake, is_stale=None):
    """包一层大模型的流式回复：主线路（Mac 网关上的默认模型）连不上时，这一轮改用备用模型重新问一次。

    只管后台默认的那个模型（按接口地址认）；用户按称呼切到的别的模型不动。
    已经吐出第一块内容之后出错不再切换（避免一句话说两遍）。被打断（is_stale）时不切也不记故障。"""
    pri_tgt = _target(getattr(primary, "base_url", ""))
    def_name, def_tgt = _default_llm_info(conn)
    cur_routed = (getattr(conn, "hub_route", None) or {}).get("current")
    if cur_routed and def_name and str(cur_routed) != str(def_name):
        return gen
    if not pri_tgt or pri_tgt != def_tgt or not has_backup("llm"):
        return gen
    register_primary("llm", getattr(primary, "base_url", ""))

    def _get_backup():
        try:
            b = backup_llm()
        except Exception as e:
            _log("warning", f"备用大模型创建失败: {type(e).__name__}")
            return None
        return None if (b is None or b is primary) else b

    def _stale() -> bool:
        with contextlib.suppress(Exception):
            return bool(is_stale and is_stale()) or bool(getattr(conn, "client_abort", False))
        return False

    if use_backup("llm"):
        backup = _get_backup()
        if backup is None:
            return gen
        _log("info", "这一轮用备用大模型（Mac 网关现在连不上）")

        def wrapped_backup_first():
            bak_gen = None
            try:
                bak_gen = remake(backup)
                bak_it = iter(bak_gen)
                try:
                    first_b = next(bak_it)
                except StopIteration:
                    _close(gen)
                    return
                except Exception as e_b:
                    if _stale():
                        raise
                    _close(bak_gen)
                    bak_gen = None
                    _log("warning", f"备用大模型也连不上（{type(e_b).__name__}），回退再试一次 Mac 主线路")
                    pri_it = iter(gen)
                    try:
                        first_p = next(pri_it)
                    except StopIteration:
                        note_ok("llm")
                        return
                    note_ok("llm")
                    yield first_p
                    yield from pri_it
                    return
                _close(gen)
                yield first_b
                try:
                    yield from bak_it
                except Exception as e_bak_mid:
                    try:
                        setattr(e_bak_mid, "_from_failover_backup", True)
                    except Exception:
                        pass
                    raise
            finally:
                _close(bak_gen)
                _close(gen)

        return wrapped_backup_first()

    def wrapped():
        bak_gen = None
        try:
            it = iter(gen)
            try:
                first = next(it)
            except StopIteration:
                note_ok("llm")
                return
            except Exception as e:
                if _stale() or not _llm_failover_worthy(e):
                    raise
                backup = _get_backup()
                if backup is None:
                    raise
                _close(gen)
                mark_failed("llm", f"{type(e).__name__}")
                _log("warning", f"Mac 网关的大模型出错（{type(e).__name__}），这一轮改问备用大模型")
                bak_gen = remake(backup)
                try:
                    yield from bak_gen
                except Exception as e_bak_fb:
                    try:
                        setattr(e_bak_fb, "_from_failover_backup", True)
                    except Exception:
                        pass
                    raise
                return
            note_ok("llm")
            yield first
            yield from it
        finally:
            _close(bak_gen)
            _close(gen)

    return wrapped()
