"""统一后台接管后的精简 Kiosk HTTP 接口：仅保留 /admin/ 引导跳转页、410 停用占位和本机 /kiosk/* 内部控制接口。"""

from __future__ import annotations
import asyncio
import atexit
import copy
import functools
import hashlib
import io
import json
import os
import sys
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re as _re

from aiohttp import web

from config.logger import setup_logging
from core.admin import catalog, config_store, connections, kiosk_voice, pages, pipeline, updater
from core.admin.status import collect_status
from core.agent import chat_history, llm_router
from core.utils.modules_initialize import initialize_modules

TAG = __name__
_ETAG_TOKEN_RE = _re.compile(r'(?:^|,)\s*(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")\s*(?=,|$)')


def _etag_match(inm: str | None, current: str) -> bool:
    if not inm or not current:
        return False
    cur = current[2:] if current.startswith("W/") else current
    if inm == cur or inm == current:
        return True
    s = inm.strip()
    if s == "*":
        return True
    return any(m.group(1) == cur for m in _ETAG_TOKEN_RE.finditer(s))

_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="admin")
_MEDIA_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="admin_media")
_TTS_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="admin_tts")
atexit.register(_POOL.shutdown, False)
atexit.register(_MEDIA_POOL.shutdown, False)
atexit.register(_TTS_POOL.shutdown, False)

logger = setup_logging()
_LOCAL_STATIC = Path(__file__).parent / "static"
STATIC_DIR = _LOCAL_STATIC if _LOCAL_STATIC.is_dir() else (updater.SERVER_DIR / "core" / "admin" / "static")
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
KIOSK_ASR_MAX_BYTES = 16000 * 2 * 30  # /kiosk/asr 最多 30 秒音频（覆盖费曼讲题 25s 录音）
KIOSK_TTS_MAX_CHARS = 200  # /kiosk/tts 一次最多合成字数
KIOSK_TTS_RATE = 24000     # /kiosk/tts 返回的采样率：24 kHz
_KIOSK_TTS_CACHE_LOCK = threading.Lock()
_KIOSK_TTS_PCM_CACHE = {}  # (key) -> bytes
_IDX_REQ_SESS = None
_IDX_REQ_AT = 0.0
_IDX_REQ_LOCK = threading.Lock()


def _resample_kiosk_asr_pcm(pcm: bytes, in_rate: int) -> bytes:
    if in_rate == 16000 or len(pcm) < 2:
        return pcm
    import numpy as np
    src = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    out_n = max(1, int(round(len(src) * 16000.0 / in_rate)))
    if out_n == 1 or len(src) == 1:
        dst = src[:1]
    elif in_rate == 48000 and len(src) >= 6:
        n3 = (len(src) // 3) * 3
        dst = src[:n3].reshape(-1, 3).mean(axis=1, dtype=np.float32)
    else:
        dst = np.interp(
            np.linspace(0.0, len(src) - 1, out_n, dtype=np.float32),
            np.arange(len(src), dtype=np.float32),
            src,
        ).astype(np.float32, copy=False)
    np.rint(dst, out=dst)
    np.clip(dst, -32768.0, 32767.0, out=dst)
    return dst.astype("<i2").tobytes()


def _wav(pcm: bytes, rate: int) -> bytes:
    """16 位单声道 PCM 加上 WAV 文件头（零二次拷贝直接拼装 44 字节 RIFF 头）。"""
    import struct as _struct
    n = len(pcm)
    hdr = _struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + n, b"WAVE", b"fmt ", 16, 1, 1, int(rate), int(rate) * 2, 2, 16, b"data", n)
    return hdr + (pcm if isinstance(pcm, bytes) else bytes(pcm))


