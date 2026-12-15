import os
import io
import wave
import uuid
import json
import time
import queue
import shutil
import asyncio
import tempfile
import threading

from abc import ABC, abstractmethod
from config.logger import setup_logging
from core.providers.asr.dto.dto import InterfaceType
from core.handle.receiveAudioHandle import startToChat
from core.utils.util import remove_punctuation_and_length
from core.handle.receiveAudioHandle import handleAudioMessage
from core.agent.asr_text import correct_and_record  # [xiaozhi-hub]
from core.utils import reply_echo, turn_gen, speaker_profile  # [xiaozhi-hub]
from typing import Optional, Tuple, List, NamedTuple, TYPE_CHECKING


if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

ASR_TAIL_BYTES = 16000 * 2 * 3 // 10  # [xiaozhi-hub] 送去识别的尾部静音：0.3 秒 16kHz 16 位
# [xiaozhi-hub] 开始说话前保留的音频：0.6 秒。原来固定留 10 帧，按上游 60 ms 一帧是 0.6 秒，
# 我们的客户端一帧 20 ms 只剩 0.2 秒，快说的"你好"（有声约 0.3 秒）凑不满下面 0.9 秒的"太短不识别"门槛
ASR_PREROLL_BYTES = 16000 * 2 * 6 // 10
SEGMENT_MIN_BYTES = 16000 * 2  # [xiaozhi-hub] 边说边识别：不到 1 秒的段不单独识别（太短没有上下文）
# [xiaozhi-hub] 切在最后有声音之后 0.15 秒：停顿确认时（静音满 segment_pause_ms）下一个字可能已经开头了，
# VAD 判定有声音要滞后约 0.1 秒，切在当下会把它的开头切进上一段（"我， 我要"）
SEGMENT_CUT_BYTES = 16000 * 2 * 15 // 100


async def send_vad_event(conn: "ConnectionHandler", state: str, *, reason=None):
    """[xiaozhi-hub] 给 hello 里声明了 features.vad_end 的客户端发 {"type": "vad", "state": ...}：
    end = 判定说完、开始识别（界面显示"正在识别"）；empty = 这句什么也没识别出来（咳嗽、太短、只有回声、
    识别出错），客户端不用再等文字，马上提示"没听清"。"""
    if not (conn.features or {}).get("vad_end"):
        return
    try:
        event = {"type": "vad", "state": state, "session_id": conn.session_id}
        if reason:
            event["reason"] = reason
            listen_id = getattr(getattr(conn, "audio_inbox", None), "listen_id", None)
            if listen_id is not None:
                event["listen_id"] = listen_id
        await conn.websocket.send(json.dumps(event))
    except Exception:
        pass


def keep_last_bytes(frames, size):
    """[xiaozhi-hub] 最后几帧，凑够 size 字节为止（帧长随客户端而定）。"""
    total = 0
    for i in range(len(frames) - 1, -1, -1):
        total += len(frames[i])
        if total >= size:
            return frames[i:]
    return frames


def join_segments(texts: List[str]) -> str:
    """[xiaozhi-hub] 拼接分段识别的文字：前一段末尾的句号换成逗号（停顿处多半是一句话中间）。"""
    out = ""
    for t in texts:
        t = (t or "").strip()
        if not t:
            continue
        if out:
            out = out.rstrip("。.")
            if out and out[-1] not in "，,？?！!；;、":
                out += "，"
            out += " "
        out += t
    return out


