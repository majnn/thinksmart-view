"""OpenAI 兼容的语音识别（/v1/audio/transcriptions）。

[ThinkSmart 本地改动，独立覆盖，官方文件不动] 用来把对话识别交给 MacBook 上的语音服务（SenseVoice /
Qwen3-ASR，经公网网关），比板子上本机识别每句快 0.3～0.9 秒。和官方版本的区别：
- 不阻塞事件循环：请求放到线程池里发（官方版在协程里直接 requests.post，识别期间整个 hub 卡住）；
- 有超时：连接 connect_timeout（默认 1.5 秒）、总 timeout（默认 8 秒），官方版没有超时、可能一直等；
- 连不上（连接错误/连接超时/5xx）且还没拿到结果时立刻重试 retries 次（默认 1 次）；
- 音频在内存里拼成 WAV 直接上传，不写临时文件；
- 默认不走系统代理（hub 环境里有 mihomo 代理变量，家里到 Mac 不需要绕代理），use_proxy: true 可恢复；
- 可选 language 表单字段；没配 api_key 就不带 Authorization 头。
- 可选 prompt 表单字段（OpenAI 接口同名参数）：交给 Qwen3-ASR 当上下文，让家里常说的人名地名更容易认对；
  填 "@default" 表示用 Mac 端 asr_context.txt 里维护的那份常用词（2026-11-05）。
原有配置项（base_url / model_name / api_key / output_dir）含义不变，其他 openai 类型的条目照常能用。
"""
import io
import json
import math
import os
import time
import wave
import asyncio
import concurrent.futures
import threading
from typing import Optional, Tuple, List

import requests

from config.logger import setup_logging
from core.providers.asr.dto.dto import InterfaceType
from core.providers.asr.base import ASRProviderBase

TAG = __name__
logger = setup_logging()

# hub 每次对话都会新建一个识别实例；全局线程池共享长连接池，避免跨线程重复握手
_SESSIONS: dict[bool, requests.Session] = {}
_SESSION_AT: dict[bool, float] = {}
_SESSIONS_LOCK = threading.Lock()
_PREWARM_INFLIGHT: set[tuple[str, bool]] = set()
_PREWARM_LOCK = threading.Lock()
_PREWARM_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr-prewarm")
_ORIG_REQ_SESSION_CLS = requests.Session


def _session(use_proxy: bool) -> requests.Session:
    import time
    with _SESSIONS_LOCK:
        now_m = time.monotonic()
        s = _SESSIONS.get(use_proxy)
        last_at = _SESSION_AT.get(use_proxy, 0.0)
        if s is not None and last_at > 0.0 and (now_m - last_at) > 45.0:
            try:
                s.close()
            except Exception:
                pass
            _SESSIONS.pop(use_proxy, None)
            s = None
        if s is None:
            from requests.adapters import HTTPAdapter
            s = requests.Session()
            s.trust_env = use_proxy
            ad = HTTPAdapter(pool_connections=4, pool_maxsize=8)
            s.mount("https://", ad)
            s.mount("http://", ad)
            _SESSIONS[use_proxy] = s
        _SESSION_AT[use_proxy] = now_m
        return s


