import json
import gzip
import time
import uuid
import asyncio
import websockets
from core.providers.asr.base import ASRProviderBase
from config.logger import setup_logging
from core.providers.asr.dto.dto import InterfaceType
from core.agent import asr_text  # [xiaozhi-hub]
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()


def _filled(value) -> str:
    """[xiaozhi-hub] 配置里"你的…""（选填）…"这类占位文本当作没填，不发给豆包。"""
    text = "" if value is None else str(value).strip()
    return "" if not text or "你" in text or text.startswith("（选填）") else text


def _mask(value: str) -> str:
    return f"{value[:4]}…" if value else ""


def _gunzip_bounded(data: bytes, max_bytes: int = 4 * 1024 * 1024) -> bytes:
    import io
    out = bytearray()
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
        while True:
            chunk = gz.read(65536)
            if not chunk:
                break
            out.extend(chunk)
            if len(out) > max_bytes:
                raise ValueError("gzip payload exceeds safety limit")
    return bytes(out)


# [xiaozhi-hub] 连不上豆包时（Key 不对、网络断了）：上游每个有声音的音频帧都重连一次，说一句话要连几十次。
# 失败后隔几秒再试，并让设备说一句提示（每分钟最多一次），免得设备一直不出声
RETRY_SECONDS = 3
NOTICE_SECONDS = 60
NOTICE_TEXT = "语音识别连不上，请在管理后台检查豆包的密钥和网络"


def _collect_segments(segments, result, pending, *, last, full):
    """定稿按时间段去重，同一句在不同时间说两次应保留两次。无时间戳时按收到的顺序。"""
    parts = result.get("utterances") or []
    text = result.get("text") or ""
    for part in parts:
        piece = part.get("text")
        if not piece:
            continue
        if part.get("definite") is not True:
            pending = True
            continue
        start, end = part.get("start_time"), part.get("end_time")
        key = (start, end) if isinstance(start, int) and isinstance(end, int) and end > start else (None, piece)
        if key not in segments:
            segments[key] = piece
            pending = False
    if not last:
        return pending or bool(text and not parts), ""

    # 末包可能没有新增文字，也可能只带 result.text。不能把未定稿的尾句截去后执行前半句。
    if pending and (parts or not text):
        return True, ""
    keys = list(segments)
    if all(start is not None for start, _ in keys):
        keys.sort()
    confirmed = "".join(segments[k] for k in keys)
    if text and (full or not parts):
        if full or text.startswith(confirmed):
            return False, text
        if not confirmed.endswith(text):
            confirmed += text
    return False, confirmed


