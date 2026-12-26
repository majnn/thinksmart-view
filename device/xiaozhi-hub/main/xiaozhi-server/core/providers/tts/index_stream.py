from __future__ import annotations
import os
import copy
import re
from typing import NamedTuple
import time
import queue
import threading
import aiohttp
import asyncio
import requests
import traceback
from config.logger import setup_logging
from core.utils.tts import MarkdownCleaner
from core.providers.tts.base import TTSProviderBase
from core.utils import opus_encoder_utils, textUtils
from core.utils.util import decode_audio_bytes
from core.providers.tts.dto.dto import SentenceType, ContentType, InterfaceType

TAG = __name__
logger = setup_logging()

# [ThinkSmart] 连接复用：以前每句话都 asyncio.run（新事件循环）+ 新 ClientSession，每句都重新 TCP 握手，
# 偶发连不上就卡 2 秒。现在每个 TTS 线程固定一个事件循环和一个连接池，一轮回答里的句子复用同一条连接。
# 网关是 uvicorn，空闲 5 秒就关连接，这里 4 秒就主动放掉，避免拿到对方刚关掉的旧连接。
KEEPALIVE_SECONDS = 4.0
_local = threading.local()
_ORIG_REQ_POST = requests.post


def _sync_req_post(*args, **kwargs):
    if requests.post is not _ORIG_REQ_POST:
        return requests.post(*args, **kwargs)
    holder = globals().get("_local")
    if holder is None:
        return requests.post(*args, **kwargs)
    now_m = time.monotonic()
    sess = getattr(holder, "req_session", None)
    last_ts = getattr(holder, "req_ts", 0.0)
    if sess is not None and last_ts > 0.0 and (now_m - last_ts) > KEEPALIVE_SECONDS:
        try:
            sess.close()
        except Exception:
            pass
        sess = None
    if sess is None:
        from requests.adapters import HTTPAdapter
        sess = requests.Session()
        sess.trust_env = False
        ad = HTTPAdapter(pool_connections=1, pool_maxsize=2)
        sess.mount("http://", ad)
        sess.mount("https://", ad)
        holder.req_session = sess
    holder.req_ts = now_m
    return sess.post(*args, **kwargs)


class _MusePrefix(NamedTuple):
    sentence_id: str
    clause: str
    generation: int
    created: float