class AdminHandler:
    _PROXY_FWD_HEADERS = ("X-Forwarded-For", "Forwarded", "X-Real-IP", "CF-Connecting-IP", "True-Client-IP")

    def __init__(self, config: dict, ws_server=None, config_path: Path = None,
                 gateway_updater: "updater.Updater" = None):
        self.config = config
        self.ws_server = ws_server
        self.config_path = config_path
        self.updater = gateway_updater or updater.Updater()
        self.logger = logger

    def register_kiosk_only(self, app: web.Application) -> None:
        """统一后台接管模式：保留 /admin/ 引导跳转与本机 /kiosk/* 接口，停用旧 /admin/api/*。"""
        app.add_routes(
            [
                web.get("/admin", self.handle_index),
                web.get("/admin/", self.handle_index),
                web.route("*", "/admin/api/{tail:.*}", self.handle_legacy_admin_disabled),
                web.get("/kiosk/llm", self.handle_kiosk_llm),
                web.post("/kiosk/llm/use", self.handle_kiosk_llm_use),
                web.post("/kiosk/asr", self.handle_kiosk_asr),
                web.post("/kiosk/tts", self.handle_kiosk_tts),
                web.get("/kiosk/chat/history", self.handle_kiosk_chat_history),
                web.post("/kiosk/chat/clear", self.handle_kiosk_chat_clear),
                web.post("/kiosk/internal/reload", self.handle_kiosk_internal_reload),
                web.get("/kiosk/internal/memory", self.handle_kiosk_internal_memory),
                web.post("/kiosk/internal/memory", self.handle_kiosk_internal_memory_save),
                web.get("/kiosk/internal/diag", self.handle_kiosk_internal_diag),
                web.post("/kiosk/internal/diag", self.handle_kiosk_internal_diag_post),
                web.get("/kiosk/internal/voice", self.handle_kiosk_internal_voice),
                web.post("/kiosk/internal/voice", self.handle_kiosk_internal_voice_save),
            ]
        )

    async def handle_legacy_admin_disabled(self, request: web.Request):
        return self._json(
            {
                "ok": False,
                "error": "原语音网关独立后台接口已停用，请统一使用 ThinkSmart 管理后台 (:18091/admin/)",
                "unified_admin": ":18091/admin/",
            },
            410,
        )

    @staticmethod
    def _json(data, status=200):
        return web.json_response(data, status=status, headers=SECURITY_HEADERS)

    def _error(self, message, status):
        return self._json({"ok": False, "error": message}, status)

    @staticmethod
    async def _blocking(func, *args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(_POOL, functools.partial(func, *args, **kwargs))

    @staticmethod
    async def _blocking_media(func, *args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(_MEDIA_POOL, functools.partial(func, *args, **kwargs))

    @staticmethod
    async def _blocking_tts(func, *args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(_TTS_POOL, functools.partial(func, *args, **kwargs))

    @staticmethod
    async def _read_json(request: web.Request, max_bytes: int = 262144):
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="需要 application/json")
        if request.content_length is not None and request.content_length > max_bytes:
            raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=request.content_length)
        content = getattr(request, "content", None)
        if content is not None and hasattr(content, "read"):
            raw = await content.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=len(raw))
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise web.HTTPBadRequest(text="JSON 格式错误")
        else:
            try:
                body = await request.json()
            except ValueError:
                raise web.HTTPBadRequest(text="JSON 格式错误")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="JSON 格式错误")
        return body

    async def handle_index(self, request: web.Request):
        html = await self._blocking((STATIC_DIR / "index.html").read_text, encoding="utf-8")
        return web.Response(text=html, content_type="text/html", headers=SECURITY_HEADERS)

    def _merged(self) -> dict:
        if self.config_path:
            return config_store.load_merged(custom_path=self.config_path)
        return config_store.load_merged()

    def _merged_ro(self) -> dict:
        if self.config_path:
            return config_store.load_merged_readonly(custom_path=self.config_path)
        return config_store.load_merged_readonly()

    def _running(self, section: str):
        return (self.config.get("selected_module") or {}).get(section)

    async def _apply(self, section: str, *, _defer_llm_retire: bool = False) -> dict:
        merged = await self._blocking(self._merged)
        new_section = merged.get(section, {})
        new_selected = (merged.get("selected_module") or {}).get(section)
        if not new_selected:
            return {
                "applied": False, "failed": True, "error": f"未选择 {section} 模块",
                "note": f"已保存，但加载失败：未选择 {section} 模块",
            }

        def commit(sel=new_selected):
            self.config[section] = copy.deepcopy(new_section)
            self.config.setdefault("selected_module", {})[section] = sel
            for item in connections.snapshot():
                c_online = connections.get(item["session_id"])
                if c_online is not None and isinstance(getattr(c_online, "config", None), dict):
                    c_online.config[section] = copy.deepcopy(new_section)
                    c_online.config.setdefault("selected_module", {})[section] = sel

        if section == "TTS" or self.ws_server is None:
            commit()
            if section == "TTS":
                return {"applied": True, "note": "已保存，设备重新连接后生效"}
            return {"applied": False, "note": "已保存，重启服务后生效"}
        flags = {"LLM": "init_llm", "Intent": "init_intent", "ASR": "init_asr"}
        attr = {"LLM": "_llm", "Intent": "_intent", "ASR": "_asr"}[section]
        key = {"LLM": "llm", "Intent": "intent", "ASR": "asr"}[section]
        candidate = {
            **self.config,
            section: new_section,
            "selected_module": {**self.config.get("selected_module", {}), section: new_selected},
        }
        try:
            async with self.ws_server.config_lock:
                modules = await self._blocking(initialize_modules, self.logger, candidate, **{flags[section]: True})
                commit((candidate.get("selected_module") or {}).get(section) or new_selected)
                old = getattr(self.ws_server, attr, None)
                setattr(self.ws_server, attr, modules[key])
            if old is not None and old is not modules[key] and not (_defer_llm_retire and section == "LLM"):
                in_use = any(
                    getattr(connections.get(item["session_id"]), key, None) is old
                    for item in connections.snapshot()
                )
                if not in_use:
                    self._retire(old, modules[key])
                elif section == "LLM":
                    llm_router.defer_retire(old)
            return {"applied": True, "note": "已生效，设备重新连接后使用新配置"}
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"热加载 {section} 失败: {e}")
            error = str(e).strip().rstrip("。.") or type(e).__name__
            return {
                "applied": False, "failed": True, "error": error,
                "note": f"已保存，但加载失败：{error}。服务仍在使用原来的配置，请检查后重试",
            }

    def _retire(self, old, new) -> None:
        if old is None or old is new or not callable(getattr(old, "shutdown", None)):
            return
        try:
            old.shutdown()
        except Exception as e:
            self.logger.bind(tag=TAG).warning(f"旧实例退役出错: {e}")

    def _push_config(self, key: str, value) -> None:
        self.config[key] = copy.deepcopy(value)
        for item in connections.snapshot():
            conn = connections.get(item["session_id"])
            if conn is not None:
                conn.config[key] = copy.deepcopy(value)

    def _sync_optional_config(self, key: str, merged: dict) -> None:
        if key in merged and merged[key] is not None:
            self._push_config(key, merged[key])
            return
        self.config.pop(key, None)
        for item in connections.snapshot():
            conn = connections.get(item["session_id"])
            if conn is not None and isinstance(getattr(conn, "config", None), dict):
                conn.config.pop(key, None)

    async def _rebind_conn_default_llm(self, conn, default_name: str, merged: dict) -> None:
        if isinstance((merged.get("LLM") or {}).get(default_name), dict):
            self.config.setdefault("LLM", {})[default_name] = copy.deepcopy(merged["LLM"][default_name])
        ok = await self._blocking(llm_router.switch, conn, default_name, remember=False)
        ws_llm = getattr(self.ws_server, "_llm", None)
        if ok is False:
            hr = getattr(conn, "hub_route", None)
            if isinstance(hr, dict):
                hr["current"] = default_name
            conn.llm_model_name = default_name
            dlg = await self._blocking(llm_router._dialogue_for, conn, default_name)
            if dlg is not None:
                conn.dialogue = dlg
            if ws_llm is not None:
                llm_router._attach(conn, ws_llm)
                conn.llm = ws_llm
        elif ws_llm is not None and conn.llm is not ws_llm and not llm_router.not_ready_reply(conn):
            cur_sm_llm = (self.config.get("selected_module") or {}).get("LLM")
            if cur_sm_llm == default_name:
                llm_router._attach(conn, ws_llm)
                conn.llm = ws_llm

    @staticmethod
    def _from_this_machine(request: web.Request) -> bool:
        if any(h in request.headers for h in AdminHandler._PROXY_FWD_HEADERS):
            return False
        return request.remote in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    async def handle_kiosk_llm(self, request: web.Request):
        if not self._from_this_machine(request):
            return self._error("仅限本机", 403)
        merged = await self._blocking(self._merged_ro)
        device = request.query.get("device")
        sess_rec = self._device_choice(device, merged)
        env_gem = os.environ.get("THINKSMART_ALLOW_GEMINI", "")
        memo = getattr(self, "_kiosk_llm_memo", None)
        subkey = (device or "", sess_rec or "", env_gem)
        if memo is not None and memo[0] is merged and memo[1] == subkey:
            raw_b, etag = memo[2], memo[3]
        else:
            payload = {"ok": True, **await self._kiosk_models(merged, device)}
            raw_b = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            etag = f'"{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
            self._kiosk_llm_memo = (merged, subkey, raw_b, etag)
        hdrs = {**SECURITY_HEADERS, "ETag": etag}
        if _etag_match(request.headers.get("If-None-Match"), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw_b, content_type="application/json", charset="utf-8", headers=hdrs)

    def _running_default(self, merged: dict):
        return (self.config.get("selected_module") or merged.get("selected_module") or {}).get("LLM")

    def _device_choice(self, device, merged: dict):
        """这台设备自己选的、现在还算数的模型（默认模型后来换过的不算），没有就是 None。"""
        return llm_router.choice_in(llm_router.store().get(device), self._running_default(merged)) if device else None

    async def _kiosk_models(self, merged: dict, device: str = None) -> dict:
        data = pages.describe_llm(merged)
        allow_gem = llm_router.gemini_enabled(merged)
        options = [
            {"kind": "api", "vendor": v["id"], "label": v["label"], "entry": v["entry"], "model": v["model"]}
            for v in data["vendors"]
            if v.get("configured") and (allow_gem or v["id"] != "gemini")
        ]
        grok_ent = (merged.get("LLM") or {}).get("GrokLLM")
        if isinstance(grok_ent, dict) and grok_ent.get("type") == "openai":
            g_url = str(grok_ent.get("base_url") or grok_ent.get("url") or "").strip()
            g_mod = str(grok_ent.get("model_name") or "").strip()
            g_key = str(grok_ent.get("api_key") or "").strip()
            if g_url and g_mod and g_key and not config_store.is_placeholder(g_key) and not any(o["entry"] == "GrokLLM" for o in options):
                options.append({"kind": "api", "vendor": "grok", "label": "xAI Grok", "entry": "GrokLLM", "model": g_mod})
        selected = data["selected"]
        name = self._device_choice(device, merged)
        if name and llm_router.model_ready(merged, name) and any(o["entry"] == name for o in options):
            selected = name
        sel_kind = pages.llm_kind(merged, selected) if selected else data["kind"]
        sel_vobj = catalog.VENDOR_BY_ENTRY.get(selected) if sel_kind == "api" else None
        return {
            "selected": selected, "default": data["selected"],
            "kind": sel_kind, "vendor": sel_vobj["id"] if sel_vobj else None, "options": options,
        }

    async def handle_kiosk_llm_use(self, request: web.Request):
        if not self._from_this_machine(request):
            return self._error("仅限本机", 403)
        body = await self._read_json(request)
        device = str(body.get("device") or "")
        if not device:
            return self._error("缺少 device", 400)
        merged = await self._blocking(self._merged_ro)
        kind = body.get("kind")
        if kind == "api" and str(body.get("vendor") or "").lower() == "gemini" and not llm_router.gemini_enabled(merged):
            return self._error("已按策略停用 Gemini 模型，请使用 GPT 或 DeepSeek 模型", 400)
        if kind == "sync":
            return self._json({"ok": True, "applied": True, "note": "已同步模型列表",
                               **await self._kiosk_models(merged, device)})
        if kind == "default":
            default_name = (merged.get("selected_module") or {}).get("LLM")
            await self._blocking(llm_router.store().forget, device)
            if default_name:
                for item in connections.snapshot():
                    conn = connections.get(item["session_id"])
                    if conn is not None and item["device_id"] == device:
                        try:
                            await self._rebind_conn_default_llm(conn, default_name, merged)
                        except Exception as e:
                            self.logger.bind(tag=TAG).warning(f"恢复设备 {device} 默认模型失败: {e}")
            return self._json({"ok": True, "applied": True, "note": "已恢复跟随后台默认模型",
                               **await self._kiosk_models(merged, device)})
        req_vid = str(body.get("vendor") or "")
        if req_vid == "grok":
            g_ent = (merged.get("LLM") or {}).get("GrokLLM") or {}
            g_ok = (
                g_ent.get("type") == "openai"
                and bool(str(g_ent.get("base_url") or g_ent.get("url") or "").strip())
                and bool(str(g_ent.get("model_name") or "").strip())
                and not config_store.is_placeholder(g_ent.get("api_key"))
            )
            if not g_ok:
                return self._error("xAI Grok 还没配置好，请先填写接口地址、模型和 API Key 并保存", 400)
            name = "GrokLLM"
        else:
            vendor = catalog.VENDOR_BY_ID.get(req_vid)
            if vendor is None:
                return self._error("不支持这个厂商", 404)
            name = vendor["entry"]
            if not pages.describe_vendor(vendor, merged)["configured"]:
                return self._error(f"{vendor['label']} 还没配置好，请先填写接口地址、模型和 API Key 并保存", 400)
        running = self.config.setdefault("LLM", {})
        if running.get(name) != merged["LLM"][name]:
            running[name] = copy.deepcopy(merged["LLM"][name])
        before = llm_router.store().get(device)
        await self._blocking(llm_router.save_choice, device, name, self._running_default(merged))
        for item in connections.snapshot():
            conn = connections.get(item["session_id"])
            if conn is None or item["device_id"] != device:
                continue
            try:
                ok = await self._blocking(llm_router.switch, conn, name, remember=False)
                error = "" if ok is not False else "模型没有配置好"
            except Exception as e:
                ok, error = False, str(e).strip() or type(e).__name__
            if ok is False:
                self.logger.bind(tag=TAG).error(f"在线连接 {item['session_id']} 切换模型 {name} 失败: {error}")
                if before:
                    await self._blocking(llm_router.store().put, device,
                                         {k: v for k, v in before.items() if k != "last_active"})
                else:
                    await self._blocking(llm_router.store().forget, device)
                return self._error(f"切换失败：{error}", 500)
        self.logger.bind(tag=TAG).info(f"设备 {device} 切换模型为 {name}（只这台设备）")
        return self._json({"ok": True, "applied": True, "note": "已切换，这台设备之后都用它",
                           **await self._kiosk_models(merged, device)})

    async def handle_kiosk_asr(self, request: web.Request):
        if not self._from_this_machine(request):
            return self._error("仅限本机", 403)
        asr = getattr(self.ws_server, "_asr", None)
        if not callable(getattr(asr, "recognize_pcm", None)):
            return self._error("当前语音识别不是本机模型", 501)
        ctype = str(getattr(request, "headers", {}).get("Content-Type") or "")
        in_rate = 16000
        for part in ctype.split(";")[1:]:
            k, _, v = part.strip().partition("=")
            if k.strip().lower() == "rate":
                try:
                    rv = int(v.strip().strip('"'))
                except ValueError:
                    return self._error("采样率参数无效", 400)
                if not (8000 <= rv <= 96000):
                    return self._error("采样率需在 8000..96000 Hz 之间", 400)
                in_rate = rv
        max_in_bytes = min(1920000, int(KIOSK_ASR_MAX_BYTES * max(1.0, in_rate / 16000.0)))
        content = getattr(request, "content", None)
        # StreamReader.read(n) may return just the first TCP fragment. Accumulate
        # bounded chunks to EOF, including for clients without Content-Length.
        if (getattr(request, "content_length", None) or 0) > max_in_bytes:
            return self._error("要 30 秒以内的单声道 16 位 PCM", 400)
        if hasattr(content, "iter_chunked"):
            buf = bytearray()
            try:
                async for part in content.iter_chunked(65536):
                    if len(buf) + len(part) > max_in_bytes:
                        return self._error("要 30 秒以内的单声道 16 位 PCM", 400)
                    buf.extend(part)
            except (ConnectionError, asyncio.IncompleteReadError):
                return self._error("录音接收中断", 400)
            pcm = bytes(buf)
        else:
            pcm = await content.read(max_in_bytes + 1) if hasattr(content, "read") else await request.read()
        if len(pcm) < 2 or len(pcm) > max_in_bytes:
            return self._error("要 30 秒以内的单声道 16 位 PCM", 400)
        if len(pcm) % 2 == 1:
            pcm = pcm[:-1]
        if in_rate == 16000 and (len(pcm) < 2 or len(pcm) > KIOSK_ASR_MAX_BYTES):
            return self._error("要 30 秒以内的 16kHz 单声道 16 位 PCM", 400)
        if in_rate != 16000:
            est_out_bytes = int(round((len(pcm) // 2) * 16000.0 / in_rate)) * 2
            if est_out_bytes < 2 or est_out_bytes > KIOSK_ASR_MAX_BYTES:
                return self._error("要 30 秒以内的 16kHz 单声道 16 位 PCM", 400)
        started = time.monotonic()

        remote_draft = getattr(request, "headers", {}).get("X-Remote-Draft") == "1"

        def _run_kiosk_asr(raw_pcm: bytes, rate_hz: int):
            p16 = _resample_kiosk_asr_pcm(raw_pcm, rate_hz) if rate_hz != 16000 else raw_pcm
            if len(p16) < 2 or len(p16) > KIOSK_ASR_MAX_BYTES:
                return None
            if remote_draft and callable(getattr(asr, "recognize_remote_pcm", None)):
                return asr.recognize_remote_pcm(p16)
            return asr.recognize_pcm(p16)

        try:
            text = await self._blocking_media(_run_kiosk_asr, pcm, in_rate)
        except Exception as e:
            self.logger.bind(tag=TAG).warning(f"/kiosk/asr 识别失败: {e}")
            return self._error("语音识别服务暂时不可用", 502)
        if text is None:
            return self._error("要 30 秒以内的 16kHz 单声道 16 位 PCM", 400)
        if text and remote_draft:
            # Reuse the configured substitutions without recording private
            # unsent drafts in the conversation recognition history.
            from core.agent.asr_text import apply_corrections, corrections_of
            text = apply_corrections(text, corrections_of(self.config))
        return self._json({"ok": True, "text": text, "ms": round((time.monotonic() - started) * 1000)})

    async def handle_kiosk_tts(self, request: web.Request):
        if not self._from_this_machine(request):
            return self._error("仅限本机", 403)
        body = await self._read_json(request)
        text = str(body.get("text") or "").strip()
        if not text or len(text) > KIOSK_TTS_MAX_CHARS:
            return self._error(f"text 要 1 到 {KIOSK_TTS_MAX_CHARS} 个字", 400)
        from core.providers.tts.base import TTSProviderBase
        if not TTSProviderBase._has_speakable_text(text):
            return self._error("text 不含可朗读文字", 400)
        started = time.monotonic()
        try:
            pcm = await self._blocking_tts(self._synthesize, text)
        except NotImplementedError:
            return self._error("当前语音合成不支持整句合成", 501)
        except Exception as e:
            self.logger.bind(tag=TAG).warning(f"/kiosk/tts 合成失败: {e}")
            pcm = None
        if not pcm:
            return self._error("合成失败，请检查语音合成服务能否访问", 502)
        self.logger.bind(tag=TAG).info(f"/kiosk/tts 合成 {len(text)} 字，用时 {time.monotonic() - started:.1f}s")
        return web.Response(body=_wav(pcm, KIOSK_TTS_RATE), content_type="audio/wav", headers=SECURITY_HEADERS)

    @staticmethod
    def _decode_tts_http_bytes(raw: bytes, ctype: str = "") -> bytes:
        if not raw:
            return b""
        ct = str(ctype or "").split(";")[0].strip().lower()
        fmt = ""
        if raw[:4] == b"RIFF":
            fmt = "wav"
        elif raw[:4] == b"OggS":
            fmt = "ogg"
        elif raw[:4] == b"fLaC":
            fmt = "flac"
        elif raw[:3] == b"ID3" or (len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0):
            fmt = "mp3"
        elif ct in ("audio/wav", "audio/x-wav", "audio/wave"):
            fmt = "wav"
        elif ct in ("audio/mpeg", "audio/mp3"):
            fmt = "mp3"
        elif ct in ("audio/ogg", "application/ogg"):
            fmt = "ogg"
        elif ct in ("audio/flac", "audio/x-flac"):
            fmt = "flac"
        if fmt:
            if fmt == "wav" and len(raw) <= 44:
                return b""
            from core.utils.util import decode_audio_bytes
            try:
                dec = decode_audio_bytes(raw, fmt, KIOSK_TTS_RATE)
            except Exception:
                return b""
            if not dec:
                return b""
            raw = dec
        elif ct.startswith("text/") or any(t in ct for t in ("json", "html", "xml")):
            return b""
        if len(raw) % 2 == 1:
            raw = raw[:-1]
        return raw if len(raw) >= 400 else b""

    def _synthesize(self, text: str) -> bytes:
        import socket
        import urllib.request as _ureq
        from core.providers.tts.dto.dto import InterfaceType
        from core.utils import mac_failover
        from core.utils.modules_initialize import initialize_tts

        sel_tts = str((self.config.get("selected_module") or {}).get("TTS") or "")
        tts_map = self.config.get("TTS") or {}

        def spare():
            # [r141] 平时用的声音没念出来：备用的（豆包，再是内置声音）
            bak = mac_failover.backup_tts_pcm_sync(text, KIOSK_TTS_RATE)
            return bak[:len(bak) & ~1] if bak and len(bak) >= 400 else b""

        if sel_tts != "IndexStreamTTS":
            mac_failover.primary_is_cloud("tts")
            if mac_failover.use_backup("tts"):   # 刚连不上过：先用备用的，提醒、闹钟不用再等一遍
                bak_pcm = spare()
                if bak_pcm:
                    return bak_pcm
        if sel_tts == "IndexStreamTTS":
            idx_cfg = tts_map.get("IndexStreamTTS") or {}
            a_url = str(idx_cfg.get("api_url") or "http://127.0.0.1:11996/tts").strip()
            voice = str(idx_cfg.get("private_voice") or idx_cfg.get("voice") or "xiaohe").strip()
            if a_url.startswith(("http://", "https://")):
                import requests as _reqs
                mac_failover.register_primary("tts", a_url)
                ckey = ("IndexStreamTTS", a_url, voice, text)
                if not mac_failover.use_backup("tts"):
                    with _KIOSK_TTS_CACHE_LOCK:
                        hit_pcm = _KIOSK_TTS_PCM_CACHE.get(ckey)
                    if hit_pcm:
                        return hit_pcm
                tried_backup = False
                if mac_failover.use_backup("tts"):
                    tried_backup = True
                    bak_pcm = mac_failover.backup_tts_pcm_sync(text, KIOSK_TTS_RATE)
                    if bak_pcm and len(bak_pcm) >= 400:
                        return bak_pcm[:len(bak_pcm) & ~1]
                try:
                    global _IDX_REQ_SESS, _IDX_REQ_AT
                    post_fn = _reqs.post
                    if getattr(_reqs.post, "__module__", "").startswith("requests"):
                        with _IDX_REQ_LOCK:
                            now_m = time.monotonic()
                            if _IDX_REQ_SESS is not None and _IDX_REQ_AT > 0.0 and (now_m - _IDX_REQ_AT) > 4.0:
                                try:
                                    _IDX_REQ_SESS.close()
                                except Exception:
                                    pass
                                _IDX_REQ_SESS = None
                            if _IDX_REQ_SESS is None:
                                _IDX_REQ_SESS = _reqs.Session()
                                _IDX_REQ_SESS.trust_env = False
                            _IDX_REQ_AT = now_m
                            post_fn = _IDX_REQ_SESS.post
                    with post_fn(
                        a_url,
                        json={"text": text, "character": voice},
                        timeout=(3.0, 18.0),
                        stream=True,
                        proxies={"http": None, "https": None},
                    ) as resp:
                        if resp.status_code != 200:
                            if resp.status_code >= 500 or resp.status_code in (401, 403, 404, 408, 429):
                                mac_failover.mark_failed("tts", f"HTTP_{resp.status_code}")
                            if not tried_backup:
                                bak_pcm = mac_failover.backup_tts_pcm_sync(text, KIOSK_TTS_RATE)
                                if bak_pcm and len(bak_pcm) >= 400:
                                    return bak_pcm[:len(bak_pcm) & ~1]
                            return b""
                        ctype = resp.headers.get("Content-Type", "")
                        buf = bytearray()
                        for ch in resp.iter_content(chunk_size=65536):
                            if ch:
                                buf.extend(ch)
                                if len(buf) > 4 * 1024 * 1024:
                                    break
                        raw = bytes(buf)
                    out = self._decode_tts_http_bytes(raw, ctype)
                    if out:
                        mac_failover.note_ok("tts")
                        if len(out) <= 524288:
                            with _KIOSK_TTS_CACHE_LOCK:
                                _KIOSK_TTS_PCM_CACHE[ckey] = out
                                while len(_KIOSK_TTS_PCM_CACHE) > 24 or sum(len(v) for v in _KIOSK_TTS_PCM_CACHE.values()) > 2 * 1024 * 1024:
                                    _KIOSK_TTS_PCM_CACHE.pop(next(iter(_KIOSK_TTS_PCM_CACHE)), None)
                        return out
                    mac_failover.mark_failed("tts", f"BAD_BODY_{str(ctype or '').split(';')[0].strip()[:20]}")
                    if not tried_backup:
                        bak_pcm = mac_failover.backup_tts_pcm_sync(text, KIOSK_TTS_RATE)
                        if bak_pcm and len(bak_pcm) >= 400:
                            return bak_pcm[:len(bak_pcm) & ~1]
                except Exception as e:
                    mac_failover.mark_failed("tts", type(e).__name__)
                    if not tried_backup:
                        bak_pcm = mac_failover.backup_tts_pcm_sync(text, KIOSK_TTS_RATE)
                        if bak_pcm and len(bak_pcm) >= 400:
                            return bak_pcm[:len(bak_pcm) & ~1]
            return b""
        elif sel_tts == "OpenAITTS":
            oa_cfg = tts_map.get("OpenAITTS") or {}
            a_url = str(oa_cfg.get("api_url") or "https://api.openai.com/v1/audio/speech").strip()
            mod = str(oa_cfg.get("model") or "tts-1").strip()
            voi = str(oa_cfg.get("private_voice") or oa_cfg.get("voice") or "alloy").strip()
            raw_ak = str(oa_cfg.get("api_key") or "").strip()
            ak = "" if config_store.is_placeholder(raw_ak) else raw_ak
            try:
                spd = max(0.5, min(2.0, float(oa_cfg.get("speed") if oa_cfg.get("speed") is not None else 1.0)))
            except (TypeError, ValueError):
                spd = 1.0
            if a_url.startswith(("http://", "https://")):
                prx = {}
                if "api.openai.com" in a_url.lower():
                    try:
                        with socket.create_connection(("127.0.0.1", 7890), timeout=0.3):
                            prx = {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
                    except OSError:
                        prx = {}
                hdrs = {"Content-Type": "application/json"}
                if ak:
                    try:
                        ak.encode("latin-1")
                        hdrs["Authorization"] = f"Bearer {ak}"
                    except UnicodeEncodeError:
                        pass
                try:
                    op = _ureq.build_opener(_ureq.ProxyHandler(prx))
                    req = _ureq.Request(
                        a_url,
                        data=json.dumps({"model": mod, "input": text, "voice": voi, "response_format": "pcm", "speed": spd}).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with op.open(req, timeout=20) as resp:
                        ctype = resp.headers.get("Content-Type", "") if getattr(resp, "headers", None) else ""
                        raw = resp.read(4 * 1024 * 1024)
                    out = self._decode_tts_http_bytes(raw, ctype)
                    if out:
                        mac_failover.note_ok("tts")
                        return out
                except Exception:
                    pass

        tts = initialize_tts(self.config)
        try:
            if tts.interface_type != InterfaceType.NON_STREAM:
                raise NotImplementedError
            try:
                pcm = tts.synthesize_pcm(text, KIOSK_TTS_RATE)
            except Exception as e:
                mac_failover.mark_failed("tts", type(e).__name__)
                pcm = spare()
                if not pcm:
                    raise
                return pcm
            if pcm:
                mac_failover.note_ok("tts")
                return pcm
            return spare() or pcm
        finally:
            enc = getattr(tts, "opus_encoder", None)
            if enc is not None and callable(getattr(enc, "close", None)):
                try:
                    enc.close()
                except Exception:
                    pass

    async def handle_kiosk_chat_history(self, request: web.Request):
        if not self._from_this_machine(request):
            return self._error("仅限本机", 403)
        device = request.query.get("device") or ""
        if not device:
            return self._error("缺少 device", 400)
        raw_limit = request.query.get("limit")
        if raw_limit:
            try:
                limit = max(1, min(int(raw_limit), 500))
            except ValueError:
                return self._error("limit 要是数字", 400)
        else:
            cfg = chat_history.settings(await self._blocking(self._merged_ro))
            limit = max(1, min(int(cfg["display_limit"]), 500))
        models = await self._blocking(chat_history.history, device, limit)
        import hashlib as _hl
        raw = json.dumps({"ok": True, "models": models}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        etag = f'"ch-{_hl.blake2b(raw, digest_size=8).hexdigest()}"'
        hdrs = {**SECURITY_HEADERS, "Cache-Control": "no-store", "ETag": etag}
        if _etag_match(request.headers.get("If-None-Match"), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw, content_type="application/json", charset="utf-8", headers=hdrs)

    async def handle_kiosk_chat_clear(self, request: web.Request):
        if not self._from_this_machine(request):
            return self._error("仅限本机", 403)
        body = await self._read_json(request)
        device = str(body.get("device") or "")
        if not device:
            return self._error("缺少 device", 400)
        online = [c for c in (connections.get(i["session_id"]) for i in connections.snapshot()
                              if i["device_id"] == device) if c is not None]
        merged = await self._blocking(self._merged_ro)
        model_opt = str(body.get("model") or "").strip() or None
        result = await self._blocking(chat_history.clear, device, merged, bool(body.get("memory_only")), online, model_opt)
        return self._json({"ok": True, **result})

    async def handle_kiosk_internal_reload(self, request: web.Request):
        if (
            not self._from_this_machine(request)
            or request.headers.get("X-TS-Internal-Reload") != "1"
            or "Origin" in request.headers
        ):
            return self._error("仅限本机内部服务调用", 403)
        body = await self._read_json(request)
        return self._json({"ok": True, "results": await self._kiosk_reload(body.get("sections") or [], body)})

    async def _kiosk_reload(self, raw_secs, body) -> dict:
        sections = [s for s in (raw_secs if isinstance(raw_secs, (list, tuple)) else ()) if s in ("LLM", "TTS", "ASR", "Intent")]
        prev_prompt = self.config.get("prompt")
        prev_weather_city = self.config.get("weather_city")
        old_ws_llm = getattr(self.ws_server, "_llm", None) if self.ws_server is not None else None
        evicted_llm_names = set()
        to_retire = []
        merged = await self._blocking(self._merged)
        self._sync_optional_config("asr_corrections", merged)
        self._sync_optional_config("asr_hotwords", merged)
        self._push_config("chat_history", merged.get("chat_history") or {})
        self._push_config("call_names", merged.get("call_names") or {})
        if "prompt" in merged:
            self.config["prompt"] = copy.deepcopy(merged["prompt"])
        self._sync_optional_config("weather_city", merged)
        for k in (
            "tts_audio_prebuffer_count", "tts_timeout", "tool_call_timeout", "exit_commands",
            "close_connection_no_voice_time", "end_prompt", "delete_audio",
            "wakeup_words", "enable_greeting", "enable_wakeup_words_response_cache",
            "enable_stop_tts_notify", "enable_websocket_ping", "tts_audio_send_delay",
            "system_error_response", "plugins", "admin", "VAD", "Intent",
        ):
            if k in merged:
                self._push_config(k, merged[k])
        if isinstance(merged.get("selected_module"), dict):
            cur_sm = self.config.setdefault("selected_module", {})
            for sm_k, sm_v in merged["selected_module"].items():
                if sm_k not in sections:
                    cur_sm[sm_k] = copy.deepcopy(sm_v)
            for item in connections.snapshot():
                c_sm = connections.get(item["session_id"])
                if c_sm is not None and isinstance(getattr(c_sm, "config", None), dict):
                    conn_sm = c_sm.config.setdefault("selected_module", {})
                    for sm_k, sm_v in merged["selected_module"].items():
                        if sm_k not in sections:
                            conn_sm[sm_k] = copy.deepcopy(sm_v)
        if "LLM" in raw_secs:
            new_llms = merged.get("LLM") or {}
            with llm_router._pool_lock:
                for p_name, (p_cfg, p_inst) in list(llm_router._pool.items()):
                    if p_cfg != new_llms.get(p_name):
                        llm_router._pool.pop(p_name, None)
                        evicted_llm_names.add(p_name)
                        to_retire.append(p_inst)
        if "exit_commands" in merged:
            ex_cmds = merged.get("exit_commands") or []
            for item in connections.snapshot():
                conn = connections.get(item["session_id"])
                if conn is not None and hasattr(conn, "cmd_exit"):
                    conn.cmd_exit = list(ex_cmds) if isinstance(ex_cmds, list) else ex_cmds
        if "chat_history" in merged:
            ch_cfg = chat_history.settings(merged)
            win = (int(ch_cfg["max_messages"]), int(ch_cfg["max_tokens"]))
            eff_win = win if ch_cfg["enabled"] else None
            for item in connections.snapshot():
                conn = connections.get(item["session_id"])
                if conn is None:
                    continue
                cur_m = item.get("model") or (merged.get("selected_module") or {}).get("LLM") or ""
                d_main = getattr(conn, "dialogue", None)
                if d_main is not None:
                    d_main.window = eff_win
                    if ch_cfg["enabled"]:
                        await self._blocking(chat_history.reconcile_online, conn, d_main, cur_m)
                hr = getattr(conn, "hub_route", None) or {}
                for m_name, d_sub in (hr.get("dialogues") or {}).items():
                    if d_sub is not None:
                        d_sub.window = eff_win
                        if ch_cfg["enabled"]:
                            await self._blocking(chat_history.reconcile_online, conn, d_sub, m_name)
        if "close_connection_no_voice_time" in merged:
            try:
                idle_sec = int(merged.get("close_connection_no_voice_time") or 120)
                for item in connections.snapshot():
                    conn = connections.get(item["session_id"])
                    if conn is not None and hasattr(conn, "timeout_seconds"):
                        conn.timeout_seconds = idle_sec + 60
            except (TypeError, ValueError):
                pass
        if "call_names" in raw_secs and "ASR" not in sections:
            if pages.describe_hotwords(merged).get("supported"):
                sections.append("ASR")
        results = {}
        if "VAD" in raw_secs:
            vad_name = (merged.get("selected_module") or {}).get("VAD") or "SileroVAD"
            vad_cfg = ((merged.get("VAD") or {}).get(vad_name)) or {}
            vad_ms = vad_cfg.get(pages.VAD_SILENCE_FIELD)
            vad_thr = vad_cfg.get("threshold")
            vad_thr_low = vad_cfg.get("threshold_low")
            instances = [getattr(self.ws_server, "_vad", None)]
            for item in connections.snapshot():
                conn = connections.get(item["session_id"])
                if conn is not None:
                    instances.append(getattr(conn, "vad", None))
                    if isinstance(vad_ms, int) and 200 <= vad_ms <= 5000:
                        asr = getattr(conn, "asr", None)
                        if getattr(asr, "interface_type", None) is not None and hasattr(asr, "end_window_size"):
                            asr.end_window_size = max(200, vad_ms)
            for vad in instances:
                if vad is None:
                    continue
                if isinstance(vad_ms, int) and 200 <= vad_ms <= 5000 and hasattr(vad, "silence_threshold_ms"):
                    vad.silence_threshold_ms = vad_ms
                try:
                    if vad_thr is not None and hasattr(vad, "vad_threshold"):
                        fv = float(vad_thr)
                        if 0.05 <= fv <= 0.95:
                            vad.vad_threshold = fv
                    if vad_thr_low is not None and hasattr(vad, "vad_threshold_low"):
                        fl = float(vad_thr_low)
                        if 0.02 <= fl <= 0.90:
                            vad.vad_threshold_low = fl
                    if hasattr(vad, "vad_threshold") and hasattr(vad, "vad_threshold_low") and vad.vad_threshold_low >= vad.vad_threshold:
                        vad.vad_threshold_low = max(0.02, round(vad.vad_threshold - 0.15, 2))
                except (TypeError, ValueError):
                    pass
            results["VAD"] = {"applied": True}
        for sec in sections:
            results[sec] = await self._apply(sec, _defer_llm_retire=True)
        if "LLM" in raw_secs and not body.get("reset_device_llm"):
            llm_applied = results.get("LLM", {}).get("applied", True)
            if llm_applied:
                if "LLM" not in sections and isinstance(merged.get("LLM"), dict):
                    self.config["LLM"] = copy.deepcopy(merged["LLM"])
                new_ws_llm = getattr(self.ws_server, "_llm", None) if self.ws_server is not None else None
                default_llm_cur = (self.config.get("selected_module") or {}).get("LLM")
                avail_llms = self.config.get("LLM") or {}
                for item in connections.snapshot():
                    conn = connections.get(item["session_id"])
                    if conn is None:
                        continue
                    cur_m_name = (getattr(conn, "hub_route", None) or {}).get("current") or getattr(conn, "llm_model_name", None)
                    try:
                        if cur_m_name and cur_m_name in evicted_llm_names and cur_m_name in avail_llms:
                            await self._blocking(llm_router.switch, conn, cur_m_name, remember=False)
                        elif old_ws_llm is not None and getattr(conn, "llm", None) is old_ws_llm and new_ws_llm is not None and new_ws_llm is not old_ws_llm:
                            if default_llm_cur:
                                await self._blocking(llm_router.switch, conn, default_llm_cur, remember=False)
                            if getattr(conn, "llm", None) is not new_ws_llm:
                                llm_router._attach(conn, new_ws_llm)
                                conn.llm = new_ws_llm
                    except Exception as e:
                        self.logger.bind(tag=TAG).warning(f"热同步在线连接模型实例失败: {e}")
        if "Intent" in raw_secs or "plugins" in raw_secs or "Intent" in sections:
            for item in connections.snapshot():
                conn = connections.get(item["session_id"])
                if conn is None:
                    continue
                cur_m = (
                    (getattr(conn, "hub_route", None) or {}).get("current")
                    or getattr(conn, "llm_model_name", None)
                    or llm_router.default_name(conn)
                )
                if cur_m:
                    try:
                        llm_router._apply_intent(conn, cur_m, live=True)
                    except Exception as e:
                        self.logger.bind(tag=TAG).warning(f"同步在线连接意图识别失败: {e}")
                fh = getattr(conn, "func_handler", None)
                if fh is not None and callable(getattr(fh, "upload_functions_desc", None)):
                    fh.upload_functions_desc()
        if "TTS" in sections:
            await self._blocking(self._clear_voice_caches, True)
        if "plugins" in raw_secs or "Intent" in raw_secs or "Intent" in sections or "weather_city" in merged:
            from core.utils.cache.manager import cache_manager, CacheType
            cache_manager.clear(CacheType.LOCATION)
            cache_manager.clear(CacheType.WEATHER)
            cache_manager.clear(CacheType.DEVICE_PROMPT)
        if "prompt" in merged:
            from core.utils.cache.manager import cache_manager, CacheType
            cache_manager.clear(CacheType.DEVICE_PROMPT)
        if body.get("reset_device_llm"):
            try:
                from plugins_func.functions.change_role import clear_all_device_roles
                clear_all_device_roles()
            except Exception:
                pass
            default_llm = (merged.get("selected_module") or {}).get("LLM")
            new_prompt = merged.get("prompt")
            st = llm_router.store()

            def _clear_all_device_llm():
                with st._lock:
                    data = st._read_all()
                    if data.get(st.namespace):
                        data[st.namespace] = {}
                        st._write_all(data)

            await self._blocking(_clear_all_device_llm)
            for item in connections.snapshot():
                conn = connections.get(item["session_id"])
                if conn is not None and default_llm:
                    try:
                        conn._active_role_template = ""
                        conn._active_role_lang = ""
                        await self._rebind_conn_default_llm(conn, default_llm, merged)
                        if isinstance(new_prompt, str) and new_prompt.strip() and getattr(conn, "dialogue", None):
                            conn.config["prompt"] = new_prompt
                            await self._blocking(conn._init_prompt_enhancement)
                    except Exception as e:
                        self.logger.bind(tag=TAG).warning(f"热同步在线连接默认模型失败: {e}")
        elif isinstance(merged.get("prompt"), str) and merged["prompt"].strip():
            new_prompt = merged["prompt"]
            prompt_changed = ("prompt" in raw_secs) or (new_prompt != prev_prompt)
            if prompt_changed:
                try:
                    from plugins_func.functions.change_role import clear_all_device_roles
                    clear_all_device_roles()
                except Exception:
                    pass
            ctx_changed = (
                prompt_changed
                or ("plugins" in raw_secs)
                or ("Intent" in raw_secs)
                or ("Intent" in sections)
                or ("TTS" in sections)
                or (merged.get("weather_city") != prev_weather_city)
            )
            if ctx_changed:
                for item in connections.snapshot():
                    conn = connections.get(item["session_id"])
                    if conn is not None and getattr(conn, "dialogue", None):
                        conn_cur_prompt = (getattr(conn, "config", None) or {}).get("prompt")
                        on_custom_persona = bool(
                            conn_cur_prompt
                            and prev_prompt
                            and conn_cur_prompt != prev_prompt
                            and conn_cur_prompt != new_prompt
                        )
                        if not prompt_changed and on_custom_persona:
                            continue
                        try:
                            if prompt_changed:
                                conn._active_role_template = ""
                                conn._active_role_lang = ""
                            conn.config["prompt"] = new_prompt
                            await self._blocking(conn._init_prompt_enhancement)
                        except Exception as e:
                            self.logger.bind(tag=TAG).warning(f"热更新在线连接系统提示词失败: {e}")
        if old_ws_llm is not None and "LLM" in sections:
            to_retire.append(old_ws_llm)
        if to_retire:
            cur_ws_llm = getattr(self.ws_server, "_llm", None) if self.ws_server is not None else None
            still_bound = {
                getattr(connections.get(item["session_id"]), "llm", None)
                for item in connections.snapshot()
            }
            for p_inst in to_retire:
                if p_inst is not cur_ws_llm:
                    if p_inst not in still_bound:
                        self._retire(p_inst, cur_ws_llm)
                    else:
                        llm_router.defer_retire(p_inst)
        if body.get("recycle_idle") or "TTS" in sections or "ASR" in sections:
            for item in connections.snapshot():
                conn = connections.get(item["session_id"])
                ws = getattr(conn, "websocket", None) if conn is not None else None
                is_busy = (
                    getattr(conn, "client_is_speaking", False)
                    or getattr(conn, "client_have_voice", False)
                    or getattr(conn, "_client_listening", False)
                    or getattr(conn, "_turn_processing", False)
                )
                if ws is not None and is_busy:
                    conn._reconnect_when_idle = True  # 聊完再说，见 ConnectionHandler.reconnect_if_idle
                elif ws is not None:
                    try:
                        await ws.send(json.dumps({"type": "server", "action": "reconnect_idle"}))
                    except Exception:
                        pass
        self.logger.bind(tag=TAG).info(f"本机内部触发配置热加载: sections={sections or 'dict-only'}")
        return results

    async def handle_kiosk_internal_voice(self, request: web.Request):
        if (
            not self._from_this_machine(request)
            or request.headers.get("X-TS-Internal-Reload") != "1"
            or "Origin" in request.headers
        ):
            return self._error("仅限本机内部服务调用", 403)
        merged = await self._blocking(self._merged_ro)
        now_m = time.monotonic()
        memo = getattr(self, "_kiosk_voice_memo", None)
        if memo is not None and memo[0] is merged and (now_m - memo[1]) < 5.0:
            raw_b, etag = memo[2], memo[3]
        else:
            payload = {"ok": True, **kiosk_voice.describe(merged)}
            raw_b = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            etag = f'"{hashlib.blake2b(raw_b, digest_size=8).hexdigest()}"'
            self._kiosk_voice_memo = (merged, now_m, raw_b, etag)
        hdrs = {**SECURITY_HEADERS, "ETag": etag}
        if _etag_match(request.headers.get("If-None-Match"), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw_b, content_type="application/json", charset="utf-8", headers=hdrs)

    async def handle_kiosk_internal_voice_save(self, request: web.Request):
        if (
            not self._from_this_machine(request)
            or request.headers.get("X-TS-Internal-Reload") != "1"
            or "Origin" in request.headers
        ):
            return self._error("仅限本机内部服务调用", 403)
        body = await self._read_json(request)
        try:
            merged = await self._blocking(self._merged_ro)
            result = await self._blocking(kiosk_voice.save, body.get("values"), merged, self.config_path)
        except ValueError as e:
            return self._error(str(e), 400)
        note = "没有修改"
        if result["changed"]:
            applied = await self._kiosk_reload(result["sections"], {"recycle_idle": True})
            if result["tts"]:
                await self._blocking(self._clear_voice_caches)
            note = next((r["note"] for r in applied.values() if isinstance(r, dict) and r.get("failed")), "")
            self.logger.bind(tag=TAG).info(f"大屏设置更新了语音参数: {', '.join(result['changed'])}")
        merged = await self._blocking(self._merged_ro)
        return self._json({"ok": True, "changed": result["changed"], "note": note, **kiosk_voice.describe(merged)})

    async def handle_kiosk_internal_memory(self, request: web.Request):
        if (
            not self._from_this_machine(request)
            or request.headers.get("X-TS-Internal-Reload") != "1"
            or "Origin" in request.headers
        ):
            return self._error("仅限本机内部服务调用", 403)
        merged = await self._blocking(self._merged_ro)
        devices = await self._blocking(chat_history.describe_memories, merged)
        return self._json({"ok": True, "devices": devices})

    async def handle_kiosk_internal_memory_save(self, request: web.Request):
        if (
            not self._from_this_machine(request)
            or request.headers.get("X-TS-Internal-Reload") != "1"
            or "Origin" in request.headers
        ):
            return self._error("仅限本机内部服务调用", 403)
        body = await self._read_json(request)
        device = str(body.get("device") or "")
        summary = body.get("summary")
        if not device or not isinstance(summary, str):
            return self._error("缺少 device 或 summary", 400)
        if len(summary) > 5000:
            return self._error("长期记忆最多 5000 字", 400)
        version = body.get("version")
        ok, memory = await self._blocking(
            chat_history.set_memory,
            device,
            summary,
            int(version) if isinstance(version, int) and not isinstance(version, bool) else None,
        )
        if not ok:
            return self._json({"ok": False, "error": "编辑期间小智自动更新了记忆，请刷新查看最新内容后再改", "memory": memory}, 409)
        return self._json({"ok": True, "memory": memory})

    async def handle_kiosk_internal_diag(self, request: web.Request):
        if (
            not self._from_this_machine(request)
            or request.headers.get("X-TS-Internal-Reload") != "1"
            or "Origin" in request.headers
        ):
            return self._error("仅限本机内部服务调用", 403)
        from core.agent import asr_text
        from core.agent.call_names import learner

        merged_d = await self._blocking(self._merged_ro)
        st_d = await self._blocking(collect_status, self.config, merged_d)
        ver = await self._blocking(self.updater.version)
        upd_st = await self._blocking(self.updater.status)
        return self._json({
            "ok": True,
            "asr_recent": asr_text.recent(),
            "call_learning": learner.status(),
            "hub_version": ver.get("current") or {},
            "hub_check": None,
            "hub_update": upd_st,
            "hub_checks": st_d.get("checks") or [],
            "active_sessions": len(connections.snapshot()),
        })

    def _clear_voice_caches(self, keep_wakeup_yaml: bool = False) -> None:
        from core.agent import call_names
        from core.utils import tts_phrase_cache

        call_names.clear_cache()
        tts_phrase_cache.clear()
        with _KIOSK_TTS_CACHE_LOCK:
            _KIOSK_TTS_PCM_CACHE.clear()
        cdir = call_names._cache_dir
        if cdir.is_dir():
            for fp in cdir.glob("*.opus"):
                fp.unlink(missing_ok=True)
        data_d = Path(self.config_path).parent if self.config_path else (updater.SERVER_DIR / "data")
        ww_y = data_d / ".wakeup_words.yaml"
        if not keep_wakeup_yaml and ww_y.is_file():
            ww_y.unlink(missing_ok=True)
        ww_assets = data_d.parent / "config" / "assets" / "wakeup_words"
        if ww_assets.is_dir():
            for fp in ww_assets.glob("*.wav"):
                fp.unlink(missing_ok=True)

    async def handle_kiosk_internal_diag_post(self, request: web.Request):
        if (
            not self._from_this_machine(request)
            or request.headers.get("X-TS-Internal-Reload") != "1"
            or "Origin" in request.headers
        ):
            return self._error("仅限本机内部服务调用", 403)
        from core.agent.call_names import learner

        body = await self._read_json(request)
        act = str(body.get("action") or "").strip()
        if act == "learn_start":
            target = str(body.get("target") or "").strip()[:64] or None
            learner.start(session_id=None, count=3, timeout=90, target=target)
            return self._json({"ok": True, "call_learning": learner.status()})
        if act == "learn_stop":
            learner.stop()
            return self._json({"ok": True, "call_learning": learner.status()})
        if act == "clear_tts_cache":
            await self._blocking(self._clear_voice_caches, bool(body.get("keep_wakeup_yaml")))
            return self._json({"ok": True, "note": "已清理唤醒词与呼名预合成音频缓存"})
        if act == "preview_prompt":
            import re as _re

            def _build_pv():
                merged_p = self._merged_ro()
                p_ov = body.get("prompt")
                if isinstance(p_ov, str):
                    merged_p = {**merged_p, "prompt": p_ov[:8000]}
                desc_p = pipeline.describe_prompt(merged_p)
                segs = desc_p.get("segments") or []
                base_seg = next((s for s in segs if s.get("id") == "base"), None) or {}
                tools_seg = next((s for s in segs if s.get("id") == "tools"), None) or {}
                raw_txt = str(base_seg.get("text") or "")
                clean_txt = _re.sub(r"\x01[^\x02]*\x02([^\x03]*)\x03", r"\1", raw_txt)
                return {
                    "template": pipeline._template_name(merged_p),
                    "rendered": clean_txt,
                    "tools": str(tools_seg.get("text") or ""),
                }

            pv = await self._blocking(_build_pv)
            return self._json({"ok": True, **pv})

        if act == "restart_hub":
            snap_conns = connections.snapshot()
            busy_voice = any(
                getattr(conn, "client_is_speaking", False) or getattr(conn, "client_have_voice", False) or getattr(conn, "_client_listening", False) or getattr(conn, "_turn_processing", False)
                for item in snap_conns
                for conn in (connections.get(item["session_id"]),)
                if conn is not None
            )
            if busy_voice and not body.get("force"):
                return self._error("当前有活跃语音对话连接，请等对话结束后再重启网关", 409)
            for item in snap_conns:
                conn = connections.get(item["session_id"])
                ws = getattr(conn, "websocket", None) if conn is not None else None
                if ws is not None:
                    try:
                        await ws.send(json.dumps({"type": "server", "action": "reconnect_idle"}))
                    except Exception:
                        pass

            def _schedule_hub_restart():
                import shutil as _sh
                import signal as _sig
                import subprocess as _sp
                if sys.platform.startswith("linux") and os.environ.get("INVOCATION_ID") and _sh.which("systemd-run"):
                    _sp.Popen(
                        ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                         "bash", "-c", "sleep 0.25 && systemctl --user restart xiaozhi-hub.service"],
                        stdin=_sp.DEVNULL, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, start_new_session=True,
                    )
                else:
                    os.kill(os.getpid(), _sig.SIGTERM)

            asyncio.get_running_loop().call_later(0.15, _schedule_hub_restart)
            return self._json({"ok": True, "note": "小智语音网关正在平滑重启"})
        return self._error("不支持的诊断动作", 400)