class ASRProvider(ASRProviderBase):
    FINAL_TIMEOUT = 3.0

    def __init__(self, config, delete_audio_file):
        super().__init__()
        self.interface_type = InterfaceType.STREAM
        self.config = config
        self.text = ""
        self.asr_ws = None
        self.forward_task = None
        self.is_processing = False  # 添加处理状态标志
        self._is_stopping = False  # 添加停止标志，防止竞态条件
        self._dispatched_stop = False
        self._ws_seq = 0
        self._final_timer = None
        self._stop_sent = None
        self._retry_at = 0.0  # [xiaozhi-hub] 连接失败后，这个时间之前不再重连
        self._noticed_at = None

        # 配置参数
        # [xiaozhi-hub] 新版控制台只有一个 API Key（X-Api-Key）；旧版控制台用 appid + access_token
        self.api_key = _filled(config.get("api_key"))
        self.appid = _filled(config.get("appid"))
        self.access_token = _filled(config.get("access_token"))
        # 资源ID，用于区分不同的ASR模型（默认1.0模型小时版，v2版本使用seed-asr）
        self.resource_id = config.get("resource_id", "volc.bigasr.sauc.duration")

        self.boosting_table_name = _filled(config.get("boosting_table_name"))
        self.correct_table_name = _filled(config.get("correct_table_name"))
        self.output_dir = config.get("output_dir", "tmp/")
        self.delete_audio_file = delete_audio_file

        # 火山引擎ASR配置
        enable_multilingual = config.get("enable_multilingual", False)
        self.enable_multilingual = (
            False if str(enable_multilingual).lower() == "false" else True
        )
        if self.enable_multilingual:
            self.ws_url = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"
        else:
            self.ws_url = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
        self.uid = config.get("uid", "streaming_asr_service")
        self.workflow = config.get(
            "workflow", "audio_in,resample,partition,vad,fe,decode,itn,nlu_punctuate"
        )
        self.result_type = config.get("result_type", "single")
        self.format = config.get("format", "pcm")
        self.codec = config.get("codec", "pcm")
        self.rate = config.get("sample_rate", 16000)
        # language参数仅在多语种模式(bigmodel_nostream)下有效
        self.language = config.get("language") if self.enable_multilingual else None
        self.bits = config.get("bits", 16)
        self.channel = config.get("channel", 1)
        self.auth_method = config.get("auth_method", "token")
        self.secret = config.get("secret", "access_secret")
        end_window_size = config.get("end_window_size")
        self.end_window_size = int(end_window_size) if end_window_size else 200
        # [xiaozhi-hub] 后台维护的热词直接放进请求（热词直传），超出豆包上限的从后面截掉
        hotwords = [str(w) for w in config.get("hotwords") or []]
        self.hotwords, dropped = asr_text.doubao_hotwords(hotwords, self.enable_multilingual)
        if dropped:
            logger.bind(tag=TAG).warning(f"热词超出豆包上限，没有带上的 {len(dropped)} 个")

    async def open_audio_channels(self, conn):
        await super().open_audio_channels(conn)

    async def receive_audio(self, conn: "ConnectionHandler", pcm_frame, audio_have_voice):
        # 先调用父类方法处理基础逻辑
        await super().receive_audio(conn, pcm_frame, audio_have_voice)

        # 如果本次有声音，且之前没有建立连接
        if audio_have_voice and self.asr_ws is None and not self.is_processing:
            # 冷却期可能长于预卷。不能丢掉开头，恢复后仅识别后半句。
            if time.monotonic() < self._retry_at:
                self._fail_stream(conn, self._ws_seq)
                return
            self._ws_seq += 1
            my_seq = self._ws_seq
            self._dispatched_stop = False
            self._is_stopping = False
            conn.client_voice_stop = False
            self.text = ""
            dec = getattr(self, "decoder_opus", None)
            if callable(getattr(dec, "reset_state", None)):
                dec.reset_state()
            try:
                self.is_processing = True
                # 建立新的WebSocket连接
                headers = self.token_auth() if self.auth_method == "token" else None
                logger.bind(tag=TAG).info(f"正在连接ASR服务，资源: {self.resource_id}")

                ws = await websockets.connect(
                    self.ws_url,
                    additional_headers=headers,
                    max_size=4 * 1024 * 1024,
                    open_timeout=10,
                    ping_interval=None,
                    ping_timeout=None,
                    close_timeout=10,
                    compression=None,
                )

                # listen.start / abort 可能发生在等待连接期间。迟到的 WS 属于旧轮次。
                if my_seq != self._ws_seq or getattr(conn, "_closed", False):
                    await ws.close()
                    return
                self.asr_ws = ws

                # 发送初始化请求
                request_params = self.construct_request(str(uuid.uuid4()))
                try:
                    payload_bytes = str.encode(json.dumps(request_params))
                    payload_bytes = gzip.compress(payload_bytes, compresslevel=1)
                    full_client_request = self.generate_header()
                    full_client_request.extend((len(payload_bytes)).to_bytes(4, "big"))
                    full_client_request.extend(payload_bytes)

                    logger.bind(tag=TAG).info("发送初始化请求")
                    await ws.send(full_client_request)
                    if my_seq != self._ws_seq:
                        return

                    # 等待初始化响应
                    init_res = await asyncio.wait_for(ws.recv(), timeout=10)
                    if my_seq != self._ws_seq:
                        return
                    result = self.parse_response(init_res)
                    logger.bind(tag=TAG).info("收到初始化响应")

                    # 检查初始化响应
                    if "code" in result or "payload_msg" not in result or result.get("is_last_package"):
                        raise ValueError("ASR initialization failed")

                except Exception as e:
                    logger.bind(tag=TAG).error(f"发送初始化请求失败: {type(e).__name__}")
                    if hasattr(e, "__cause__") and e.__cause__:
                        logger.bind(tag=TAG).error(f"错误原因: {type(e.__cause__).__name__}")
                    raise e

                # 启动接收ASR结果的异步任务
                from core.utils import turn_gen
                ws_gen = turn_gen.current(conn)
                self.forward_task = asyncio.create_task(self._forward_asr_results(conn, my_seq, ws_gen))

                # 发送缓存的预卷音频数据（排除当前帧，当前帧将在下方统一发送，避免首帧重复）
                preroll_frames = conn.asr_audio[:-1][-25:] if conn.asr_audio else []
                if preroll_frames:
                    for cached_pcm in preroll_frames:
                        if my_seq != self._ws_seq:
                            return
                        await self._send_audio_frame(ws, cached_pcm)
                    if my_seq != self._ws_seq:
                        return
            except Exception as exc:
                if my_seq != self._ws_seq:
                    return
                logger.bind(tag=TAG).error(f"建立ASR连接失败: {type(exc).__name__}")
                self._fail_stream(conn, my_seq)
                await self._connect_failed(conn)
                return

        # 发送中的连接可能已经被新一轮替换。任何音频帧丢失都不能继续执行半句话。
        if self.asr_ws and self.is_processing and not self._is_stopping:
            seq = self._ws_seq
            try:
                await self._send_audio_frame(self.asr_ws, pcm_frame)
            except Exception as exc:
                logger.bind(tag=TAG).warning(f"发送音频失败: {type(exc).__name__}")
                self._fail_stream(conn, seq)
                return
            if seq != self._ws_seq:
                return

        if conn.client_listen_mode != "manual" and conn.client_voice_stop and not self._is_stopping:
            await self._send_stop_request(conn)

    async def _send_audio_frame(self, ws, pcm, *, last=False):
        payload = gzip.compress(pcm, compresslevel=1)
        header = self.generate_last_audio_default_header() if last else self.generate_audio_default_header()
        await asyncio.wait_for(ws.send(header + len(payload).to_bytes(4, "big") + payload),
                               timeout=self.FINAL_TIMEOUT)

    def _fail_stream(self, conn, seq):
        if seq != self._ws_seq:
            return
        inbox = getattr(conn, "audio_inbox", None)
        if inbox is not None:
            inbox.fail(conn, "audio_processing")
        else:
            self.stop_ws_connection()
            if conn is not None:
                conn.reset_audio_states()

    async def _connect_failed(self, conn) -> None:
        """[xiaozhi-hub] 隔几秒再重连；让设备提示一次。"""
        now = time.monotonic()
        self._retry_at = now + RETRY_SECONDS
        if self._noticed_at is not None and now - self._noticed_at < NOTICE_SECONDS:
            return
        if not getattr(conn, "tts", None):
            return
        self._noticed_at = now
        try:
            from core.handle.intentHandler import speak_txt
            from core.handle.sendAudioHandle import send_tts_message

            conn.client_abort = False
            conn.client_is_speaking = True
            conn.sentence_id = uuid.uuid4().hex
            await send_tts_message(conn, "start")
            speak_txt(conn, NOTICE_TEXT, record_dialogue=False)
        except Exception as e:  # 提示失败不影响后面重试
            logger.bind(tag=TAG).warning(f"提示连接失败时出错: {type(e).__name__}")

    async def _forward_asr_results(self, conn: "ConnectionHandler", ws_seq: int = None, ws_gen: int = None):
        from core.providers.asr.base import send_vad_event
        from core.utils import speaker_profile, turn_gen

        seq = self._ws_seq if ws_seq is None else ws_seq
        gen = turn_gen.current(conn) if ws_gen is None else ws_gen
        ws = self.asr_ws
        inbox = getattr(conn, "audio_inbox", None)
        epoch = getattr(inbox, "epoch", None)

        def current():
            return (ws is not None and self.asr_ws is ws and self._ws_seq == seq
                    and getattr(inbox, "epoch", None) == epoch
                    and not conn.stop_event.is_set() and not getattr(conn, "_closed", False)
                    and not turn_gen.stale(conn, gen))

        # single 逐句返回。只在本轮 WS 内保存定稿，绝不拿分句的 definite 当整轮结束。
        segments = {}
        pending = False
        try:
            while current():
                response = await ws.recv()
                if not current():
                    return
                packet = self.parse_response(response)
                payload = packet["payload_msg"]
                if "code" in packet or payload.get("error") or payload.get("code", 0) not in (0, 1000):
                    raise ValueError("ASR error response")
                last = packet["is_last_package"]
                pending, text = _collect_segments(
                    segments, payload.get("result") or {}, pending,
                    last=last, full=self.result_type == "full",
                )
                if not last:
                    continue
                if pending:
                    raise ValueError("unconfirmed ASR tail")
                if not self._is_stopping or self._dispatched_stop:
                    raise ValueError("unexpected ASR end")
                # 收末包和发送最后一帧是并发的。发送失败时不能提交之前的定稿。
                await self._stop_sent.wait()
                if not current():
                    return
                self._final_timer.cancel()
                self._final_timer = None
                self._dispatched_stop = True
                self.text = text
                frames = list(conn.asr_audio) or [b""]
                conn._last_utterance_voice_ms = getattr(conn, "vad_last_voice_time", 0)
                speaker_pcm = speaker_profile.take(conn)
                conn.reset_audio_states()
                if not self.text.strip():
                    self.stop_ws_connection()
                    await send_vad_event(conn, "empty")
                    return
                await self.handle_voice_stop(conn, frames, **({"speaker_pcm": speaker_pcm} if speaker_pcm else {}))
                return
        except Exception as exc:
            logger.bind(tag=TAG).warning(f"流式识别未完成: {type(exc).__name__}")
            if current():
                self._fail_stream(conn, seq)
        finally:
            if self._ws_seq == seq and self.asr_ws is ws:
                self.stop_ws_connection()
                if getattr(inbox, "epoch", None) == epoch:
                    conn.reset_audio_states()

    def stop_ws_connection(self):
        self._ws_seq = getattr(self, "_ws_seq", 0) + 1
        if getattr(self, "_final_timer", None) is not None:
            self._final_timer.cancel()
            self._final_timer = None
        task = getattr(self, "forward_task", None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        ws = self.asr_ws
        self.asr_ws = None
        if ws is not None:
            async def _safe_close(w):
                try:
                    await w.close()
                except Exception:
                    pass
            try:
                asyncio.create_task(_safe_close(ws))
            except RuntimeError:
                pass
        self._dispatched_stop = True
        self.text = ""
        self.is_processing = False
        self._is_stopping = False

    async def _send_stop_request(self, conn: "ConnectionHandler" = None):
        if self._is_stopping:
            return
        ws = self.asr_ws
        if ws is None:
            if conn is not None:
                from core.providers.asr.base import send_vad_event
                conn.reset_audio_states()
                await send_vad_event(conn, "empty")
            return

        # recv 可能早已阻塞，不能等下次 recv 才开始计时。一个截止时间覆盖尾帧发送和收尾。
        seq = self._ws_seq
        self._is_stopping = True
        self._stop_sent = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._final_timer = loop.call_later(self.FINAL_TIMEOUT, self._fail_stream, conn, seq)
        try:
            await self._send_audio_frame(ws, b"", last=True)
        except Exception as exc:
            logger.bind(tag=TAG).warning(f"发送结束帧失败: {type(exc).__name__}")
            self._fail_stream(conn, seq)
            return
        if self._ws_seq == seq:
            self._stop_sent.set()
            logger.bind(tag=TAG).debug("已发送结束音频帧")

    def construct_request(self, reqid):
        # [xiaozhi-hub] 没填的热词表名不发；后台维护的热词放在 context 里
        corpus = {k: v for k, v in (("boosting_table_name", self.boosting_table_name),
                                    ("correct_table_name", self.correct_table_name)) if v}
        if self.hotwords:
            corpus["context"] = json.dumps({"hotwords": [{"word": w} for w in self.hotwords]}, ensure_ascii=False)
        req = {
            "user": {"uid": self.uid},
            "request": {
                "reqid": reqid,
                "workflow": self.workflow,
                "show_utterances": True,
                "result_type": self.result_type,
                "sequence": 1,
                "end_window_size": self.end_window_size,
                "corpus": corpus,
            },
            "audio": {
                "format": self.format,
                "codec": self.codec,
                "rate": self.rate,
                "bits": self.bits,
                "channel": self.channel,
                "sample_rate": self.rate,
            },
        }

        if not self.api_key:  # 旧版控制台
            req["app"] = {"appid": self.appid, "token": self.access_token}

        # language参数仅在多语种模式下添加
        if self.enable_multilingual and self.language:
            req["audio"]["language"] = self.language

        logger.bind(tag=TAG).debug("ASR请求参数已构造")
        return req

    @staticmethod
    def _loggable(req: dict) -> dict:
        """[xiaozhi-hub] 写日志用：token 只留前 4 位。"""
        if "app" not in req:
            return req
        return {**req, "app": {**req["app"], "token": _mask(req["app"].get("token") or "")}}

    def token_auth(self):
        if self.api_key:  # [xiaozhi-hub] 新版控制台
            return {
                "X-Api-Key": self.api_key,
                "X-Api-Resource-Id": self.resource_id,
                "X-Api-Connect-Id": str(uuid.uuid4()),
            }
        return {
            "X-Api-App-Key": self.appid,
            "X-Api-Access-Key": self.access_token,
            "X-Api-Resource-Id": self.resource_id,
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }

    def generate_header(
        self,
        version=0x01,
        message_type=0x01,
        message_type_specific_flags=0x00,
        serial_method=0x01,
        compression_type=0x01,
        reserved_data=0x00,
        extension_header: bytes = b"",
    ):
        header = bytearray()
        header_size = int(len(extension_header) / 4) + 1
        header.append((version << 4) | header_size)
        header.append((message_type << 4) | message_type_specific_flags)
        header.append((serial_method << 4) | compression_type)
        header.append(reserved_data)
        header.extend(extension_header)
        return header

    def generate_audio_default_header(self):
        return self.generate_header(
            version=0x01,
            message_type=0x02,
            message_type_specific_flags=0x00,
            serial_method=0x01,
            compression_type=0x01,
        )

    def generate_last_audio_default_header(self):
        return self.generate_header(
            version=0x01,
            message_type=0x02,
            message_type_specific_flags=0x02,
            serial_method=0x01,
            compression_type=0x01,
        )

    def parse_response(self, res: bytes) -> dict:
        try:
            # 检查响应长度
            if len(res) < 4:
                logger.bind(tag=TAG).error(f"响应数据长度不足: {len(res)}")
                return {"error": "响应数据长度不足"}

            # 获取消息头
            header = res[:4]
            hdr_size = max(4, (header[0] & 0x0F) * 4)
            message_type = header[1] >> 4
            flags = header[1] & 0x0F

            message_compression = res[2] & 0x0F
            # 如果是错误响应
            if message_type == 0x0F:  # SERVER_ERROR_RESPONSE
                code = int.from_bytes(res[4:8], "big", signed=False) if len(res) >= 8 else -1
                msg_length = int.from_bytes(res[8:12], "big", signed=False) if len(res) >= 12 else 0
                raw_err = res[12:12 + msg_length] if 0 < msg_length <= len(res) - 12 else res[12:]
                if message_compression == 0x01 and raw_err:
                    raw_err = _gunzip_bounded(raw_err)
                try:
                    error_msg = json.loads(raw_err.decode("utf-8")) if raw_err else {"error": ""}
                except Exception:
                    error_msg = {"error": raw_err.decode("utf-8", "replace")[:400]}
                return {
                    "code": code,
                    "msg_length": msg_length,
                    "payload_msg": error_msg,
                }

            # 0x01 表示有序号，0x02 才表示末包（末包的序号也可以是正数）。
            if message_type != 0x09 or hdr_size > len(res):
                raise ValueError("invalid ASR response header")
            offset = hdr_size
            if flags & 0x01:
                offset += 4
            elif (not flags & 0x04 and len(res) >= hdr_size + 8
                  and int.from_bytes(res[hdr_size + 4:hdr_size + 8], "big") == len(res) - hdr_size - 8):
                # 兼容旧版未设置序号标志却附带序号的响应。
                offset += 4
            if flags & 0x04:
                offset += 4  # event
            if len(res) < offset + 4:
                raise ValueError("missing ASR payload size")
            length = int.from_bytes(res[offset:offset + 4], "big")
            raw_payload = res[offset + 4:]
            if length != len(raw_payload):
                raise ValueError("incomplete ASR payload")
            if message_compression == 0x01 and raw_payload:
                raw_payload = _gunzip_bounded(raw_payload)
            payload = json.loads(raw_payload.decode("utf-8")) if raw_payload else {}
            return {"is_last_package": bool(flags & 0x02), "payload_msg": payload}

        except Exception as e:
            logger.bind(tag=TAG).error(f"解析响应失败: {type(e).__name__}")
            logger.bind(tag=TAG).error(f"响应数据长度: {len(res)} 字节")
            raise

    def recognize_pcm(self, pcm: bytes) -> str:
        """整段 16kHz 16-bit 单声道 PCM 同步识别（供 /kiosk/asr 使用）。"""
        from core.utils import mac_failover

        if not pcm or len(pcm) < 2:
            return ""
        c = {
            "api_key": self.api_key,
            "appid": self.appid,
            "access_token": self.access_token,
            "resource_id": self.resource_id,
        }
        has_own = bool(self.api_key or (self.appid and self.access_token))
        if has_own:
            try:
                return asyncio.run(asyncio.wait_for(mac_failover.doubao_asr_once(c, pcm, timeout=10.0), 11.0))
            except Exception as e:
                bak = mac_failover.backup_asr_sync(pcm, timeout=10.0)
                if bak is not None:
                    return bak
                raise RuntimeError(f"豆包语音识别失败: {type(e).__name__}") from e
        bak = mac_failover.backup_asr_sync(pcm, timeout=10.0)
        if bak is not None:
            return bak
        raise RuntimeError("豆包语音识别尚未配置密钥")

    async def speech_to_text(self, opus_data, session_id, artifacts=None):
        result = self.text
        self.text = ""  # 清空text
        return result, None

    async def close(self):
        task = self.forward_task
        self.stop_ws_connection()
        if task is not None and task is not asyncio.current_task():
            await asyncio.gather(task, return_exceptions=True)
        self.forward_task = None


async def check_connection(config: dict, timeout: float = 10) -> dict:
    """[xiaozhi-hub] 管理后台的"测试连接"：建连（鉴权、资源 ID 不对会被拒绝）并发初始化请求，收到正常回应就算通过。
    不发音频：一段静音可能被当成无效音频报错，反而让人以为 Key 不对。

    返回 {"ok": True, "seconds": 用时} 或 {"ok": False, "error": 给用户看的原因}。
    """
    provider = ASRProvider({**config, "hotwords": []}, True)
    started = time.time()

    def packet(header, payload: bytes) -> bytes:
        data = gzip.compress(payload, compresslevel=1)
        return bytes(header + len(data).to_bytes(4, "big") + data)

    try:
        async with websockets.connect(provider.ws_url, additional_headers=provider.token_auth(),
                                      open_timeout=timeout, close_timeout=2, compression=None) as ws:
            request = json.dumps(provider.construct_request(str(uuid.uuid4()))).encode()
            await ws.send(packet(provider.generate_header(), request))
            result = provider.parse_response(await asyncio.wait_for(ws.recv(), timeout))
            if "code" in result and result["code"] != 1000:
                return {"ok": False, "error": f"识别服务返回错误 {result['code']}：{str(result.get('payload_msg'))[:200]}"}
    except websockets.InvalidStatus as e:
        status = e.response.status_code
        body = (e.response.body or b"").decode("utf-8", "replace")[:200]
        if status in (401, 403):
            return {"ok": False, "error": f"鉴权失败（{status}）：Key 不对，或者没有开通这个资源。{body}".strip()}
        return {"ok": False, "error": f"识别服务拒绝连接（{status}）：{body}".strip()}
    except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as e:
        return {"ok": False, "error": f"连不上豆包识别服务，请检查网络：{type(e).__name__} {str(e)[:120]}".strip()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    return {"ok": True, "seconds": round(time.time() - started, 1)}
