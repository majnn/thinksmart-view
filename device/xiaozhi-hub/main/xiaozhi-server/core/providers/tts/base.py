import os
import re
import math
import time
import uuid
import queue
import asyncio
import threading
import traceback
import unicodedata

from core.utils import p3
from datetime import datetime
from core.utils import textUtils
from typing import Callable, Any, Optional
from abc import ABC, abstractmethod
from config.logger import setup_logging
from core.utils import opus_encoder_utils, pcm_gain, tts_phrase_cache
from core.utils.tts import MarkdownCleaner, convert_percentage_to_range
from core.handle.sendAudioHandle import sendAudioMessage
from core.utils.util import audio_bytes_to_data_stream, audio_to_data_stream, decode_audio_bytes, pcm_to_data_stream
from core.providers.tts.dto.dto import (
    TTSMessageDTO,
    SentenceType,
    ContentType,
    InterfaceType,
)

TAG = __name__
logger = setup_logging()


class TTSProviderBase(ABC):
    # [xiaozhi-hub] 解码后再乘的增益（子类把调大音量从合成服务挪到这里时设置，见 edge.py）
    post_gain = 1.0
    # [r141] 一句话最多试几次、试到第几秒就不再试。以前固定 5 次、不看时间：内置声音每次最多等 30 秒，
    # 连不上时一句话能卡两分半，屏幕上什么都没有
    SYNTH_TRIES = 3
    SYNTH_BUDGET = 15.0

    _NON_SPEAKABLE_RE = re.compile(
        r"[\s\.,!?;:，。！？；：、…~～—－\-_`'\"“”‘’「」『』（）()\[\]【】《》<>#*+|/\\]+"
    )
    _SENTENCE_SPLIT_RE = re.compile(r"([。！？!?；;\n])")
    _DEFAULT_PUNCT_TUPLE = ("。", "？", "?", "！", "!", "；", ";", "：")
    _DEFAULT_PUNCT_SET = frozenset(_DEFAULT_PUNCT_TUPLE)
    _DEFAULT_FIRST_PUNCT_TUPLE = ("，", "、", ",", "。", "？", "?", "！", "!", "；", ";", "：")
    _DEFAULT_FIRST_PUNCT_SET = frozenset(_DEFAULT_FIRST_PUNCT_TUPLE)

    @classmethod
    def _has_speakable_text(cls, text: str) -> bool:
        cleaned = cls._NON_SPEAKABLE_RE.sub("", str(text or ""))
        if not cleaned:
            return False
        return any(unicodedata.category(ch)[0] in ("L", "N") for ch in cleaned)

    def __init__(self, config, delete_audio_file):
        self.config = config if isinstance(config, dict) else {}
        self.interface_type = InterfaceType.NON_STREAM
        self.conn = None
        self.delete_audio_file = delete_audio_file
        self.audio_file_type = "wav"
        self.output_file = config.get("output_dir", "tmp/")
        self.tts_timeout = float(config.get("tts_timeout", 15))
        if not math.isfinite(self.tts_timeout) or self.tts_timeout <= 0:
            raise ValueError("tts_timeout must be a positive finite number")
        self.tts_text_queue = queue.Queue()
        self.tts_audio_queue = queue.Queue()
        self.tts_audio_first_sentence = True
        self.before_stop_play_files = []
        self.report_on_last = False
        # sentence_id 到文本的映射，用于流式TTS获取正确的字幕文本
        self._sentence_text_map = {}
        # 加载替换词，用于一次性正则替换
        raw_words = config.get("correct_words", [])
        self.correct_words = {}
        for item in raw_words:
            parts = item.split("|", 1)
            if len(parts) == 2:
                self.correct_words[parts[0]] = parts[1]
        # 构建正则表达式，使用最长匹配优先（排序后转义拼接）
        if self.correct_words:
            # 按key长度降序排列，长的先匹配，避免短词部分干扰
            sorted_keys = sorted(self.correct_words.keys(), key=len, reverse=True)
            pattern_str = "|".join(re.escape(k) for k in sorted_keys)
            self._correct_words_pattern = re.compile(pattern_str)
            # 构建反向替换正则，用于将TTS服务返回的替换后文本还原为原始文本（字幕显示）
            reverse_map = {v: k for k, v in self.correct_words.items()}
            sorted_reverse_keys = sorted(reverse_map.keys(), key=len, reverse=True)
            reverse_pattern_str = "|".join(re.escape(k) for k in sorted_reverse_keys)
            self._reverse_words_pattern = re.compile(reverse_pattern_str)
            self._reverse_words_map = reverse_map
            # 流式滑动窗口：按首字分组的替换词字典，用于快速查找
            self._words_by_first_char = {}
            for key in sorted_keys:  # 使用已按长度降序排列的keys，确保长词优先匹配
                first_char = key[0] if key else ""
                if first_char not in self._words_by_first_char:
                    self._words_by_first_char[first_char] = []
                self._words_by_first_char[first_char].append(key)
        else:
            self._correct_words_pattern = None
            self._reverse_words_pattern = None
            self._reverse_words_map = None

        # 流式滑动窗口：待匹配的缓存文本
        self._pending_prefix = ""
        self.tts_text_buff = []
        self.punctuations = (
            "。",
            "？",
            "?",
            "！",
            "!",
            "；",
            ";",
            "：",
        )
        self.first_sentence_punctuations = (
            "，",
            "、",
            ",",
            "。",
            "？",
            "?",
            "！",
            "!",
            "；",
            ";",
            "：",
        )
        self.tts_stop_request = False
        self.processed_chars = 0
        self.is_first_sentence = True
        self._tts_thread_id = None
        self._tts_thread_loop = None

    def _run_sync(self, coro):
        """Reuse a persistent event loop inside tts_text_priority_thread; fall back cleanly elsewhere."""
        if threading.get_ident() != getattr(self, "_tts_thread_id", None):
            return asyncio.run(coro)
        loop = getattr(self, "_tts_thread_loop", None)
        if loop is None or loop.is_closed():
            loop = asyncio.new_event_loop()
            self._tts_thread_loop = loop
        try:
            return loop.run_until_complete(coro)
        except BaseException:
            if loop.is_closed():
                self._tts_thread_loop = None
            raise

    def _close_tts_thread_loop(self):
        loop = getattr(self, "_tts_thread_loop", None)
        self._tts_thread_loop = None
        if loop is None or loop.is_closed():
            return
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        try:
            loop.close()
        except Exception:
            pass

    def generate_filename(self, extension=".wav"):
        return os.path.join(
            self.output_file,
            f"tts-{datetime.now().date()}@{uuid.uuid4().hex}{extension}",
        )

    def handle_opus(self, opus_data: bytes):
        self.tts_audio_queue.put((SentenceType.MIDDLE, opus_data, None, getattr(self, 'current_sentence_id', None)))

    def handle_audio_file(self, file_audio: bytes, text):
        self.before_stop_play_files.append((file_audio, text))

    def _is_stopped(self, expected_sid=None) -> bool:
        conn = getattr(self, "conn", None)
        if conn is None:
            return False
        if getattr(conn, "client_abort", False):
            return True
        stop_ev = getattr(conn, "stop_event", None)
        if stop_ev is not None and stop_ev.is_set():
            return True
        if expected_sid is not None and getattr(conn, "sentence_id", None) != expected_sid:
            return True
        return False

    def _voice_lost(self, sid, slowly=False) -> bool:
        """这一轮前面已经有一句怎么都念不出来。slowly：而且那一句等了很久才失败，后面的就别再等了，直接出文字。"""
        if sid is None or getattr(self.conn, "voice_failed_sid", None) != sid:
            return False
        return bool(getattr(self.conn, "voice_failed_slowly", False)) if slowly else True

    def _show_text_only(self, text, sid, took=0.0) -> None:
        """[r141] 这一句怎么都念不出来（试了 took 秒）：文字照样送到屏幕。

        以前文字跟着这一句的第一包声音一起发，声音没有，回答也就没了。记下这一轮没念全，
        收尾时告诉屏幕（sendAudioHandle.send_tts_message），让它照实说、把字多留一会儿。"""
        if self.conn is None or self._is_stopped(sid):
            return
        self.conn.voice_failed_slowly = took >= 2.0 or self._voice_lost(sid, slowly=True)
        self.conn.voice_failed_sid = sid
        if text:
            self.tts_audio_queue.put((SentenceType.FIRST, [], text, sid))

    def _backup_pcm(self, text, sample_rate) -> Optional[bytes]:
        """备用声音（豆包，再是内置声音）念的这一句，换成 sample_rate；没有或都失败返回 None。"""
        from core.utils import mac_failover
        try:
            sr = int(sample_rate)
        except (TypeError, ValueError):
            sr = 24000
        pcm = mac_failover.backup_tts_pcm_sync(text, sr)
        if not pcm:
            return None
        src = mac_failover.tts_rate(sr)
        if src == sr:
            return pcm
        from core.utils.util import _resample_pcm16_mono
        return _resample_pcm16_mono(pcm, src, sr)

    def _pcm_or_backup(self, text, sample_rate, sid, shown) -> Optional[bytes]:
        """[r141] 一句话的 PCM：平时用的声音先念，念不出来换备用的。都不行（或者已经被打断）返回 None。"""
        from core.utils import mac_failover
        k = tts_phrase_cache.key(self, text, sample_rate)
        pcm = tts_phrase_cache.get(k)
        if pcm:
            return pcm
        mac_failover.primary_is_cloud("tts")
        backup_first = mac_failover.use_backup("tts")   # 刚出过错的一分钟里先用备用的，不再每句都等它
        if backup_first:
            pcm = self._backup_pcm(text, sample_rate)
            if pcm:
                return pcm
        tries = 1 if backup_first or self._voice_lost(sid) else self.SYNTH_TRIES
        give_up = time.monotonic() + self.SYNTH_BUDGET
        why = "没有返回音频"
        for n in range(1, tries + 1):
            if self._is_stopped(sid):
                return None
            try:
                pcm = self._synthesize_pcm(text, sample_rate)
                if pcm:
                    mac_failover.note_ok("tts")
                    if n > 1:
                        logger.bind(tag=TAG).info(f"语音生成成功: {shown}，重试{n - 1}次")
                    return pcm
            except Exception as e:
                why = type(e).__name__
                logger.bind(tag=TAG).warning(f"语音生成失败{n}次: {shown}，错误: {e}")
            if time.monotonic() >= give_up:
                break
            if n < tries:
                time.sleep(0.25)
        if self._is_stopped(sid):
            return None
        mac_failover.mark_failed("tts", why)
        return None if backup_first else self._backup_pcm(text, sample_rate)

    def to_tts_stream(self, text, opus_handler: Callable[[bytes], None] = None) -> None:
        # 保留原始文本用于显示/上报
        original_text = text
        text = MarkdownCleaner.clean_markdown(text)
        # 使用正则一次性替换，避免重复遍历和部分匹配问题
        if self._correct_words_pattern:
            text = self._correct_words_pattern.sub(lambda m: self.correct_words[m.group(0)], text)
        if not self._has_speakable_text(text):
            return None
        expected_sid = getattr(self, "current_sentence_id", None)
        max_repeat_time = 5
        if self.delete_audio_file and self.audio_file_type != "p3":
            # [xiaozhi-hub] 合成 → 进程内解码成 PCM（短句走缓存）→ 用本连接的编码器编成 Opus
            t0 = time.monotonic()
            pcm = None if self._is_stopped(expected_sid) or self._voice_lost(expected_sid, slowly=True) else self._pcm_or_backup(
                text, self.conn.sample_rate, expected_sid, original_text)
            if self._is_stopped(expected_sid):
                return None
            if not pcm:
                logger.bind(tag=TAG).error(
                    f"语音生成失败: {original_text}，请检查网络或服务是否正常"
                )
                self._show_text_only(original_text, expected_sid, time.monotonic() - t0)
                return None
            # 使用原始文本用于显示/上报
            self.tts_audio_queue.put((SentenceType.FIRST, None, original_text, expected_sid))
            packets = []
            is_opus = getattr(self.conn, "audio_format", "opus") != "pcm"
            try:
                pcm_to_data_stream(
                    pcm,
                    is_opus=is_opus,
                    callback=lambda p: (packets.append(1), opus_handler(p)),
                    sample_rate=self.conn.sample_rate,
                    opus_encoder=self.opus_encoder if is_opus else None,
                )
            except Exception as e:
                logger.bind(tag=TAG).error(f"这一句编码出错: {type(e).__name__} {e}")
                if not packets:
                    self._show_text_only("", expected_sid)
            logger.bind(tag=TAG).info(f"本段合成 {len(packets)} 包: {original_text[:20]}")
            return None
        elif self.delete_audio_file:
            # 需要删除文件的直接转为音频数据
            while max_repeat_time > 0:
                if self._is_stopped(expected_sid):
                    return None
                try:
                    audio_bytes = self._run_sync(self.text_to_speak(text, None))
                    if self._is_stopped(expected_sid):
                        return None
                    if audio_bytes:
                        # 使用原始文本用于显示/上报
                        self.tts_audio_queue.put((SentenceType.FIRST, None, original_text, expected_sid))
                        is_opus = getattr(self.conn, "audio_format", "opus") != "pcm"
                        audio_bytes_to_data_stream(
                            audio_bytes,
                            file_type=self.audio_file_type,
                            is_opus=is_opus,
                            callback=opus_handler,
                            sample_rate=self.conn.sample_rate,
                            opus_encoder=self.opus_encoder if is_opus else None,
                        )
                        break
                    else:
                        max_repeat_time -= 1
                except Exception as e:
                    logger.bind(tag=TAG).warning(
                        f"语音生成失败{5 - max_repeat_time + 1}次: {original_text}，错误: {e}"
                    )
                    max_repeat_time -= 1
            if max_repeat_time > 0:
                logger.bind(tag=TAG).info(
                    f"语音生成成功: {original_text}，重试{5 - max_repeat_time}次"
                )
            else:
                logger.bind(tag=TAG).error(
                    f"语音生成失败: {original_text}，请检查网络或服务是否正常"
                )
                self._show_text_only(original_text, expected_sid)
            return None
        else:
            tmp_file = self.generate_filename()
            try:
                while not os.path.exists(tmp_file) and max_repeat_time > 0:
                    if self._is_stopped(expected_sid):
                        return None
                    try:
                        self._run_sync(self.text_to_speak(text, tmp_file))
                    except Exception as e:
                        logger.bind(tag=TAG).warning(
                            f"语音生成失败{5 - max_repeat_time + 1}次: {original_text}，错误: {e}"
                        )
                        # 未执行成功，删除文件
                        if os.path.exists(tmp_file):
                            os.remove(tmp_file)
                        max_repeat_time -= 1

                if self._is_stopped(expected_sid):
                    return None
                if max_repeat_time > 0 and os.path.exists(tmp_file):
                    logger.bind(tag=TAG).info(
                        f"语音生成成功: {original_text}:{tmp_file}，重试{5 - max_repeat_time}次"
                    )
                else:
                    logger.bind(tag=TAG).error(
                        f"语音生成失败: {original_text}，请检查网络或服务是否正常"
                    )
                    self._show_text_only(original_text, expected_sid)
                    return None
                self.tts_audio_queue.put((SentenceType.FIRST, None, original_text, expected_sid))
                self._process_audio_file_stream(tmp_file, callback=opus_handler)
            except Exception as e:
                logger.bind(tag=TAG).error(f"Failed to generate TTS file: {e}")
                return None
    
    def _synthesize_pcm(self, text, sample_rate) -> Optional[bytes]:
        """[xiaozhi-hub] 合成一段（已清理、已替换词的文本）并解码成 16 位单声道 PCM；短句先查缓存。"""
        k = tts_phrase_cache.key(self, text, sample_rate)
        pcm = tts_phrase_cache.get(k)
        if pcm is None:
            audio_bytes = self._run_sync(self.text_to_speak(text, None))
            if not audio_bytes:
                return None
            pcm = decode_audio_bytes(audio_bytes, self.audio_file_type, sample_rate)
            pcm = pcm_gain.apply_gain(pcm, self.post_gain, sample_rate)
            tts_phrase_cache.put(k, pcm)
        return pcm

    def synthesize_pcm(self, text, sample_rate=16000) -> Optional[bytes]:
        """[xiaozhi-hub] 和 to_tts_stream 一样清理、替换词后合成（预先合成提示语用）。"""
        text = MarkdownCleaner.clean_markdown(text)
        if self._correct_words_pattern:
            text = self._correct_words_pattern.sub(lambda m: self.correct_words[m.group(0)], text)
        if not self._has_speakable_text(text):
            return None
        return self._synthesize_pcm(text, sample_rate)

    def to_tts(self, text):
        # 保留原始文本用于日志/显示
        original_text = text
        text = MarkdownCleaner.clean_markdown(text)
        if self._correct_words_pattern:
            text = self._correct_words_pattern.sub(lambda m: self.correct_words[m.group(0)], text)
        if not self._has_speakable_text(text):
            return []
        max_repeat_time = 5
        conn = getattr(self, "conn", None)
        sample_rate = getattr(conn, "sample_rate", 24000) if conn is not None else 24000

        def _conn_closed() -> bool:
            stop_ev = getattr(conn, "stop_event", None) if conn is not None else None
            return bool(stop_ev is not None and stop_ev.is_set())

        if self.delete_audio_file and self.audio_file_type != "p3":
            # [xiaozhi-hub] 和 to_tts_stream 一样走 PCM（缓存、进程内解码、增益），用临时编码器编成一组 Opus 包
            while max_repeat_time > 0:
                if _conn_closed():
                    return None
                try:
                    pcm = self._synthesize_pcm(text, sample_rate)
                    if pcm:
                        audio_datas = []
                        pcm_to_data_stream(pcm, True, audio_datas.append, sample_rate)
                        return audio_datas
                    max_repeat_time -= 1
                except Exception as e:
                    logger.bind(tag=TAG).warning(
                        f"语音生成失败{5 - max_repeat_time + 1}次: {original_text}，错误: {e}"
                    )
                    max_repeat_time -= 1
            logger.bind(tag=TAG).error(
                f"语音生成失败: {original_text}，请检查网络或服务是否正常"
            )
            return None
        elif self.delete_audio_file:
            # 需要删除文件的直接转为音频数据
            while max_repeat_time > 0:
                if _conn_closed():
                    return None
                try:
                    audio_bytes = self._run_sync(self.text_to_speak(text, None))
                    if audio_bytes:
                        audio_datas = []
                        audio_bytes_to_data_stream(
                            audio_bytes,
                            file_type=self.audio_file_type,
                            is_opus=True,
                            callback=lambda data: audio_datas.append(data),
                            sample_rate=sample_rate,
                        )
                        return audio_datas
                    else:
                        max_repeat_time -= 1
                except Exception as e:
                    logger.bind(tag=TAG).warning(
                        f"语音生成失败{5 - max_repeat_time + 1}次: {original_text}，错误: {e}"
                    )
                    max_repeat_time -= 1
            if max_repeat_time > 0:
                logger.bind(tag=TAG).info(
                    f"语音生成成功: {original_text}，重试{5 - max_repeat_time}次"
                )
            else:
                logger.bind(tag=TAG).error(
                    f"语音生成失败: {original_text}，请检查网络或服务是否正常"
                )
            return None
        else:
            tmp_file = self.generate_filename()
            try:
                while not os.path.exists(tmp_file) and max_repeat_time > 0:
                    if _conn_closed():
                        return None
                    try:
                        self._run_sync(self.text_to_speak(text, tmp_file))
                    except Exception as e:
                        logger.bind(tag=TAG).warning(
                            f"语音生成失败{5 - max_repeat_time + 1}次: {original_text}，错误: {e}"
                        )
                        # 未执行成功，删除文件
                        if os.path.exists(tmp_file):
                            os.remove(tmp_file)
                        max_repeat_time -= 1

                if max_repeat_time > 0 and os.path.exists(tmp_file):
                    logger.bind(tag=TAG).info(
                        f"语音生成成功: {original_text}:{tmp_file}，重试{5 - max_repeat_time}次"
                    )
                else:
                    logger.bind(tag=TAG).error(
                        f"语音生成失败: {original_text}，请检查网络或服务是否正常"
                    )
                    return None

                return tmp_file
            except Exception as e:
                logger.bind(tag=TAG).error(f"Failed to generate TTS file: {e}")
                return None

    @abstractmethod
    async def text_to_speak(self, text, output_file):
        pass

    def audio_to_pcm_data_stream(
        self, audio_file_path, callback: Callable[[Any], Any] = None
    ):
        """音频文件转换为PCM编码"""
        return audio_to_data_stream(audio_file_path, is_opus=False, callback=callback, sample_rate=self.conn.sample_rate, opus_encoder=None)

    def audio_to_opus_data_stream(
        self, audio_file_path, callback: Callable[[Any], Any] = None
    ):
        """音频文件转换为Opus编码"""
        return audio_to_data_stream(audio_file_path, is_opus=True, callback=callback, sample_rate=self.conn.sample_rate, opus_encoder=self.opus_encoder)

    def tts_one_sentence(
        self,
        conn,
        content_type,
        content_detail=None,
        content_file=None,
        sentence_id=None,
    ):
        """发送一句话"""
        if not sentence_id:
            if conn.sentence_id:
                sentence_id = conn.sentence_id
            else:
                sentence_id = str(uuid.uuid4().hex)
                conn.sentence_id = sentence_id
        if content_type == ContentType.FILE or not content_detail:
            self.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id=sentence_id,
                    sentence_type=SentenceType.MIDDLE,
                    content_type=content_type,
                    content_detail=content_detail or "",
                    content_file=content_file,
                )
            )
            return
        # 对于单句的文本，进行分段处理
        segments = self._SENTENCE_SPLIT_RE.split(content_detail)
        for seg in segments:
            self.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id=sentence_id,
                    sentence_type=SentenceType.MIDDLE,
                    content_type=content_type,
                    content_detail=seg,
                    content_file=content_file,
                )
            )

    async def open_audio_channels(self, conn):
        self.conn = conn

        # 根据conn的sample_rate创建编码器，如果子类已经创建则不覆盖（IndexTTS接口返回为24kHZ-待重采样处理）
        if not hasattr(self, 'opus_encoder') or self.opus_encoder is None:
            self.opus_encoder = opus_encoder_utils.OpusEncoderUtils(
                sample_rate=conn.sample_rate, channels=1, frame_size_ms=60
            )

        # tts 消化线程
        self.tts_priority_thread = threading.Thread(
            target=self.tts_text_priority_thread, daemon=True
        )
        self.tts_priority_thread.start()

        # 音频播放 消化线程
        self.audio_play_priority_thread = threading.Thread(
            target=self._audio_play_priority_thread, daemon=True
        )
        self.audio_play_priority_thread.start()

    def store_tts_text(self, sentence_id, text):
        """存储指定 sentence_id 对应的文本，用于流式TTS获取正确的字幕文本

        Args:
            sentence_id: 会话ID
            text: 要存储的文本
        """
        if sentence_id and text:
            self._sentence_text_map[sentence_id] = text
            # 只保留最近 5 个，防止内存泄漏
            if len(self._sentence_text_map) > 5:
                oldest = next(iter(self._sentence_text_map))
                del self._sentence_text_map[oldest]

    def get_tts_text(self, sentence_id):
        """获取指定 sentence_id 对应的文本

        Args:
            sentence_id: 会话ID

        Returns:
            str: 对应的文本，如果不存在返回 None
        """
        return self._sentence_text_map.get(sentence_id)

    def clear_tts_text(self, sentence_id):
        """清除指定 sentence_id 的文本

        Args:
            sentence_id: 会话ID
        """
        if sentence_id in self._sentence_text_map:
            del self._sentence_text_map[sentence_id]

    def _restore_original_text(self, text):
        if not self._reverse_words_pattern or not text:
            return text
        return self._reverse_words_pattern.sub(
            lambda m: self._reverse_words_map[m.group(0)], text
        )

    _BATCH_PUNCT_STOP = frozenset("，,、；;：:。！？!?. \n~～")

    # 这里默认是非流式的处理方式
    # 流式处理方式请在子类中重写
    def tts_text_priority_thread(self):
        deferred_msg = None
        self._tts_thread_id = threading.get_ident()
        try:
            while not self.conn.stop_event.is_set():
                try:
                    if deferred_msg is not None:
                        message, deferred_msg = deferred_msg, None
                    else:
                        message = self.tts_text_queue.get(timeout=1)
                    if self.conn.client_abort:
                        deferred_msg = None
                        logger.bind(tag=TAG).info("收到打断信息，终止TTS文本处理线程")
                        continue
                    # 过滤旧消息：检查sentence_id是否匹配
                    if message.sentence_id != self.conn.sentence_id:
                        continue
                    if message.sentence_type == SentenceType.FIRST or getattr(self, "current_sentence_id", None) != message.sentence_id:
                        self.current_sentence_id = message.sentence_id
                        self.tts_stop_request = False
                        self.processed_chars = 0
                        self.tts_text_buff = []
                        self.is_first_sentence = True
                        self.tts_audio_first_sentence = True
                    if message.sentence_type == SentenceType.FIRST:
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
                                    nxt.sentence_id == message.sentence_id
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
                            self.to_tts_stream(segment_text, opus_handler=self.handle_opus)
                    elif ContentType.FILE == message.content_type:
                        self._process_remaining_text_stream(opus_handler=self.handle_opus)
                        tts_file = message.content_file
                        if tts_file and os.path.exists(tts_file):
                            self._process_audio_file_stream(
                                tts_file, callback=self.handle_opus
                            )
                    if message.sentence_type == SentenceType.LAST:
                        self._process_remaining_text_stream(opus_handler=self.handle_opus)
                        self.tts_audio_queue.put(
                            (message.sentence_type, [], message.content_detail, message.sentence_id)
                        )

                except queue.Empty:
                    continue
                except Exception as e:
                    logger.bind(tag=TAG).error(
                        f"处理TTS文本失败: {str(e)}, 类型: {type(e).__name__}, 堆栈: {traceback.format_exc()}"
                    )
                    continue
        finally:
            self._tts_thread_id = None
            self._close_tts_thread_loop()

    def _audio_play_priority_thread(self):
        # 需要上报的文本和音频列表
        enqueue_text = None
        enqueue_audio = []
        pending_item = None
        while not self.conn.stop_event.is_set():
            text = None
            try:
                try:
                    if pending_item is not None:
                        item, pending_item = pending_item, None
                    else:
                        item = self.tts_audio_queue.get(timeout=0.1)
                    if len(item) == 4:
                        sentence_type, audio_datas, text, sentence_id = item
                    else:
                        sentence_type, audio_datas, text = item
                        sentence_id = None
                except queue.Empty:
                    if self.conn.stop_event.is_set():
                        break
                    continue

                if self.conn.client_abort:
                    logger.bind(tag=TAG).debug("收到打断信号，跳过当前音频数据")
                    enqueue_text, enqueue_audio = None, []
                    pending_item = None
                    continue

                if (
                    sentence_type == SentenceType.MIDDLE
                    and isinstance(audio_datas, bytes)
                    and text is None
                ):
                    batch = None
                    while True:
                        try:
                            nxt = self.tts_audio_queue.get_nowait()
                        except queue.Empty:
                            break
                        if len(nxt) == 4:
                            n_st, n_ad, n_tx, n_sid = nxt
                        else:
                            n_st, n_ad, n_tx = nxt
                            n_sid = None
                        if (
                            n_st == SentenceType.MIDDLE
                            and isinstance(n_ad, bytes)
                            and n_tx is None
                            and n_sid == sentence_id
                        ):
                            if batch is None:
                                batch = [audio_datas, n_ad]
                            else:
                                batch.append(n_ad)
                            if len(batch) >= 32:
                                break
                        else:
                            pending_item = nxt
                            break
                    if batch is not None:
                        audio_datas = batch

                # 收到下一个文本开始或会话结束时进行状态重置
                if sentence_type is not SentenceType.MIDDLE:
                    if self.report_on_last:
                        if text:
                            enqueue_text = text
                        if sentence_type == SentenceType.LAST:
                            enqueue_audio = []
                            enqueue_text = None
                    else:
                        enqueue_audio = []
                        enqueue_text = text

                # 发送音频
                future = asyncio.run_coroutine_threadsafe(
                    sendAudioMessage(self.conn, sentence_type, audio_datas, text, sentence_id),
                    self.conn.loop,
                )
                future.result()

            except Exception as e:
                logger.bind(tag=TAG).error(f"audio_play_priority_thread: {text} {e}")

    async def start_session(self, session_id):
        pass

    async def finish_session(self, session_id):
        pass

    async def close(self):
        """资源清理方法"""
        self._sentence_text_map.clear()
        if hasattr(self, "ws") and self.ws:
            await self.ws.close()
        enc = getattr(self, "opus_encoder", None)
        if enc is not None and callable(getattr(enc, "close", None)):
            try:
                enc.close()
            except Exception:
                pass

    # 右引号/右括号，以及它们对应的左侧符号
    _QUOTE_PAIRS = (
        ("「", "」"),
        ("『", "』"),
        ("“", "”"),
        ('"', '"'),
        ("（", "）"),
        ("《", "》"),
        ("«", "»"),
        ("„", "“"),
        ("【", "】"),
        ("〈", "〉"),
        ("［", "］"),
        ("[", "]"),
    )
    # 注意：“（U+201C）有双重语义：中文里是开引号（对应 ”），
    # 德语 „…“ 里是闭引号；二者冲突时计数法无法兼顾，
    # 德语句子的切分只能靠“不平衡就顺延”保守处理（最终由 flush 兜底）。
    _CLOSERS = '」』”》）"»“】〉］]'
    _QUOTE_CHARS = "".join(ch for pair in _QUOTE_PAIRS for ch in pair)
    _QUOTE_CHAR_SET = frozenset(_QUOTE_CHARS)

    @classmethod
    def _quote_safe_cut(cls, text: str, pos: int, punctuations) -> int:
        """避免在引号内切分（如 「わぁ！」って / “好！”他说）。

        候选位置之后紧跟的右引号和句末标点一并带走；若候选位于未闭合的引号内，
        或右引号后句子还在继续，则顺延到下一个标点；都不安全时返回 -1，等待更多文本。
        """
        qset = cls._QUOTE_CHAR_SET
        if not any(ch in qset for ch in text):
            # 全文不含引号/括号：不存在未闭合引号，右引号也无需携带，候选位置必然安全
            return pos
        has_german_open = "„" in text
        active_closers = cls._CLOSERS if has_german_open else cls._CLOSERS.replace("“", "")
        active_pairs = (
            cls._QUOTE_PAIRS
            if has_german_open
            else tuple(p for p in cls._QUOTE_PAIRS if p != ("„", "“"))
        )
        candidates = [pos] + [
            i for i, ch in enumerate(text) if i > pos and ch in punctuations
        ]
        for candidate in candidates:
            end = candidate + 1
            carried_closer = False
            while end < len(text) and (
                text[end] in active_closers or text[end] in punctuations
            ):
                if text[end] in active_closers:
                    carried_closer = True
                end += 1
            segment = text[:end]
            # 前后配对的引号（「」等）用计数差检测；前后同符的引号（"）用奇偶检测
            balanced = True
            for opener, closer in active_pairs:
                n_open = segment.count(opener)
                if opener == closer:
                    if n_open % 2:
                        balanced = False
                        break
                elif n_open > segment.count(closer):
                    balanced = False
                    break
            if not balanced:
                continue
            if carried_closer and (end == len(text) or not text[end].isspace()):
                # 右引号之后句子还在继续（「…」って、“…”他说），或暂时看不到后文
                continue
            return end - 1
        return -1

    # [xiaozhi-hub] 少于这么多个字（不算空格、标点、表情）的段并到下一段；首句略放宽至 4 字提速首音
    MIN_SEGMENT_CHARS = 6
    FIRST_MIN_SEGMENT_CHARS = 3

    @classmethod
    def _too_short(cls, segment_raw: str, min_chars: int = None) -> bool:
        text = textUtils.get_string_no_punctuation_or_emoji(segment_raw)
        lim = cls.MIN_SEGMENT_CHARS if min_chars is None else min_chars
        cnt = 0
        for ch in text:
            if not ch.isspace():
                cnt += 1
                if cnt >= lim:
                    return False
        return True

    def _get_segment_text(self) -> Optional[str]:
        # 合并当前全部文本并处理未分割部分（分段切出后自动压缩已消费前缀，避免流式长回复 O(N^2) 拼接）
        if len(self.tts_text_buff) == 1:
            full_text = self.tts_text_buff[0]
        else:
            full_text = "".join(self.tts_text_buff)
        if self.processed_chars > 0 and len(self.tts_text_buff) > 6:
            current_text = full_text[self.processed_chars :]
            self.tts_text_buff = [current_text] if current_text else []
            self.processed_chars = 0
            full_text = current_text
        else:
            if len(self.tts_text_buff) > 12:
                self.tts_text_buff = [full_text]
            current_text = full_text[self.processed_chars :]  # 从未处理的位置开始
        last_punct_pos = -1

        # 根据是否是第一句话选择不同的标点符号集合
        raw_puncts = (
            self.first_sentence_punctuations
            if self.is_first_sentence
            else self.punctuations
        )
        if raw_puncts == self._DEFAULT_FIRST_PUNCT_TUPLE:
            punctuations_to_use = self._DEFAULT_FIRST_PUNCT_SET
        elif raw_puncts == self._DEFAULT_PUNCT_TUPLE:
            punctuations_to_use = self._DEFAULT_PUNCT_SET
        else:
            punctuations_to_use = raw_puncts

        def _is_seg_punct(pos: int) -> bool:
            ch = current_text[pos]
            if ch not in punctuations_to_use:
                return False
            if ch in (",", ".") and 0 < pos < len(current_text) - 1 and current_text[pos - 1].isdigit() and current_text[pos + 1].isdigit():
                return False
            return True

        if self.is_first_sentence:
            # 首句取最早出现的标点尽快送出合成（若过短下方循环自动顺延至下一标点）
            for i in range(len(current_text)):
                if _is_seg_punct(i):
                    last_punct_pos = i
                    break
        else:
            # 非首句取每种标点最后出现位置的最早者作为切分点，减少碎句停顿
            last_seen = {}
            for i in range(len(current_text)):
                if _is_seg_punct(i):
                    last_seen[current_text[i]] = i
            last_punct_pos = min(last_seen.values(), default=-1)

        cut_pos = -1
        if last_punct_pos != -1:
            cut_pos = self._quote_safe_cut(
                current_text, last_punct_pos, punctuations_to_use
            )
        min_seg_c = self.FIRST_MIN_SEGMENT_CHARS if self.is_first_sentence else self.MIN_SEGMENT_CHARS
        # [xiaozhi-hub] 太短的段（"好，""嗯。"）不单独合成，并到后面一起：每段合成都有固定开销，
        # 段越碎句间停顿越多。顺延到下一个能切的标点，没有就等后面的文字（最后由 flush 兜底）
        while cut_pos != -1 and self._too_short(current_text[: cut_pos + 1], min_chars=min_seg_c):
            nxt = next(
                (i for i in range(cut_pos + 1, len(current_text)) if _is_seg_punct(i)),
                -1,
            )
            cut_pos = (
                self._quote_safe_cut(current_text, nxt, punctuations_to_use)
                if nxt != -1
                else -1
            )
        if cut_pos == -1 and self.is_first_sentence and len(current_text) >= 12:
            # 首句较长且暂无标点时，在自然助词/连词边界提前切出首段，缩短首帧语音等待
            for soft_tok in ("不过", "但是", "而且", "所以", "因为", "的话", "的时候", "的", "了"):
                idx_s = current_text.find(soft_tok, 6, 18)
                if idx_s != -1:
                    cand = idx_s + len(soft_tok) - 1
                    cand = self._quote_safe_cut(current_text, cand, punctuations_to_use)
                    if cand != -1 and not self._too_short(current_text[: cand + 1], min_chars=min_seg_c):
                        cut_pos = cand
                        break
        if cut_pos != -1:
            segment_text_raw = current_text[: cut_pos + 1]
            segment_text = textUtils.get_string_no_punctuation_or_emoji(
                segment_text_raw
            )
            if segment_text and ("~" in segment_text or "～" in segment_text):
                segment_text = re.sub(r"(\d)\s*[~～]\s*([+-]?\d)", r"\1至\2", segment_text)
            if segment_text and getattr(self, "preserve_end_punct", False):
                sr_strip = segment_text_raw.rstrip()
                if sr_strip and sr_strip[-1] in "！!？?，," and segment_text[-1] not in "！!？?，,。.;；":
                    segment_text = segment_text + sr_strip[-1]
            self.processed_chars += len(segment_text_raw)  # 更新已处理字符位置

            # 如果是第一句话，在找到第一个逗号后，将标志设置为False
            if self.is_first_sentence:
                self.is_first_sentence = False

            return segment_text
        elif self.tts_stop_request and current_text:
            segment_text = textUtils.get_string_no_punctuation_or_emoji(current_text) or current_text
            if "~" in segment_text or "～" in segment_text:
                segment_text = re.sub(r"(\d)\s*[~～]\s*([+-]?\d)", r"\1至\2", segment_text)
            self.processed_chars = len(full_text)
            self.is_first_sentence = True  # 重置标志
            return segment_text
        else:
            return None

    def _process_audio_file_stream(
        self, tts_file, callback: Callable[[Any], Any]
    ) -> None:
        """处理音频文件并转换为指定格式

        Args:
            tts_file: 音频文件路径
            callback: 文件处理函数
        """
        if tts_file.endswith(".p3"):
            p3.decode_opus_from_file_stream(tts_file, callback=callback)
        elif self.conn.audio_format == "pcm":
            self.audio_to_pcm_data_stream(tts_file, callback=callback)
        else:
            self.audio_to_opus_data_stream(tts_file, callback=callback)

        if (
            self.delete_audio_file
            and tts_file is not None
            and os.path.exists(tts_file)
            and tts_file.startswith(self.output_file)
        ):
            os.remove(tts_file)

    def _process_before_stop_play_files(self):
        for audio_datas, text in self.before_stop_play_files:
            self.tts_audio_queue.put((SentenceType.MIDDLE, audio_datas, text, getattr(self, 'current_sentence_id', None)))
        self.before_stop_play_files.clear()
        self.tts_audio_queue.put((SentenceType.LAST, [], None, getattr(self, 'current_sentence_id', None)))

    def _process_remaining_text_stream(
        self, opus_handler: Callable[[bytes], None] = None
    ):
        """处理剩余的文本并生成语音

        Returns:
            bool: 是否成功处理了文本
        """
        full_text = "".join(self.tts_text_buff)
        remaining_text = full_text[self.processed_chars :]
        if remaining_text:
            segment_text = textUtils.get_string_no_punctuation_or_emoji(remaining_text)
            if segment_text:
                self.to_tts_stream(segment_text, opus_handler=opus_handler)
                self.processed_chars = len(full_text)
                return True
        return False

    def _apply_percentage_params(self, config):
        """根据子类定义的 TTS_PARAM_CONFIG 批量应用百分比参数"""
        for config_key, attr_name, min_val, max_val, base_val, transform in self.TTS_PARAM_CONFIG:
            if config_key in config:
                val = convert_percentage_to_range(config[config_key], min_val, max_val, base_val)
                setattr(self, attr_name, transform(val) if transform else val)

    def _match_stream_text(self, text):
        """流式文本滑动窗口匹配，用于处理跨分片的替换词

        Args:
            text: 输入的文本片段

        Returns:
            tuple: (确定的文本列表, 剩余待匹配的前缀)
        """
        if not self.correct_words or not text:
            return [text] if text else [], ""

        result = []
        pending = self._pending_prefix
        i = 0

        while i < len(text):
            char = text[i]

            # 尝试：pending + 当前字符 是否能匹配替换词
            test_text = pending + char

            matched = False
            # 遍历可能匹配的替换词
            candidates = self._words_by_first_char.get(pending[0], []) if pending else self._words_by_first_char.get(char, [])
            for key in candidates:
                if test_text == key:
                    # 完整匹配，替换后发送
                    result.append(self.correct_words[key])
                    pending = ""
                    matched = True
                    break
                elif key.startswith(test_text):
                    # 是替换词的前缀，继续等待
                    pending = test_text
                    matched = True
                    break

            if matched:
                i += 1
                continue

            # 没有匹配到更长的词，pending 的内容确定可以发送
            if pending:
                result.append(pending)
                pending = ""

            # 检查当前字符是否是某个替换词的开头
            if char in self._words_by_first_char:
                pending = char
            else:
                result.append(char)

            i += 1

        return result, pending

    def reset_stream_state(self):
        """重置流式处理状态，用于会话开始时清理残留状态"""
        self._pending_prefix = ""
