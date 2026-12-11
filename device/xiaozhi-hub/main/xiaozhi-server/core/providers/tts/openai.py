import math
import os
import threading
import time
import requests
from requests.adapters import HTTPAdapter
from core.admin import config_store
from core.utils.util import check_model_key
from core.providers.tts.base import TTSProviderBase
from config.logger import setup_logging

TAG = __name__
logger = setup_logging()
_ORIG_REQ_POST = requests.post
_TTS_SESS = None
_TTS_SESS_AT = 0.0
_TTS_SESS_LOCK = threading.Lock()


def _get_tts_session() -> requests.Session:
    global _TTS_SESS, _TTS_SESS_AT
    with _TTS_SESS_LOCK:
        now_m = time.monotonic()
        if _TTS_SESS is not None and _TTS_SESS_AT > 0.0 and (now_m - _TTS_SESS_AT) > 45.0:
            try:
                _TTS_SESS.close()
            except Exception:
                pass
            _TTS_SESS = None
        if _TTS_SESS is None:
            s = requests.Session()
            ad = HTTPAdapter(pool_connections=4, pool_maxsize=8)
            s.mount("https://", ad)
            s.mount("http://", ad)
            _TTS_SESS = s
        _TTS_SESS_AT = now_m
        return _TTS_SESS


class TTSProvider(TTSProviderBase):
    TTS_PARAM_CONFIG = [
        ("ttsRate", "speed", 0.25, 4, 1, lambda v: round(float(v), 2)),
    ]

    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        self.api_key = config.get("api_key")
        self.api_url = config.get("api_url", "https://api.openai.com/v1/audio/speech")
        self.model = config.get("model", "tts-1")
        if config.get("private_voice"):
            self.voice = config.get("private_voice")
        else:
            self.voice = config.get("voice", "alloy")
        raw_fmt = str(config.get("format") or "wav").strip().lower().lstrip(".")
        self.audio_file_type = raw_fmt if raw_fmt in ("wav", "mp3", "pcm", "opus", "aac", "flac") else "wav"

        # 处理空字符串及非法浮点数的情况
        speed = config.get("speed", "1.0")
        try:
            spd = float(speed) if speed not in (None, "") and not isinstance(speed, bool) else 1.0
        except (TypeError, ValueError):
            spd = 1.0
        self.speed = spd if math.isfinite(spd) and 0.25 <= spd <= 4.0 else 1.0

        # 应用百分比调整（如果存在），否则使用公有化配置
        self._apply_percentage_params(config)

        self.output_file = config.get("output_dir", "tmp/")
        model_key_msg = check_model_key("TTS", self.api_key)
        if model_key_msg:
            logger.bind(tag=TAG).error(model_key_msg)

    def generate_filename(self, extension=None):
        ext = extension if extension else f".{self.audio_file_type or 'wav'}"
        if not ext.startswith("."):
            ext = f".{ext}"
        return super().generate_filename(ext)

    async def text_to_speak(self, text, output_file):
        headers = {"Content-Type": "application/json"}
        ak = str(self.api_key or "").strip()
        if ak and not config_store.is_placeholder(ak):
            try:
                ak.encode("latin-1")
                headers["Authorization"] = f"Bearer {ak}"
            except UnicodeEncodeError:
                pass
        data = {
            "model": self.model,
            "input": text,
            "voice": self.voice,
            "response_format": self.audio_file_type,
            "speed": self.speed,
        }
        post_fn = _get_tts_session().post if requests.post is _ORIG_REQ_POST else requests.post
        req_to = (min(2.5, float(self.tts_timeout)), self.tts_timeout) if requests.post is _ORIG_REQ_POST else self.tts_timeout
        try:
            cm = post_fn(
                self.api_url, json=data, headers=headers, timeout=req_to, stream=True
            )
        except TypeError:
            cm = post_fn(
                self.api_url, json=data, headers=headers, timeout=self.tts_timeout
            )
        with cm as response:
            if response.status_code == 200:
                ctype = str((getattr(response, "headers", None) or {}).get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype.startswith("text/") or ctype in ("application/json", "application/problem+json", "application/xml"):
                    raise RuntimeError(f"OpenAI TTS返回非音频响应 ({ctype})")
                if hasattr(response, "iter_content"):
                    buf = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        if chunk:
                            buf.extend(chunk)
                            if len(buf) > 16 * 1024 * 1024:
                                raise RuntimeError("OpenAI TTS音频超出大小限制")
                    body = bytes(buf)
                else:
                    body = response.content or b""
                if not body or body.lstrip()[:1] in (b"{", b"<"):
                    raise RuntimeError("OpenAI TTS返回空音频或错误页")
                if output_file:
                    os.makedirs(os.path.dirname(output_file) or ".", exist_ok=True)
                    with open(output_file, "wb") as audio_file:
                        audio_file.write(body)
                else:
                    return body
            else:
                err_snip = (response.text or "")[:200]
                if ak and len(ak) >= 6:
                    err_snip = err_snip.replace(ak, "***")
                raise Exception(
                    f"OpenAI TTS请求失败: {response.status_code} - {err_snip}"
                )