class ASRProvider(ASRProviderBase):
    def __init__(self, config: dict, delete_audio_file: bool):
        self.interface_type = InterfaceType.NON_STREAM
        self.api_key = config.get("api_key")
        self.api_url = config.get("base_url")
        self.model = config.get("model_name")
        self.language = config.get("language")
        self.prompt = str(config.get("prompt") or "").strip()
        self.output_dir = config.get("output_dir") or "tmp/"
        self.delete_audio_file = delete_audio_file
        def _pos_float(val, default: float) -> float:
            if val is None or isinstance(val, bool):
                return default
            try:
                f = float(val)
                return f if math.isfinite(f) and f > 0 else default
            except (TypeError, ValueError):
                return default

        self.timeout = _pos_float(config.get("timeout"), 8.0)
        self.connect_timeout = _pos_float(config.get("connect_timeout"), 1.5)
        raw_retries = config.get("retries")
        try:
            self.retries = max(0, 1 if raw_retries is None or isinstance(raw_retries, bool) else int(raw_retries))
        except (TypeError, ValueError):
            self.retries = 1
        self.use_proxy = bool(config.get("use_proxy", False))
        os.makedirs(self.output_dir, exist_ok=True)

    def requires_file(self) -> bool:
        return False

    @staticmethod
    def _wav(pcm: bytes) -> bytes:
        pcm = pcm[:len(pcm) & ~1]
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm)
        return buf.getvalue()

    def _post(self, wav: bytes) -> str:
        from core.admin import config_store
        ak = str(self.api_key or "").strip()
        headers = {}
        if ak and not config_store.is_placeholder(ak):
            try:
                ak.encode("latin-1")
                headers["Authorization"] = f"Bearer {ak}"
            except UnicodeEncodeError:
                pass
        data = {"model": self.model}
        if self.language:
            data["language"] = self.language
        if self.prompt:
            data["prompt"] = self.prompt
        last = None
        eff_retries = self.retries
        try:
            from core.utils import mac_failover as _mf_asr
            if _mf_asr.has_backup("asr"):
                eff_retries = 0
        except Exception:
            pass
        for attempt in range(eff_retries + 1):
            start = time.monotonic()
            try:
                sess = _session(getattr(self, "use_proxy", False))
                post_kw = dict(files={"file": ("audio.wav", wav, "audio/wav")},
                               data=data, headers=headers,
                               timeout=(self.connect_timeout, self.timeout))
                try:
                    cm = sess.post(self.api_url, stream=True, **post_kw)
                except TypeError:
                    cm = sess.post(self.api_url, **post_kw)
                with cm as resp:
                    if resp.status_code >= 500 and attempt < eff_retries:
                        raise requests.ConnectionError(f"HTTP {resp.status_code}")
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    try:
                        if hasattr(resp, "iter_content"):
                            buf = bytearray()
                            for chunk in resp.iter_content(chunk_size=65536):
                                if chunk:
                                    buf.extend(chunk)
                                    if len(buf) > 1048576:
                                        raise RuntimeError("ASR response too large")
                            payload = json.loads(buf.decode("utf-8"))
                        else:
                            payload = resp.json()
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise RuntimeError("invalid JSON") from exc
                if not isinstance(payload, dict):
                    raise RuntimeError("invalid JSON")
                with _SESSIONS_LOCK:
                    _SESSION_AT[getattr(self, "use_proxy", False)] = time.monotonic()
                text = str(payload.get("text") or "")
                logger.bind(tag=TAG).info(
                    f"远程识别 {self.model}：{len(wav) / 32000:.1f} 秒音频，用时 {time.monotonic() - start:.2f} 秒"
                    + (f"（第 {attempt + 1} 次）" if attempt else ""))
                return text
            except (requests.ConnectionError, requests.exceptions.ConnectTimeout) as e:
                last = e
                logger.bind(tag=TAG).warning(
                    f"远程识别连接失败（{type(e).__name__}，{time.monotonic() - start:.2f} 秒），"
                    + ("重试" if attempt < eff_retries else "放弃"))
        raise last

    def prewarm(self) -> None:
        """Non-blocking WAN TCP/keep-alive prewarm triggered once user speech starts."""
        url = str(getattr(self, "api_url", "") or "").strip()
        if not url or "127.0.0.1" in url or "localhost" in url or requests.Session is not _ORIG_REQ_SESSION_CLS:
            return
        try:
            from core.utils import mac_failover
            if mac_failover.use_backup("asr"):
                return
        except Exception:
            pass
        use_proxy = bool(getattr(self, "use_proxy", False))
        now_m = time.monotonic()
        with _SESSIONS_LOCK:
            last_at = _SESSION_AT.get(use_proxy, 0.0)
            if use_proxy in _SESSIONS and last_at > 0.0 and (now_m - last_at) <= 2.8:
                return
        key = (url, use_proxy)
        with _PREWARM_LOCK:
            if key in _PREWARM_INFLIGHT:
                return
            _PREWARM_INFLIGHT.add(key)

        def _do_prewarm():
            try:
                now2 = time.monotonic()
                with _SESSIONS_LOCK:
                    old_s = _SESSIONS.get(use_proxy)
                    old_at = _SESSION_AT.get(use_proxy, 0.0)
                    if old_s is not None and old_at > 0.0 and (now2 - old_at) > 4.0:
                        try:
                            old_s.close()
                        except Exception:
                            pass
                        _SESSIONS.pop(use_proxy, None)
                sess = _session(use_proxy)
                resp = sess.head(url, timeout=(min(1.2, self.connect_timeout), 1.5))
                try:
                    resp.close()
                except Exception:
                    pass
                with _SESSIONS_LOCK:
                    _SESSION_AT[use_proxy] = time.monotonic()
            except Exception:
                pass
            finally:
                with _PREWARM_LOCK:
                    _PREWARM_INFLIGHT.discard(key)

        try:
            _PREWARM_POOL.submit(_do_prewarm)
        except Exception:
            with _PREWARM_LOCK:
                _PREWARM_INFLIGHT.discard(key)

    @staticmethod
    def _is_client_input_error(exc: Exception) -> bool:
        if not isinstance(exc, RuntimeError):
            return False
        msg = str(exc)
        return msg in ("HTTP 400", "HTTP 413", "HTTP 415", "HTTP 422")

    def recognize_pcm(self, pcm: bytes) -> str:
        """给 hub 的 /kiosk/asr 用（设备客户端复核唤醒词 wake_verify=hub 及讲题语音输入）：同步识别一段 16kHz 单声道
        16 位 PCM，只返回文字。Mac 连不上时自动走豆包备用识别。"""
        from core.utils import mac_failover
        even_pcm = pcm[:len(pcm) // 2 * 2]
        if not even_pcm:
            return ""
        mac_failover.register_primary("asr", getattr(self, "api_url", ""))
        tried_backup = False
        if mac_failover.use_backup("asr"):
            tried_backup = True
            bak = mac_failover.backup_asr_sync(even_pcm)
            if bak is not None:
                return bak
        try:
            text = self._post(self._wav(even_pcm))
            mac_failover.note_ok("asr")
            return text
        except Exception as e:
            if not self._is_client_input_error(e):
                mac_failover.mark_failed("asr", type(e).__name__)
                if not tried_backup:
                    bak = mac_failover.backup_asr_sync(even_pcm)
                    if bak is not None:
                        return bak
            if isinstance(e, RuntimeError):
                raise
            raise RuntimeError(type(e).__name__) from None

    async def speech_to_text(self, opus_data: List[bytes], session_id: str, artifacts=None) -> Tuple[Optional[str], Optional[str]]:
        if artifacts is None or not artifacts.pcm_bytes or len(artifacts.pcm_bytes) < 2:
            return "", None
        # [ThinkSmart 2026-11-30 Claude] Mac 连不上时这一句改用备用识别（豆包），见 core/utils/mac_failover.py
        from core.utils import mac_failover
        mac_failover.register_primary("asr", getattr(self, "api_url", ""))
        tried_backup = False
        if mac_failover.use_backup("asr"):
            tried_backup = True
            text = await mac_failover.backup_asr(artifacts.pcm_bytes)
            if text is not None:
                return text, artifacts.file_path
        try:
            wav = self._wav(artifacts.pcm_bytes)
            text = await asyncio.get_running_loop().run_in_executor(None, self._post, wav)
            mac_failover.note_ok("asr")
            return text, artifacts.file_path
        except Exception as e:
            # 连接错误的文字里带完整 URL（含网关令牌），只记类型；HTTP 状态码可以记
            detail = f": {e}" if isinstance(e, RuntimeError) else ""
            logger.bind(tag=TAG).error(f"语音识别失败: {type(e).__name__}{detail}")
            if not self._is_client_input_error(e):
                mac_failover.mark_failed("asr", type(e).__name__)
                if not tried_backup:
                    text = await mac_failover.backup_asr(artifacts.pcm_bytes)
                    if text is not None:
                        return text, artifacts.file_path
            return "", None
