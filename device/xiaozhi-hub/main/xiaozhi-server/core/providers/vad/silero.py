import time
import os
import numpy as np
import onnxruntime
from config.logger import setup_logging
from core.providers.vad.base import VADProviderBase

TAG = __name__
logger = setup_logging()
_HAS_REAL_NP = callable(getattr(np, "float32", None)) and callable(getattr(np, "multiply", None))
_VAD_INV_32768 = np.float32(1.0 / 32768.0) if _HAS_REAL_NP else (1.0 / 32768.0)
_DEFAULT_SR_TENSOR = np.array(16000, dtype=np.int64) if _HAS_REAL_NP else None


class VADProvider(VADProviderBase):
    def __init__(self, config):
        logger.bind(tag=TAG).info("SileroVAD", config)

        model_path = os.path.join(
            config["model_dir"], "src", "silero_vad", "data", "silero_vad.onnx"
        )
        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self.session = onnxruntime.InferenceSession(
            model_path, providers=["CPUExecutionProvider"], sess_options=opts
        )

        threshold = config.get("threshold", "0.5")
        threshold_low = config.get("threshold_low", "0.2")
        min_silence_duration_ms = config.get("min_silence_duration_ms", "1000")

        self.vad_threshold = float(threshold) if threshold else 0.5
        self.vad_threshold_low = float(threshold_low) if threshold_low else 0.2
        if self.vad_threshold_low >= self.vad_threshold:
            self.vad_threshold_low = max(0.02, round(self.vad_threshold - 0.15, 2))

        self.silence_threshold_ms = (
            int(min_silence_duration_ms) if min_silence_duration_ms else 650
        )

        self.frame_window_threshold = 3
        self._sr_tensor = np.array(16000, dtype=np.int64)
        try:
            self._output_names = [o.name for o in self.session.get_outputs()]
        except Exception:
            self._output_names = None

    def _init_connection_state(self, conn):
        """为连接初始化独立的 VAD 状态"""
        if (
            getattr(conn, "_vad_state", None) is not None
            and getattr(conn, "_vad_context", None) is not None
            and getattr(conn, "_vad_input", None) is not None
        ):
            return
        if getattr(conn, "_vad_state", None) is None:
            conn._vad_state = np.zeros((2, 1, 128), dtype=np.float32)
        if getattr(conn, "_vad_context", None) is None:
            conn._vad_context = np.zeros((1, 64), dtype=np.float32)
        if getattr(conn, "_vad_input", None) is None:
            conn._vad_input = np.zeros((1, 576), dtype=np.float32)

    def release_conn_resources(self, conn):
        """释放连接的 VAD 资源（连接关闭时调用）"""
        for attr in ("_vad_state", "_vad_context", "_vad_input"):
            if hasattr(conn, attr):
                try:
                    delattr(conn, attr)
                except Exception:
                    pass

    def is_vad(self, conn, pcm_frame):
        # 手动模式：直接返回True，不进行实时VAD检测，所有音频都缓存
        if conn.client_listen_mode == "manual":
            return True

        try:
            self._init_connection_state(conn)

            # pcm_frame已经是处理后的PCM数据（截断奇数残余字节，避免永久错位 int16 采样边界）
            even_len = len(pcm_frame) & ~1
            if even_len:
                conn.client_audio_buffer.extend(pcm_frame[:even_len])

            client_have_voice = (
                conn.client_voice_window.count(True) >= self.frame_window_threshold
            )
            while len(conn.client_audio_buffer) >= 512 * 2:
                chunk = conn.client_audio_buffer[: 512 * 2]
                del conn.client_audio_buffer[: 512 * 2]

                if _HAS_REAL_NP:
                    vad_in = conn._vad_input
                    vad_in[0, :64] = conn._vad_context[0]
                    np.multiply(
                        np.frombuffer(chunk, dtype=np.int16),
                        _VAD_INV_32768,
                        out=vad_in[0, 64:],
                        casting="unsafe",
                    )
                    ort_inputs = {
                        "input": vad_in,
                        "state": conn._vad_state,
                        "sr": getattr(self, "_sr_tensor", _DEFAULT_SR_TENSOR) if _DEFAULT_SR_TENSOR is not None else np.array(16000, dtype=np.int64),
                    }
                    out, state = self.session.run(getattr(self, "_output_names", None), ort_inputs)
                    conn._vad_state = state
                    conn._vad_context[0] = vad_in[0, -64:]
                else:
                    audio_int16 = np.frombuffer(chunk, dtype=np.int16)
                    audio_float32 = audio_int16.astype(np.float32) / 32768.0
                    audio_input = np.concatenate(
                        [conn._vad_context, audio_float32.reshape(1, -1)], axis=1
                    ).astype(np.float32)
                    ort_inputs = {
                        "input": audio_input,
                        "state": conn._vad_state,
                        "sr": getattr(self, "_sr_tensor", _DEFAULT_SR_TENSOR) if _DEFAULT_SR_TENSOR is not None else np.array(16000, dtype=np.int64),
                    }
                    out, state = self.session.run(getattr(self, "_output_names", None), ort_inputs)
                    conn._vad_state = state
                    conn._vad_context = audio_input[:, -64:]
                speech_prob = out.item()

                # 双阈值判断
                if speech_prob >= self.vad_threshold:
                    is_voice = True
                elif speech_prob <= self.vad_threshold_low:
                    is_voice = False
                else:
                    is_voice = conn.last_is_voice

                # 声音没低于最低值则延续前一个状态，判断为有声音
                conn.last_is_voice = is_voice

                # 更新滑动窗口
                conn.client_voice_window.append(is_voice)
                client_have_voice = (
                    conn.client_voice_window.count(True) >= self.frame_window_threshold
                )

                # 每次只累计 Silero 已处理的 512 个采样点。预卷突发、网络抖动和
                # 推理卡顿都不算静音；保留墙钟时间供回复回声判断使用。
                if is_voice:
                    conn.vad_silent_samples = 0
                elif conn.client_have_voice:
                    conn.vad_silent_samples = getattr(conn, "vad_silent_samples", 0) + 512
                    if not client_have_voice and conn.vad_silent_samples >= self.silence_threshold_ms * 16:
                        conn.client_voice_stop = True
                if client_have_voice:
                    if is_voice or not conn.client_have_voice:
                        conn.vad_last_voice_time = time.time() * 1000
                    conn.client_have_voice = True

            return client_have_voice
        except Exception as e:
            logger.bind(tag=TAG).error(f"Error processing audio packet: {e}")
            return False