async def finish_listen(conn):
    """和 PCM 在同一个消费者里处理 stop，确保前一个批次的尾帧也已到齐。"""
    conn.client_voice_stop = True
    if conn.asr.interface_type == InterfaceType.STREAM:
        if not getattr(conn.asr, "_is_stopping", False):
            await conn.asr._send_stop_request(conn)
        return

    had_voice = bool(getattr(conn, "client_have_voice", False))
    last_voice_ms = getattr(conn, "vad_last_voice_time", 0)
    segments = list(getattr(conn, "asr_segments", None) or [])
    seg_start = int(getattr(conn, "asr_segment_start", 0) or 0)
    voice_end = int(getattr(conn, "asr_voice_end", 0) or 0)
    asr_audio_task = conn.asr_audio.copy()
    conn._last_utterance_voice_ms = last_voice_ms
    speaker_pcm = speaker_profile.take(conn)
    conn.reset_audio_states()

    if len(asr_audio_task) > 0 and (conn.client_listen_mode == "manual" or had_voice):
        if segments:
            total_bytes = sum(len(f) for f in asr_audio_task)
            done_bytes = (
                total_bytes
                if (voice_end and voice_end <= seg_start)
                else sum(len(f) for f in asr_audio_task[:seg_start])
            )
            await conn.asr.handle_voice_stop(
                conn, asr_audio_task, segments=segments, segmented_bytes=done_bytes,
                **({"speaker_pcm": speaker_pcm} if speaker_pcm else {})
            )
        else:
            await conn.asr.handle_voice_stop(conn, asr_audio_task, **({"speaker_pcm": speaker_pcm} if speaker_pcm else {}))
    else:
        await send_vad_event(conn, "empty")