class TTSProvider(TTSProviderBase):
    _REMOTE_WARM = object()
    _preview_url = None
    _preview = None

    def prepare_muse_prefix(self, sid, clause, gen):
        # The WebSocket thread never touches the audio queue or HTTP response.
        if self.tts_text_queue.empty() and self._preview_url == self.api_url:
            self.tts_text_queue.put_nowait(_MusePrefix(sid, clause, gen, time.monotonic()))

    def _drop_preview(self):
        old, self._preview = self._preview, None
        if old is not None:
            old[-1].close()

    def _preview_valid(self, item):
        from core.utils import turn_gen
        return (not self.conn.client_abort and not self.conn.stop_event.is_set()
                and not turn_gen.stale(self.conn, item.generation)
                and time.monotonic() - item.created < 3.0)

    async def _open_preview(self, item):
        from core.utils import mac_failover
        self._drop_preview()
        if (self._preview_url != self.api_url or not self._preview_valid(item)
                or mac_failover.use_backup("tts") or not self.tts_text_queue.empty()
                or not re.fullmatch(r"[一-鿿]{4,36}[，。！？]", item.clause)):
            return
        # Run the same first-segment logic on an isolated buffer. Nothing is
        # queued for playback and nothing touches the encoder or phrase cache.
        view = copy.copy(self)
        view.tts_text_buff = [item.clause]
        view.processed_chars, view.is_first_sentence, view.tts_stop_request = 0, True, False
        segment = view._get_segment_text()
        if not segment:
            return
        text = self._speech_text(MarkdownCleaner.clean_markdown(segment))
        if not re.fullmatch(r"[一-鿿]{4,36}[，。！？]?", text):
            return
        url, voice = self.api_url, self.voice
        session = await self._thread_session()
        resp = await session.post(url, json={"text": text, "character": voice, "mode": "muse_preview"},
                                  allow_redirects=False, timeout=aiohttp.ClientTimeout(total=self.tts_timeout))
        if resp.status != 200 or resp.content_type != "application/octet-stream":
            resp.close()
            return
        self._preview = (item, text, url, voice, resp)
        holder = globals().get("_local") or self
        holder.aio_ts = time.monotonic()

    def _take_preview(self, sid, payload):
        if self._preview is None:
            return None
        item, text, url, voice, resp = self._preview
        self._preview = None
        if (item.sentence_id == sid and self._preview_valid(item)
                and self.api_url == url and payload == {"text": text, "character": voice}
                and not resp.content.exception() and not resp.content.at_eof()):
            lead = round((time.monotonic() - item.created) * 1000)
            logger.bind(tag=TAG).info(f"Muse verified TTS prefix lead_ms={lead}")
            return resp
        resp.close()
        return None

    def prepare_remote_reply(self):
        # The TTS worker owns the aiohttp loop. Never borrow its session
        # from the WebSocket thread or wait for the network on that thread.
        if self.tts_text_queue.empty():
            self.tts_text_queue.put_nowait(self._REMOTE_WARM)

    def __init__(self, config, delete_audio_file):
        cfg = config if isinstance(config, dict) else {}
        super().__init__(cfg, delete_audio_file)
        self.config = cfg
        self.interface_type = InterfaceType.SINGLE_STREAM
        if cfg.get("private_voice"):
            self.voice = cfg.get("private_voice")
        else:
            self.voice = cfg.get("voice", "xiaohe")
        self.api_url = cfg.get("api_url", "http://127.0.0.1:11996/tts")
        self.audio_format = "pcm"
        self.preserve_end_punct = True
        self.before_stop_play_files = []

        # 创建Opus编码器 需注意接口返回的采样率为24000
        self.opus_encoder = opus_encoder_utils.OpusEncoderUtils(
            sample_rate=24000, channels=1, frame_size_ms=60
        )

        # PCM缓冲区
        self.pcm_buffer = bytearray()

    def tts_text_priority_thread(self):
        """流式文本处理线程"""
        deferred_msg = None
        try:
            while not self.conn.stop_event.is_set():
                try:
                    if deferred_msg is not None:
                        message, deferred_msg = deferred_msg, None
                    else:
                        message = self.tts_text_queue.get(timeout=1)
                    if isinstance(message, _MusePrefix):
                        try:
                            self._thread_loop().run_until_complete(
                                asyncio.wait_for(self._open_preview(message), timeout=0.35))
                        except Exception:
                            self._drop_preview()
                        continue
                    if message is self._REMOTE_WARM:
                        self._drop_preview()
                        if self.tts_text_queue.empty():
                            try:
                                self._thread_loop().run_until_complete(
                                    asyncio.wait_for(self._prewarm_session(remote=True), timeout=0.25))
                            except Exception:
                                pass  # A failed probe never fails the turn.
                        continue
                    if self._preview is not None and (
                            message.sentence_id != self._preview[0].sentence_id
                            or not self._preview_valid(self._preview[0])):
                        self._drop_preview()
                    if self.conn.client_abort:
                        deferred_msg = None
                        logger.bind(tag=TAG).info("收到打断信息，终止TTS文本处理线程")
                        continue
                    if message.sentence_id != self.conn.sentence_id:
                        continue

                    if message.sentence_type == SentenceType.FIRST or getattr(self, "current_sentence_id", None) != message.sentence_id:
                        # 初始化参数
                        self.current_sentence_id = message.sentence_id
                        self.tts_stop_request = False
                        self.processed_chars = 0
                        self.tts_text_buff = []
                        self.is_first_sentence = True
                        self.tts_audio_first_sentence = True
                        self.before_stop_play_files.clear()
                    if message.sentence_type == SentenceType.FIRST:
                        if self.tts_text_queue.empty():
                            try:
                                self._thread_loop().run_until_complete(self._prewarm_session())
                            except Exception:
                                pass
                    elif ContentType.TEXT == message.content_type:
                        tok = message.content_detail or ""
                        self.tts_text_buff.append(tok)
                        if message.sentence_type == SentenceType.MIDDLE and not self._BATCH_PUNCT_STOP.intersection(tok):
                            for _ in range(32):
                                try:
                                    nxt = self.tts_text_queue.get_nowait()
                                except queue.Empty:
                                    break
                                if (
                                    nxt is not self._REMOTE_WARM and not isinstance(nxt, _MusePrefix)
                                    and nxt.sentence_id == message.sentence_id
                                    and nxt.sentence_type == SentenceType.MIDDLE
                                    and nxt.content_type == ContentType.TEXT
                                ):
                                    nt = nxt.content_detail or ""
                                    self.tts_text_buff.append(nt)
                                    if self._BATCH_PUNCT_STOP.intersection(nt):
                                        break
                                else:
                                    deferred_msg = nxt
                                    break
                        while not self._is_stopped(message.sentence_id):
                            segment_text = self._get_segment_text()
                            if not segment_text:
                                break
                            self.to_tts_single_stream(segment_text)

                    elif ContentType.FILE == message.content_type:
                        logger.bind(tag=TAG).info(
                            f"添加到音频文件列表: {message.content_file}"
                        )
                        if message.content_file and os.path.exists(message.content_file):
                            self._process_audio_file_stream(
                                message.content_file,
                                callback=lambda audio_data: self.handle_audio_file(audio_data, message.content_detail)
                            )

                    if message.sentence_type == SentenceType.LAST:
                        # 处理剩余文本
                        self._process_remaining_text_stream(True)

                except queue.Empty:
                    if self._preview is not None and not self._preview_valid(self._preview[0]):
                        self._drop_preview()
                    continue
                except Exception as e:
                    tb_ln = e.__traceback__.tb_lineno if getattr(e, "__traceback__", None) is not None else 0
                    logger.bind(tag=TAG).error(
                        f"处理TTS文本失败, 类型: {type(e).__name__}, 行号: {tb_ln}"
                    )
        finally:
            self._drop_preview()
            self._close_thread_loop()  # 连接结束：关掉这个线程的连接池和事件循环

    def _thread_loop(self):
        holder = globals().get("_local") or self
        loop = getattr(holder, "loop", None)
        if loop is None or loop.is_closed():
            loop = holder.loop = asyncio.new_event_loop()
            holder.session = None
            holder.session_loop = None
        return loop

    async def _thread_session(self):
        running_loop = asyncio.get_running_loop()
        holder = globals().get("_local") or self
        ka = globals().get("KEEPALIVE_SECONDS", 4.0)
        session = getattr(holder, "session", None)
        sess_loop = getattr(holder, "session_loop", None)
        last_aio = getattr(holder, "aio_ts", 0.0)
        expired = bool(session is not None and last_aio > 0.0 and (time.monotonic() - last_aio) > ka)
        if session is None or session.closed or sess_loop is not running_loop or expired:
            if session is not None and not session.closed and sess_loop is not None and not sess_loop.is_closed():
                try:
                    await session.close()
                except Exception:
                    pass
            session = aiohttp.ClientSession(
                trust_env=False, connector=aiohttp.TCPConnector(limit=4, keepalive_timeout=ka))
            holder.session = session
            holder.session_loop = running_loop
            holder.aio_ts = 0.0
        return session

    async def _prewarm_session(self, remote=False):
        url = str(getattr(self, "api_url", "") or "").strip()
        if not url or "127.0.0.1" in url or "localhost" in url or ":11996" in url:
            return
        try:
            from core.utils import mac_failover
            if mac_failover.use_backup("tts"):
                return
        except Exception:
            pass
        holder = globals().get("_local") or self
        last_aio = getattr(holder, "aio_ts", 0.0)
        probe = remote and url.endswith("/tts")
        if not probe and last_aio > 0.0 and (time.monotonic() - last_aio) <= 2.8:
            return
        session = await self._thread_session()
        if session is None:
            return
        try:
            t_pw = aiohttp.ClientTimeout(total=1.2, sock_connect=1.0)
            if probe:
                # The Mac gateway accepts GET v1/models, not HEAD tts. Ask
                # the same origin for explicit support before sending a prefix.
                self._preview_url = None
                async with session.get(url[:-4] + "/v1/models", timeout=t_pw, allow_redirects=False) as r:
                    body = await r.content.read(16384)
                    if r.status == 200 and len(body) < 16384 and r.headers.get("X-ThinkSmart-Muse-Preview") == "1":
                        self._preview_url = url
            else:
                async with session.head(url, timeout=t_pw) as r:
                    await r.read()
            holder.aio_ts = time.monotonic()
        except Exception:
            pass

    def _close_thread_loop(self):
        holder = globals().get("_local") or self
        req_sess = getattr(holder, "req_session", None)
        if req_sess is not None:
            try:
                req_sess.close()
            except Exception:
                pass
            holder.req_session = None
        loop = getattr(holder, "loop", None)
        if loop is None or loop.is_closed():
            return
        try:
            session = getattr(holder, "session", None)
            if session is not None and not session.closed:
                loop.run_until_complete(session.close())
        except Exception:
            pass
        finally:
            loop.close()
            holder.loop = holder.session = holder.session_loop = None
            holder.aio_ts = 0.0

    def _process_remaining_text_stream(self, is_last=False):
        """处理剩余的文本并生成语音
        Returns:
            bool: 是否成功处理了文本
        """
        full_text = "".join(self.tts_text_buff)
        remaining_text = full_text[self.processed_chars :]
        if remaining_text:
            segment_text = textUtils.get_string_no_punctuation_or_emoji(remaining_text)
            if segment_text:
                rt_strip = remaining_text.rstrip()
                if rt_strip and rt_strip[-1] in "！!？?，," and segment_text[-1] not in "！!？?，,。.;；":
                    segment_text = segment_text + rt_strip[-1]
                self.to_tts_single_stream(segment_text, is_last)
                self.processed_chars = len(full_text)
            else:
                self._process_before_stop_play_files()
        else:
            self._process_before_stop_play_files()

    def _speech_text(self, clean_text):
        if self._correct_words_pattern:
            return self._correct_words_pattern.sub(lambda m: self.correct_words[m.group(0)], clean_text)
        return clean_text

    def to_tts_single_stream(self, text, is_last=False):
        original_text = text
        try:
            clean_text = MarkdownCleaner.clean_markdown(text)
            speak_text = self._speech_text(clean_text)
            self._display_text = clean_text
            try:
                success = self._thread_loop().run_until_complete(self.text_to_speak(speak_text, is_last))
            finally:
                self._display_text = None
            if success:
                logger.bind(tag=TAG).info(f"语音生成成功: {original_text}")
            elif speak_text and speak_text.strip() and not (self.conn and self.conn.client_abort):
                logger.bind(tag=TAG).warning("本段语音未完成，不记录为生成成功")
        except Exception as exc:
            logger.bind(tag=TAG).error(f"语音生成失败，类型: {type(exc).__name__}")
            if is_last and not (self.conn and self.conn.client_abort):
                try:
                    self._process_before_stop_play_files()
                except Exception:
                    pass
        return None

    async def text_to_speak(self, text, is_last):
        """Retry a transient failure once, only before any audio has been emitted."""
        _dt = getattr(self, "_display_text", None)
        display_text = _dt if isinstance(_dt, str) and _dt else text
        payload = {"text": text, "character": self.voice}
        sid = getattr(self, "current_sentence_id", None)
        is_opus = (getattr(self.conn, "audio_format", "opus") != "pcm") if self.conn is not None else True
        enc_sr = int(getattr(self.opus_encoder, "sample_rate", 24000) or 24000)
        conn_sr = getattr(self.conn, "sample_rate", None) if self.conn is not None else None
        target_sr = int(conn_sr) if (isinstance(conn_sr, int) and not isinstance(conn_sr, bool) and conn_sr > 0) else enc_sr
        if is_opus and target_sr != enc_sr:
            old_enc = getattr(self, "opus_encoder", None)
            if old_enc is not None and callable(getattr(old_enc, "close", None)):
                try:
                    old_enc.close()
                except Exception:
                    pass
            self.opus_encoder = opus_encoder_utils.OpusEncoderUtils(
                sample_rate=target_sr, channels=1, frame_size_ms=60
            )
        ch = int(getattr(self.opus_encoder, "channels", 1) or 1)
        fms = int(getattr(self.opus_encoder, "frame_size_ms", 60) or 60)
        frame_bytes = int(target_sr * ch * fms / 1000 * 2)
        audio_started = False

        def stopped():
            stop_ev = getattr(self.conn, "stop_event", None) if self.conn else None
            ev_set = callable(getattr(stop_ev, "is_set", None)) and stop_ev.is_set() is True
            return bool(self.conn and (self.conn.client_abort or ev_set or
                (sid is not None and getattr(self.conn, "sentence_id", sid) != sid)))

        def emit(frame, end_of_stream=False):
            nonlocal audio_started
            if not is_opus and not frame:
                return
            if not audio_started:
                self.tts_audio_queue.put((SentenceType.FIRST, [], display_text, sid))
                audio_started = True
            if is_opus:
                self.opus_encoder.encode_pcm_to_opus_stream(
                    frame, end_of_stream=end_of_stream, callback=self.handle_opus)
            else:
                if end_of_stream and len(frame) < frame_bytes:
                    frame = frame + b"\x00" * (frame_bytes - len(frame))
                self.handle_opus(frame)

        if stopped():
            return False
        if not text or not text.strip() or not self._has_speakable_text(text):
            if is_last:
                self._process_before_stop_play_files()
            return False
        from core.utils import tts_phrase_cache
        cache_key = tts_phrase_cache.key(self, text, target_sr)
        cached_pcm = tts_phrase_cache.get(cache_key)
        if cached_pcm:
            if is_opus and hasattr(self.opus_encoder, "reset_state"):
                self.opus_encoder.reset_state()
            mv = memoryview(cached_pcm)
            off = 0
            total_len = len(mv)
            while off + frame_bytes <= total_len:
                if stopped():
                    return False
                emit(bytes(mv[off:off + frame_bytes]))
                off += frame_bytes
            rem_len = (total_len - off) & ~1
            if rem_len > 0:
                emit(bytes(mv[off:off + rem_len]), end_of_stream=True)
            elif is_opus and len(getattr(self.opus_encoder, "buffer", ())) > 0:
                emit(b"", end_of_stream=True)
            if is_last:
                self._process_before_stop_play_files()
            return True
        t0 = time.monotonic()
        if self._voice_lost(sid, slowly=True):   # [r141] 前面那句等了很久也没念出来：后面的不再等，直接出文字
            self._show_text_only(display_text, sid)
            if is_last:
                self._process_before_stop_play_files()
            return False
        # [ThinkSmart 2026-11-30 Claude] Mac 的合成连不上时，这一句改用备用合成（豆包，再是内置声音），见 core/utils/mac_failover.py
        from core.utils import mac_failover
        mac_failover.register_primary("tts", self.api_url)
        tried_backup = False
        if mac_failover.use_backup("tts"):
            tried_backup = True
            done = await self._speak_backup(text, is_last, emit, stopped, frame_bytes, target_sr, is_opus)
            if done or stopped():
                return bool(done)
            # 备用这一句也没出声：再试一次 Mac（可能只是探测误判）
        for attempt in range(2):
            if stopped():
                return False
            start, phase, received, retryable = time.monotonic(), "headers", 0, False
            try:
                timeout = aiohttp.ClientTimeout(total=self.tts_timeout,
                    connect=min(5.0, self.tts_timeout), sock_connect=min(2.0, self.tts_timeout),
                    sock_read=self.tts_timeout)  # TCP 握手正常约 0.1-0.2 秒；偶发连不上时 2 秒就重试，不再干等 5 秒
                session = await self._thread_session()
                pending = self._take_preview(sid, payload)
                async with (pending if pending is not None else session.post(self.api_url, json=payload, timeout=timeout)) as resp:
                    if resp.status != 200:
                        retryable = resp.status == 429 or resp.status >= 500
                        raise RuntimeError(f"HTTP {resp.status}")
                    resp_ct = str(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if resp_ct.startswith("text/") or any(t in resp_ct for t in ("json", "html", "xml")):
                        raise RuntimeError(f"BAD_CTYPE {resp_ct}")
                    phase = "audio"
                    self.pcm_buffer.clear()
                    raw_buf = bytearray()
                    cache_acc = bytearray() if cache_key is not None else None
                    cache_max_bytes = target_sr * ch * 2 * 10
                    src_sr = 24000
                    if is_opus and hasattr(self.opus_encoder, "reset_state"):
                        self.opus_encoder.reset_state()
                    cfg_d = getattr(self, "config", None)
                    try:
                        raw_pf = cfg_d.get("first_prebuffer_frames", 1) if isinstance(cfg_d, dict) else 1
                        prebuf_frames = int(raw_pf or 1) if self.tts_audio_first_sentence else 1
                    except (TypeError, ValueError):
                        prebuf_frames = 1
                    prebuffer_bytes, prebuffered = frame_bytes * max(1, prebuf_frames), False
                    header_checked = False
                    async for chunk in resp.content.iter_any():
                        if stopped():
                            self.pcm_buffer.clear()
                            return False
                        data = chunk[0] if isinstance(chunk, (list, tuple)) else chunk
                        if not data:
                            continue
                        received += len(data)
                        raw_buf.extend(data)
                        if not header_checked:
                            if len(raw_buf) < 44:
                                if bytes(raw_buf[:4]) in (b"R", b"RI", b"RIF", b"RIFF"):
                                    continue
                                header_checked = True
                            else:
                                if raw_buf[:4] == b"RIFF" and raw_buf[8:12] == b"WAVE":
                                    pos = 12
                                    found_data = False
                                    while pos + 8 <= len(raw_buf):
                                        cid = bytes(raw_buf[pos:pos + 4])
                                        csz = int.from_bytes(raw_buf[pos + 4:pos + 8], "little")
                                        if cid == b"fmt " and pos + 16 <= len(raw_buf):
                                            wav_sr = int.from_bytes(raw_buf[pos + 12:pos + 16], "little")
                                            if 8000 <= wav_sr <= 96000:
                                                src_sr = wav_sr
                                        if cid == b"data":
                                            del raw_buf[:pos + 8]
                                            found_data = True
                                            break
                                        nxt = pos + 8 + csz + (csz & 1)
                                        if nxt > len(raw_buf) and len(raw_buf) < 4096:
                                            break
                                        pos = nxt
                                    if not found_data and len(raw_buf) < 4096:
                                        continue
                                    if not found_data:
                                        del raw_buf[:44]
                                header_checked = True
                        if src_sr == target_sr:
                            if raw_buf:
                                self.pcm_buffer.extend(raw_buf)
                                raw_buf.clear()
                        else:
                            src_fb = max(2 * ch, int(src_sr * fms // 1000) * ch * 2)
                            while len(raw_buf) >= src_fb:
                                s_frame = bytes(raw_buf[:src_fb])
                                del raw_buf[:src_fb]
                                self.pcm_buffer.extend(self._resample_s16le_mono(s_frame, src_sr, target_sr))
                        if not prebuffered and len(self.pcm_buffer) < prebuffer_bytes:
                            continue
                        prebuffered = True
                        while len(self.pcm_buffer) >= frame_bytes:
                            frame = bytes(self.pcm_buffer[:frame_bytes])
                            del self.pcm_buffer[:frame_bytes]
                            if cache_acc is not None:
                                if len(cache_acc) + len(frame) <= cache_max_bytes:
                                    cache_acc.extend(frame)
                                else:
                                    cache_acc = None
                            emit(frame)
                    if stopped():
                        self.pcm_buffer.clear()
                        return False
                    if not header_checked and bytes(raw_buf[:4]) in (b"R", b"RI", b"RIF", b"RIFF"):
                        raw_buf.clear()
                    if raw_buf:
                        even_raw = bytes(raw_buf[:len(raw_buf) & ~1])
                        raw_buf.clear()
                        if even_raw:
                            self.pcm_buffer.extend(
                                even_raw if src_sr == target_sr else self._resample_s16le_mono(even_raw, src_sr, target_sr)
                            )
                    # Short utterances still flush without waiting for the five-frame buffer.
                    while len(self.pcm_buffer) >= frame_bytes:
                        frame = bytes(self.pcm_buffer[:frame_bytes])
                        del self.pcm_buffer[:frame_bytes]
                        if cache_acc is not None:
                            if len(cache_acc) + len(frame) <= cache_max_bytes:
                                cache_acc.extend(frame)
                            else:
                                cache_acc = None
                        emit(frame)
                    even_len = len(self.pcm_buffer) & ~1
                    if even_len:
                        tail = bytes(self.pcm_buffer[:even_len])
                        if cache_acc is not None:
                            if len(cache_acc) + len(tail) <= cache_max_bytes:
                                cache_acc.extend(tail)
                            else:
                                cache_acc = None
                        emit(tail, end_of_stream=True)
                    elif is_opus and len(getattr(self.opus_encoder, "buffer", ())) > 0:
                        emit(b"", end_of_stream=True)
                    self.pcm_buffer.clear()
                    if not audio_started:
                        retryable = True
                        raise RuntimeError("empty_audio")
                    if cache_acc:
                        tts_phrase_cache.put(cache_key, bytes(cache_acc))
                    holder_ts = globals().get("_local") or self
                    holder_ts.aio_ts = time.monotonic()
                    mac_failover.note_ok("tts")
                    if is_last:
                        self._process_before_stop_play_files()
                    return True
            except Exception as exc:
                self.pcm_buffer.clear()
                if hasattr(self.opus_encoder, "reset_state"):
                    self.opus_encoder.reset_state()
                transient = retryable or isinstance(exc, (
                    asyncio.TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError))
                logger.bind(tag=TAG).error(
                    f"TTS失败: {type(exc).__name__}, 阶段={phase}, 耗时={time.monotonic()-start:.2f}s, "
                    f"收到PCM={received}字节, 已开始音频={audio_started}, 尝试={attempt+1}")
                has_tts_bak = (not tried_backup) and mac_failover.has_backup("tts")
                is_conn_down = isinstance(exc, aiohttp.ClientConnectionError) or (phase == "headers" and isinstance(exc, asyncio.TimeoutError))
                once = is_conn_down and (tried_backup or self._voice_lost(sid))   # [r141] 这一轮已经知道连不上，后面每句只试一次
                if attempt == 0 and transient and not audio_started and not stopped() and not (has_tts_bak and is_conn_down) and not once:
                    logger.bind(tag=TAG).warning("TTS瞬时故障且尚未发送音频，重试一次")
                    await asyncio.sleep(0.25)
                    continue
                # [ThinkSmart 2026-11-30 Claude] 两次都没出声：记下 Mac 故障，这一句改用备用合成
                if not stopped():
                    mac_failover.mark_failed("tts", type(exc).__name__)
                    if not audio_started and not tried_backup:
                        if await self._speak_backup(text, is_last, emit, stopped, frame_bytes, target_sr, is_opus):
                            return True
                    # [r141] 哪边都没念出来（或者念到一半断了）：文字照样上屏，收尾时告诉屏幕
                    self._show_text_only("" if audio_started else display_text, sid, time.monotonic() - t0)
                # A failed non-final segment must not close the whole conversation.
                if is_last and not stopped():
                    self._process_before_stop_play_files()
                return False
        return False

    async def _speak_builtin(self, text, is_last, emit, stopped, frame_bytes, target_sr, is_opus):
        """[r141] 用内置声音（EdgeTTS，不用 Key）说这一句：没填豆包，或者豆包也没念出来时。
        没有可用的返回 None；出声了返回 True；被打断或者也失败了返回 False。"""
        from core.utils import mac_failover
        if mac_failover.builtin_voice_cfg() is None:
            return None
        t0 = time.monotonic()
        pcm = await mac_failover.builtin_tts_pcm(text, target_sr)
        src_sr = mac_failover.tts_rate(target_sr)
        if pcm and src_sr != target_sr:
            pcm = self._resample_s16le_mono(pcm, src_sr, target_sr)
        if not pcm or stopped():
            return False
        if is_opus and hasattr(self.opus_encoder, "reset_state"):
            self.opus_encoder.reset_state()
        whole = len(pcm) - len(pcm) % frame_bytes
        for off in range(0, whole, frame_bytes):
            if stopped():
                return False
            emit(pcm[off:off + frame_bytes])
        if len(pcm) > whole:
            emit(pcm[whole:], end_of_stream=True)
        elif is_opus and len(getattr(self.opus_encoder, "buffer", ())) > 0:
            emit(b"", end_of_stream=True)
        logger.bind(tag=TAG).info(f"内置声音完成: {text} ({time.monotonic() - t0:.2f}s)")
        if is_last:
            self._process_before_stop_play_files()
        return True

    async def _speak_backup(self, text, is_last, emit, stopped, frame_bytes, target_sr, is_opus):
        """[ThinkSmart 2026-11-30 Claude] 用备用合成说这一句，帧照常经 emit 送出：先豆包，再内置声音（r141）。
        没有备用返回 None（照旧走 Mac）；出声了返回 True；被打断或者也失败了返回 False（收尾由调用的地方做）。"""
        from core.utils import mac_failover
        cfg = mac_failover.backup_cfg("tts")
        done = None
        if cfg is not None:
            done = await self._speak_doubao(cfg, text, is_last, emit, stopped, frame_bytes, target_sr, is_opus)
        if not done and not stopped():
            builtin = await self._speak_builtin(text, is_last, emit, stopped, frame_bytes, target_sr, is_opus)
            done = done if builtin is None else builtin
        return done

    async def _speak_doubao(self, cfg, text, is_last, emit, stopped, frame_bytes, target_sr, is_opus):
        """豆包说这一句：出声了返回 True，被打断或者没出声返回 False。"""
        from core.utils import mac_failover
        src_sr = mac_failover.tts_rate(target_sr)
        buf, odd_rem, emitted = bytearray(), b"", False
        if is_opus and hasattr(self.opus_encoder, "reset_state"):
            self.opus_encoder.reset_state()
        t0 = time.monotonic()
        from contextlib import aclosing
        try:
            async with aclosing(mac_failover.doubao_tts_stream(cfg, text, target_sr)) as stream:
                async for chunk in stream:  # 被打断时 aclosing 马上关掉豆包的连接
                    if stopped():
                        return False
                    if src_sr != target_sr:
                        if odd_rem:
                            chunk = odd_rem + chunk
                            odd_rem = b""
                        if len(chunk) & 1:
                            odd_rem = chunk[-1:]
                            chunk = chunk[:-1]
                        if not chunk:
                            continue
                        chunk = self._resample_s16le_mono(chunk, src_sr, target_sr)
                    buf.extend(chunk)
                    while len(buf) >= frame_bytes:
                        emit(bytes(buf[:frame_bytes]))
                        del buf[:frame_bytes]
                        emitted = True
            if stopped():
                return False
            even = len(buf) & ~1
            if even:
                emit(bytes(buf[:even]), end_of_stream=True)
                buf.clear()
                emitted = True
            elif emitted and is_opus and len(getattr(self.opus_encoder, "buffer", ())) > 0:
                emit(b"", end_of_stream=True)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"备用合成（豆包）失败: {type(e).__name__} {str(e)[:120]}")
            if emitted and not stopped():
                even = len(buf) & ~1
                if even:
                    emit(bytes(buf[:even]), end_of_stream=True)
                elif is_opus and len(getattr(self.opus_encoder, "buffer", ())) > 0:
                    emit(b"", end_of_stream=True)
        if not emitted:
            return False
        logger.bind(tag=TAG).info(f"备用合成（豆包）完成: {text} ({time.monotonic() - t0:.2f}s)")
        if is_last:
            self._process_before_stop_play_files()
        return True


    def _conn_sample_rate(self) -> int:
        conn_sr = getattr(self.conn, "sample_rate", None) if getattr(self, "conn", None) is not None else None
        return int(conn_sr) if (isinstance(conn_sr, int) and not isinstance(conn_sr, bool) and conn_sr > 0) else 24000

    def audio_to_pcm_data_stream(
        self, audio_file_path, callback=None
    ):
        """音频文件转换为PCM编码，优先跟随连接协商采样率"""
        from core.utils.util import audio_to_data_stream
        return audio_to_data_stream(audio_file_path, is_opus=False, callback=callback, sample_rate=self._conn_sample_rate(), opus_encoder=None)

    def audio_to_opus_data_stream(
        self, audio_file_path, callback=None
    ):
        """音频文件转换为Opus编码，优先跟随连接协商采样率和独立编码器避免并发冲突"""
        from core.utils.util import audio_to_data_stream
        return audio_to_data_stream(audio_file_path, is_opus=True, callback=callback, sample_rate=self._conn_sample_rate(), opus_encoder=None)

    async def close(self):
        """资源清理"""
        await super().close()

    def _synthesize_pcm(self, text, sample_rate) -> bytes | None:
        """同步获取一段 16 位单声道 PCM（供预合成缓存与 /kiosk/tts 安全复用，不触碰流式会话或队列）。"""
        from core.utils import tts_phrase_cache, pcm_gain
        from core.utils.util import decode_audio_bytes
        if not text or not text.strip():
            return None
        k = tts_phrase_cache.key(self, text, sample_rate)
        cached = tts_phrase_cache.get(k)
        if cached is not None:
            return cached
        # [ThinkSmart 2026-11-30 Claude] Mac 连不上时用备用合成（豆包，再是内置声音）；备用的声音不进缓存
        from core.utils import mac_failover
        mac_failover.register_primary("tts", self.api_url)
        tried_backup = False
        if mac_failover.use_backup("tts"):
            tried_backup = True
            pcm = self._backup_pcm(text, sample_rate)
            if pcm:
                return pcm_gain.apply_gain(pcm, self.post_gain, sample_rate)
        req_timeout = (min(2.0, self.tts_timeout), self.tts_timeout)
        try:
            with _sync_req_post(
                self.api_url,
                json={"text": text, "character": self.voice},
                timeout=req_timeout,
                stream=True,
                proxies={"http": None, "https": None},
            ) as response:
                resp_ct = str(response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                bad_ct = resp_ct.startswith("text/") or any(t in resp_ct for t in ("json", "html", "xml"))
                if response.status_code != 200 or bad_ct:
                    if bad_ct:
                        mac_failover.mark_failed("tts", "BAD_CTYPE")
                    elif response.status_code >= 500 or response.status_code in (401, 403, 404, 408, 429):
                        mac_failover.mark_failed("tts", f"HTTP_{response.status_code}")
                    if not tried_backup:
                        pcm = self._backup_pcm(text, sample_rate)
                        if pcm:
                            return pcm_gain.apply_gain(pcm, self.post_gain, sample_rate)
                    return None
                pcm_buf = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    if chunk:
                        pcm_buf.extend(chunk)
                        if len(pcm_buf) > 16 * 1024 * 1024:
                            raise ValueError("TTS PCM response exceeds 16 MiB")
                raw = bytes(pcm_buf)
        except requests.RequestException as e:
            mac_failover.mark_failed("tts", type(e).__name__)
            if not tried_backup:
                pcm = self._backup_pcm(text, sample_rate)
                if pcm:
                    return pcm_gain.apply_gain(pcm, self.post_gain, sample_rate)
            raise
        if not raw:
            return None
        if raw[:4] == b"RIFF":
            pcm = decode_audio_bytes(raw, "wav", sample_rate)
        else:
            pcm = self._resample_s16le_mono(raw, 24000, sample_rate)
        if not pcm:
            return None
        mac_failover.note_ok("tts")
        pcm = pcm_gain.apply_gain(pcm, self.post_gain, sample_rate)
        tts_phrase_cache.put(k, pcm)
        return pcm

    def _backup_pcm(self, text, sample_rate):
        """[ThinkSmart 2026-11-30 Claude] 备用合成的整段 PCM（换成 sample_rate），没配或失败返回 None。"""
        from core.utils import mac_failover
        try:
            sr = int(sample_rate)
        except (TypeError, ValueError):
            sr = 24000
        pcm = mac_failover.backup_tts_pcm_sync(text, sr)
        if not pcm:
            return None
        src = mac_failover.tts_rate(sr)
        return self._resample_s16le_mono(pcm, src, sr) if src != sr else pcm

    @staticmethod
    def _resample_s16le_mono(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
        pcm = pcm[:len(pcm) & ~1]
        if not pcm or src_rate == dst_rate or dst_rate <= 0 or src_rate <= 0:
            return pcm
        import numpy as np
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        try:
            from core.utils.mp3_decode import _resample as _poly_resample
            res = _poly_resample(samples, src_rate, dst_rate)
            if res is not None:
                return np.clip(np.rint(res), -32768, 32767).astype(np.int16).tobytes()
        except Exception:
            pass
        n_out = max(1, int(round(len(samples) * dst_rate / src_rate)))
        x_old = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
        return np.clip(np.interp(x_new, x_old, samples), -32768, 32767).astype(np.int16).tobytes()

    @staticmethod
    def last_to_tts_used_backup() -> bool:
        return bool(getattr(_local, "last_to_tts_backup", False))

    def to_tts(self, text: str) -> list:
        """非流式TTS处理，用于测试、预热缓存及保存音频文件的场景（使用独立编码器保证线程安全）"""
        _local.last_to_tts_backup = False
        start_time = time.time()
        text = MarkdownCleaner.clean_markdown(text)
        if self._correct_words_pattern:
            text = self._correct_words_pattern.sub(lambda m: self.correct_words[m.group(0)], text)
        if not text or not self._has_speakable_text(text):
            return []

        payload = {"text": text, "character": self.voice}

        # [ThinkSmart 2026-11-30 Claude] Mac 连不上时用备用合成（豆包，再是内置声音）
        from core.utils import mac_failover
        mac_failover.register_primary("tts", self.api_url)
        tried_backup = False
        if mac_failover.use_backup("tts"):
            tried_backup = True
            frames = self._backup_opus_frames(text)
            if frames:
                return frames

        try:
            req_timeout = (min(2.0, self.tts_timeout), self.tts_timeout)
            with _sync_req_post(
                self.api_url, json=payload, timeout=req_timeout, stream=True, proxies={"http": None, "https": None}
            ) as response:
                resp_ct = str(response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                bad_ct = resp_ct.startswith("text/") or any(t in resp_ct for t in ("json", "html", "xml"))
                if response.status_code != 200 or bad_ct:
                    err_preview = ""
                    if hasattr(response, "iter_content"):
                        err_preview = next(response.iter_content(chunk_size=512), b"").decode("utf-8", errors="replace")[:200]
                    else:
                        err_preview = (response.text or "")[:200]
                    logger.bind(tag=TAG).error(f"TTS请求失败: {response.status_code}, {resp_ct}, {err_preview}")
                    if bad_ct:
                        mac_failover.mark_failed("tts", "BAD_CTYPE")
                    elif response.status_code >= 500 or response.status_code in (401, 403, 404, 408, 429):
                        mac_failover.mark_failed("tts", f"HTTP_{response.status_code}")
                    if not tried_backup:
                        return self._backup_opus_frames(text)
                    return []

                if hasattr(response, "iter_content"):
                    pcm_buf = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        if chunk:
                            pcm_buf.extend(chunk)
                            if len(pcm_buf) > 16 * 1024 * 1024:
                                raise ValueError("TTS PCM response exceeds 16 MiB")
                    raw_pcm = bytes(pcm_buf)
                else:
                    raw_pcm = response.content or b""
                logger.bind(tag=TAG).info(f"TTS请求成功: {text}, 耗时: {time.time() - start_time:.3f}秒")

                # 使用独立临时opus编码器处理PCM数据，兼容 RIFF WAV 返回与非 24kHz 采样率
                opus_datas = []
                target_sr = int(getattr(getattr(self, "conn", None), "sample_rate", 24000) or 24000)
                if raw_pcm[:4] == b"RIFF":
                    pcm_data = decode_audio_bytes(raw_pcm, "wav", target_sr)
                else:
                    pcm_data = self._resample_s16le_mono(raw_pcm, 24000, target_sr)
                if not pcm_data:
                    return []
                mac_failover.note_ok("tts")
                temp_encoder = opus_encoder_utils.OpusEncoderUtils(
                    sample_rate=target_sr, channels=1, frame_size_ms=60
                )
                try:
                    frame_bytes = int(
                        temp_encoder.sample_rate
                        * temp_encoder.channels
                        * temp_encoder.frame_size_ms
                        / 1000
                        / 1
                        * 2
                    )
                    for i in range(0, len(pcm_data), frame_bytes):
                        frame = pcm_data[i : i + frame_bytes]
                        if len(frame) < frame_bytes:
                            frame = frame + b"\x00" * (frame_bytes - len(frame))
                        temp_encoder.encode_pcm_to_opus_stream(
                            frame,
                            end_of_stream=(i + frame_bytes >= len(pcm_data)),
                            callback=lambda opus: opus_datas.append(opus)
                        )
                finally:
                    temp_encoder.close()

                return opus_datas

        except Exception as e:
            logger.bind(tag=TAG).error(f"TTS请求异常: {type(e).__name__}")
            if isinstance(e, requests.RequestException):
                mac_failover.mark_failed("tts", type(e).__name__)
                if not tried_backup:
                    return self._backup_opus_frames(text)
            return []

    def _backup_opus_frames(self, text: str) -> list:
        """[ThinkSmart 2026-11-30 Claude] to_tts 的备用：合成后用独立编码器编成 Opus 帧。"""
        _local.last_to_tts_backup = True
        target_sr = int(getattr(getattr(self, "conn", None), "sample_rate", 24000) or 24000)
        pcm_data = self._backup_pcm(text, target_sr)
        if not pcm_data:
            return []
        opus_datas = []
        temp_encoder = opus_encoder_utils.OpusEncoderUtils(sample_rate=target_sr, channels=1, frame_size_ms=60)
        try:
            frame_bytes = int(target_sr * 60 / 1000 * 2)
            for i in range(0, len(pcm_data), frame_bytes):
                frame = pcm_data[i: i + frame_bytes]
                if len(frame) < frame_bytes:
                    frame = frame + b"\x00" * (frame_bytes - len(frame))
                temp_encoder.encode_pcm_to_opus_stream(
                    frame, end_of_stream=(i + frame_bytes >= len(pcm_data)),
                    callback=lambda opus: opus_datas.append(opus))
        finally:
            temp_encoder.close()
        return opus_datas