class ASRProviderBase(ABC):
    def __init__(self):
        pass

    # 打开音频通道
    async def open_audio_channels(self, conn: "ConnectionHandler"):
        if conn.vad is None or getattr(conn, "_closed", False):
            return
        conn.asr_priority_thread = threading.Thread(
            target=self.asr_text_priority_thread, args=(conn,), daemon=True
        )
        conn.asr_priority_thread.start()
        conn.audio_inbox.opened(conn)

    async def _handle_batch(self, conn, batch):
        inbox = conn.audio_inbox
        for epoch, pcm in batch:
            if epoch != inbox.epoch or getattr(conn, "_closed", False):
                continue
            try:
                if pcm is None:
                    await finish_listen(conn)
                else:
                    inbox.pending_bytes -= len(pcm)
                    await handleAudioMessage(conn, pcm)
            except Exception as exc:
                logger.bind(tag=TAG).error(f"处理音频帧失败: {type(exc).__name__}")
                if inbox.epoch == epoch:
                    inbox.fail(conn, "audio_processing")

    def asr_text_priority_thread(self, conn: "ConnectionHandler"):
        while not conn.stop_event.is_set():
            try:
                batch = [conn.asr_audio_queue.get(timeout=1)]
                while len(batch) < 8:
                    try:
                        batch.append(conn.asr_audio_queue.get_nowait())
                    except queue.Empty:
                        break
                future = asyncio.run_coroutine_threadsafe(self._handle_batch(conn, batch), conn.loop)
                future.result()
            except queue.Empty:
                continue
            except Exception as e:
                logger.bind(tag=TAG).error(f"处理ASR文本失败: {type(e).__name__}")

    @staticmethod
    def _trim_audio_inplace(conn: "ConnectionHandler", frames: list, total_bytes: int, limit_bytes: int) -> int:
        drop = 0
        limit_idx = len(frames) - 1
        while drop < limit_idx and total_bytes - len(frames[drop]) >= limit_bytes:
            total_bytes -= len(frames[drop])
            drop += 1
        if drop:
            del frames[:drop]
        conn._asr_audio_bytes = total_bytes
        conn._asr_audio_len = len(frames)
        return total_bytes

    # 接收音频
    async def receive_audio(self, conn: "ConnectionHandler", pcm_frame, audio_have_voice):
        max_utterance_bytes = 16000 * 2 * 60
        frames = conn.asr_audio
        if getattr(conn, "_asr_audio_len", -1) != len(frames):
            total_bytes = sum(len(f) for f in frames)
            ve0 = getattr(conn, "asr_voice_end", 0)
            conn._asr_voiced_bytes = sum(len(f) for f in frames[:ve0]) if ve0 else 0
        else:
            total_bytes = getattr(conn, "_asr_audio_bytes", 0)
        if conn.client_listen_mode == "manual":
            # 手动模式：缓存音频用于ASR识别（设60s上限防止漏发stop导致OOM）
            frames.append(pcm_frame)
            total_bytes += len(pcm_frame)
            conn._asr_audio_bytes = total_bytes
            conn._asr_audio_len = len(frames)
            if len(frames) > 3000 or total_bytes > max_utterance_bytes:
                conn.asr_audio = keep_last_bytes(frames, max_utterance_bytes)
                conn._asr_audio_bytes = sum(len(f) for f in conn.asr_audio)
                conn._asr_audio_len = len(conn.asr_audio)
        else:
            # 自动/实时模式：使用VAD检测
            frames.append(pcm_frame)
            total_bytes += len(pcm_frame)
            conn._asr_audio_bytes = total_bytes
            conn._asr_audio_len = len(frames)
            if audio_have_voice:
                conn.asr_voice_end = len(frames)  # [xiaozhi-hub] 最后一帧有声音的位置
                conn._asr_voiced_bytes = total_bytes

            # 如果没有语音，且之前也没有声音，缓存部分音频
            if not audio_have_voice and not conn.client_have_voice:
                self._trim_audio_inplace(conn, frames, total_bytes, ASR_PREROLL_BYTES)
                return

            if conn.asr.interface_type == InterfaceType.STREAM:
                if getattr(self, "asr_ws", None) is not None and len(frames) > 30:
                    conn.asr_audio = frames[-30:]
                    conn._asr_audio_bytes = sum(len(f) for f in conn.asr_audio)
                    conn._asr_audio_len = len(conn.asr_audio)
                elif total_bytes > max_utterance_bytes:
                    self._trim_audio_inplace(conn, frames, total_bytes, max_utterance_bytes)
                return

            if conn.client_have_voice and not conn.client_voice_stop:
                if total_bytes >= max_utterance_bytes:
                    conn.client_voice_stop = True

            if not conn.client_voice_stop:
                self._maybe_decode_segment(conn)

            # 自动模式下通过VAD检测到语音停止时触发识别
            if conn.asr.interface_type != InterfaceType.STREAM and conn.client_voice_stop:
                last_voice_ms = getattr(conn, "vad_last_voice_time", 0)
                voice_end = getattr(conn, "asr_voice_end", 0) or len(conn.asr_audio)
                voiced_bytes = sum(len(f) for f in conn.asr_audio[:voice_end])
                pcm_bytes = b"".join(conn.asr_audio[:voice_end]) + b"".join(conn.asr_audio[voice_end:])[:ASR_TAIL_BYTES]
                has_enough = len(pcm_bytes) > 1920 * 15 or voiced_bytes >= 16000 * 2 * 25 // 100
                segments = list(getattr(conn, "asr_segments", None) or [])
                start = getattr(conn, "asr_segment_start", 0)
                done = len(pcm_bytes) if segments and voice_end <= start else sum(len(f) for f in conn.asr_audio[:start])
                conn._last_utterance_voice_ms = last_voice_ms
                logger.bind(tag=TAG).debug(
                    f"VAD 断句: 尾静音 {getattr(conn, 'vad_silent_samples', 0) // 16} ms"
                )
                speaker_pcm = speaker_profile.take(conn)
                conn.reset_audio_states()
                inbox = getattr(conn, "audio_inbox", None)
                epoch = getattr(inbox, "epoch", None)
                await send_vad_event(conn, "end")  # [xiaozhi-hub]
                if inbox is not None and epoch != inbox.epoch:
                    return
                if has_enough:
                    await self.handle_voice_stop(
                        conn, [pcm_bytes], segments=segments, segmented_bytes=done,
                        **({"speaker_pcm": speaker_pcm} if speaker_pcm else {})
                    )
                else:
                    await send_vad_event(conn, "empty")  # [xiaozhi-hub] 太短（咳一声）：不识别

    def _maybe_decode_segment(self, conn: "ConnectionHandler"):
        """[xiaozhi-hub] 边说边识别：句中停顿够长（segment_pause_ms）就把这一段先送去识别，
        说完时只剩最后一段要识别。识别耗时和音频长短成正比，长句说完后快 1.5～3 秒；
        代价是跨段没有上下文，偶尔认错同音字（如"她"认成"他"）。只用于能直接识别 PCM 的本地模型。"""
        pause_ms = getattr(self, "segment_pause_ms", 0)
        if not pause_ms or not hasattr(self, "recognize_pcm") or not conn.client_have_voice:
            return
        start = getattr(conn, "asr_segment_start", 0)
        voice_end = getattr(conn, "asr_voice_end", 0)
        if voice_end <= start:
            return  # 这次停顿已经切过了，或者上次切完还没再说话
        if getattr(conn, "_asr_audio_len", -1) == len(conn.asr_audio):
            silent = getattr(conn, "_asr_audio_bytes", 0) - getattr(conn, "_asr_voiced_bytes", 0)
        else:
            silent = sum(len(f) for f in conn.asr_audio[voice_end:])
        if silent < pause_ms * 32:
            return
        end, kept = voice_end, 0
        while end < len(conn.asr_audio) and kept < SEGMENT_CUT_BYTES:
            kept += len(conn.asr_audio[end])
            end += 1
        pcm = b"".join(conn.asr_audio[start:end])
        if len(pcm) < SEGMENT_MIN_BYTES:
            return
        future = asyncio.get_running_loop().run_in_executor(None, self.recognize_pcm, pcm)
        conn.asr_segments = (getattr(conn, "asr_segments", None) or []) + [future]
        conn.asr_segment_start = end
        logger.bind(tag=TAG).debug(f"边说边识别：第 {len(conn.asr_segments)} 段 {len(pcm) / 32000:.1f} 秒")

    # 处理语音停止
    async def handle_voice_stop(self, conn: "ConnectionHandler", asr_audio_task: List[bytes],
                                segments=None, segmented_bytes: int = 0, *, last_voice_ms=None, speaker_pcm=None):
        """并行处理ASR和声纹识别

        [xiaozhi-hub] segments：说话期间已经送去识别的前几段（future），asr_audio_task 的前 segmented_bytes
        字节就是它们；这里只识别剩下的部分，再按顺序拼起来。"""
        conn._client_listening = False
        conn._turn_processing = True
        speaker_task = None
        inbox = getattr(conn, "audio_inbox", None)
        epoch = getattr(inbox, "epoch", None)
        try:
            total_start_time = time.monotonic()
            # [xiaozhi-hub] 识别要 1～2 秒，期间设备可能打断了这一句（唤醒词、按钮）：识别完代次变了就丢掉
            gen = turn_gen.current(conn)
            if last_voice_ms is None:
                last_voice_ms = getattr(conn, "_last_utterance_voice_ms", 0) or getattr(conn, "vad_last_voice_time", 0)

            # 数据已经是PCM直接使用
            combined_pcm_data = asr_audio_task[0] if len(asr_audio_task) == 1 else b"".join(asr_audio_task)
            pcm_data = [combined_pcm_data]
            if segments:
                asr_audio_task = [combined_pcm_data[segmented_bytes:]]
            else:
                asr_audio_task = pcm_data

            # 定义ASR任务
            if segments and len(asr_audio_task[0]) < 3200:
                # [xiaozhi-hub] 最后的停顿处已经切过段：全都识别过了
                async def nothing():
                    return "", None
                asr_task = nothing()
            else:
                asr_task = self.speech_to_text_wrapper(
                    asr_audio_task, conn.session_id
                )

            if speaker_pcm is None:
                speaker_pcm = speaker_profile.take(conn)
            if speaker_pcm:
                speaker_task = asyncio.create_task(speaker_profile.style_for(speaker_pcm))
            asr_result = await asr_task

            # 记录识别结果 - 检查是否为异常
            if isinstance(asr_result, Exception):
                logger.bind(tag=TAG).error(f"ASR识别失败: {type(asr_result).__name__}")
                raw_text = ""
            else:
                raw_text, _ = asr_result
            if segments:
                earlier = await asyncio.gather(*segments, return_exceptions=True)
                texts = ["" if isinstance(t, Exception) else t for t in earlier]
                raw_text = join_segments(texts + [raw_text or ""])
                logger.bind(tag=TAG).info(
                    f"边说边识别：{len(segments)} 段说话时已识别，说完只识别最后 "
                    f"{len(asr_audio_task[0]) / 32000:.1f} 秒，用时 {time.monotonic() - total_start_time:.2f} 秒")
            # [xiaozhi-hub] 识别后纠错替换（如 cloud code → Claude Code），并记一条最近识别记录供管理后台查看
            if inbox is not None and epoch != inbox.epoch:
                return
            raw_text = correct_and_record(conn, raw_text)

            speaker_name = ""

            # 判断 ASR 结果类型
            if isinstance(raw_text, dict):
                # FunASR 返回的 dict 格式
                if speaker_name:
                    raw_text["speaker"] = speaker_name

                # 转换为 JSON 字符串用于下游
                enhanced_text = json.dumps(raw_text, ensure_ascii=False)
                content_for_length_check = str(raw_text.get("content") or "")
            else:
                # 其他 ASR 返回的纯文本
                # 构建包含说话人信息的JSON字符串
                enhanced_text = self._build_enhanced_text(raw_text, speaker_name)
                content_for_length_check = raw_text or ""

            # 性能监控
            total_time = time.monotonic() - total_start_time
            if content_for_length_check:
                logger.bind(tag=TAG).info(f"识别文本: {len(content_for_length_check)} 字，用时 {total_time:.3f}s")
            logger.bind(tag=TAG).debug(f"总处理耗时: {total_time:.3f}s")

            # 检查文本长度
            text_len, _ = remove_punctuation_and_length(content_for_length_check)
            self.stop_ws_connection()

            # [xiaozhi-hub] 回复期间识别出的是回复自己的回声（开着回声消除时麦克风不关）就丢掉
            if text_len > 0 and reply_echo.during_reply(conn):
                logger.bind(tag=TAG).info(
                    f"回复期间识别: {len(content_for_length_check)} 字 | 峰值 {reply_echo.level_db(pcm_data):.1f} dBFS")
                if reply_echo.is_echo(conn, content_for_length_check, last_voice_ms=last_voice_ms):
                    logger.bind(tag=TAG).info(f"忽略回声识别: {len(content_for_length_check)} 字")
                    text_len = 0

            if text_len > 0 and turn_gen.stale(conn, gen):
                logger.bind(tag=TAG).info(f"识别中被打断，丢掉这句: {len(content_for_length_check)} 字")
                text_len = 0

            if text_len > 0:
                # 仅接受有效识别后才封住同轮在途帧。滤掉回声时客户端还要继续听。
                if (inbox is not None and getattr(inbox, "listen_id", None) is not None
                        and self.interface_type == InterfaceType.STREAM):
                    inbox.stopped = True
                style = None
                if speaker_task is not None:
                    try:
                        style = await speaker_task
                    except Exception as exc:
                        # 风格只是可选提示。服务异常时保留普通识别，取消仍向上传播。
                        logger.bind(tag=TAG).warning(f"跳过说话风格: {type(exc).__name__}")
                if (inbox is None or epoch == inbox.epoch) and not turn_gen.stale(conn, gen):
                    await startToChat(conn, enhanced_text, gen=gen, **({"speaker_style": style} if style else {}))
            elif not turn_gen.stale(conn, gen):
                # 被打断丢掉的不用说：设备已经在听下一句了
                await send_vad_event(conn, "empty")  # [xiaozhi-hub] 没识别出字，或只是回复的回声
        except Exception as e:
            logger.bind(tag=TAG).error(f"处理语音停止失败: {type(e).__name__}")
            if inbox is None or epoch == inbox.epoch:
                await send_vad_event(conn, "empty")  # [xiaozhi-hub]
        finally:
            if speaker_task is not None and not speaker_task.done():
                speaker_task.cancel()
            conn._turn_processing = False

    def _build_enhanced_text(self, text: str, speaker_name: Optional[str]) -> str:
        """构建包含说话人信息的文本（仅用于纯文本ASR）"""
        if speaker_name and speaker_name.strip():
            return json.dumps(
                {"speaker": speaker_name, "content": text}, ensure_ascii=False
            )
        else:
            return text

    def _pcm_to_wav(self, pcm_data: bytes) -> bytes:
        """将PCM数据转换为WAV格式"""
        if len(pcm_data) == 0:
            logger.bind(tag=TAG).warning("PCM数据为空，无法转换WAV")
            return b""

        # 确保数据长度是偶数（16位音频）
        if len(pcm_data) % 2 != 0:
            pcm_data = pcm_data[:-1]

        # 创建WAV文件头
        wav_buffer = io.BytesIO()
        try:
            with wave.open(wav_buffer, "wb") as wav_file:
                wav_file.setnchannels(1)  # 单声道
                wav_file.setsampwidth(2)  # 16位
                wav_file.setframerate(16000)  # 16kHz采样率
                wav_file.writeframes(pcm_data)

            wav_buffer.seek(0)
            wav_data = wav_buffer.read()

            return wav_data
        except Exception as e:
            logger.bind(tag=TAG).error(f"WAV转换失败: {e}")
            return b""

    def stop_ws_connection(self):
        pass

    async def close(self):
        pass

    class AudioArtifacts(NamedTuple):
        pcm_frames: List[bytes]
        """PCM音频帧列表"""
        pcm_bytes: bytes
        """合并后的PCM音频字节数据"""
        file_path: Optional[str]
        """WAV文件路径"""
        temp_path: Optional[str]
        """临时WAV文件路径"""

    def get_current_artifacts(self) -> Optional["ASRProviderBase.AudioArtifacts"]:
        return self._current_artifacts

    def requires_file(self) -> bool:
        """是否需要文件输入"""
        return False

    def prefers_temp_file(self) -> bool:
        """是否优先使用临时文件"""
        return False

    def build_temp_file(self, pcm_bytes: bytes) -> Optional[str]:
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp_file:
                temp_path = temp_file.name
            with wave.open(temp_path, "wb") as wav_file:
                wav_file.setnchannels(1)
                wav_file.setsampwidth(2)
                wav_file.setframerate(16000)
                wav_file.writeframes(pcm_bytes)
            return temp_path
        except Exception as e:
            logger.bind(tag=TAG).error(f"临时音频文件生成失败: {e}")
            return None

    def save_audio_to_file(self, pcm_data: List[bytes], session_id: str) -> str:
        """PCM数据保存为WAV文件"""
        module_name = __name__.split(".")[-1]
        file_name = f"asr_{module_name}_{session_id}_{uuid.uuid4()}.wav"
        file_path = os.path.join(self.output_dir, file_name)

        with wave.open(file_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)  # 2 bytes = 16-bit
            wf.setframerate(16000)
            raw_pcm = b"".join(pcm_data)
            wf.writeframes(raw_pcm[:len(raw_pcm) & ~1])

        return file_path

    async def speech_to_text_wrapper(
        self, pcm_data: List[bytes], session_id: str
    ) -> Tuple[Optional[str], Optional[str]]:
        file_path = None
        temp_path = None
        try:
            combined_pcm_data = b"".join(pcm_data)
            need_temp = self.requires_file() and self.prefers_temp_file()
            need_save = (hasattr(self, "delete_audio_file") and not self.delete_audio_file) or (
                self.requires_file() and not self.prefers_temp_file()
            )
            if need_temp or need_save:
                os.makedirs(self.output_dir, exist_ok=True)
                free_space = shutil.disk_usage(self.output_dir).free
                if free_space < len(combined_pcm_data) * 2:
                    raise OSError("磁盘空间不足")

            if need_temp:
                temp_path = self.build_temp_file(combined_pcm_data)

            if need_save:
                file_path = self.save_audio_to_file(pcm_data, session_id)

            if len(combined_pcm_data) == 0:
                artifacts = None
            else:
                artifacts = ASRProviderBase.AudioArtifacts(
                    pcm_frames=pcm_data,
                    pcm_bytes=combined_pcm_data,
                    file_path=file_path,
                    temp_path=temp_path,
                )

            text, _ = await self.speech_to_text(
                pcm_data, session_id, artifacts
            )
            return text, file_path
        except OSError as e:
            logger.bind(tag=TAG).error(f"文件操作错误: {e}")
            return None, None
        except Exception as e:
            logger.bind(tag=TAG).error(f"语音识别失败: {type(e).__name__}")
            return None, None
        finally:
            try:
                if temp_path and os.path.exists(temp_path):
                    os.unlink(temp_path)
                if (
                    hasattr(self, "delete_audio_file")
                    and self.delete_audio_file
                    and file_path
                    and os.path.exists(file_path)
                ):
                    os.remove(file_path)
            except Exception as e:
                logger.bind(tag=TAG).error(f"文件清理失败: {e}")

    @abstractmethod
    async def speech_to_text(
        self,
        opus_data: List[bytes],
        session_id: str,
        artifacts: Optional[AudioArtifacts] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """将语音数据转换为文本

        :param opus_data: 输入的Opus音频数据
        :param session_id: 会话ID
        :param artifacts: 音频工件，包含PCM数据、文件路径等
        :return: 识别结果文本和文件路径（如果有）
        """
        pass
