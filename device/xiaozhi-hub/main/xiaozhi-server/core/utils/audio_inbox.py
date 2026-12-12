"""Bounded PCM ingress. All state except Queue.get() belongs to the WebSocket loop."""

import asyncio
import queue


class AudioInbox:
    # 16 kHz mono s16. Allow one full 200-frame wake backlog, even in a burst.
    COLD_SECONDS = 3
    COLD_BYTES = 4 * 32000
    COLD_FRAMES = 200
    LIVE_BYTES = 12 * 32000
    LIVE_FRAMES = 600
    GAP_SECONDS = 5

    def __init__(self, notify):
        self.notify = notify
        self.epoch = 0
        self.listen_id = None
        self.ready = False
        self.stopped = False
        self.pending_bytes = 0
        self.timer = None
        self.last_packet = 0.0

    def reset(self, conn):
        # Also invalidates packets already dequeued by the worker, including stop.
        self.epoch += 1
        self.pending_bytes = 0
        self.last_packet = 0.0
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        while True:
            try:
                conn.asr_audio_queue.get_nowait()
            except queue.Empty:
                return

    def opened(self, conn):
        self.ready = True
        if self.timer is not None:
            expired = self.timer.when() <= asyncio.get_running_loop().time()
            self.timer.cancel()
            self.timer = None
            if expired:
                self.fail(conn, "voice_not_ready")
            elif not self.stopped:
                self._watch_gap(conn)

    def put(self, conn, pcm):
        """None is an ordered listen.stop, not a packet of silence."""
        if self.stopped or getattr(conn, "_closed", False):
            return
        if not self.ready and pcm is not None and not getattr(conn, "_client_listening", False):
            return
        loop = asyncio.get_running_loop()
        if not self.ready and self.timer is None:
            self.timer = loop.call_later(self.COLD_SECONDS, self.fail, conn, "voice_not_ready")
        if pcm is None:
            self.stopped = True
        else:
            self.last_packet = loop.time()
            self.pending_bytes += len(pcm)
            byte_limit = self.LIVE_BYTES if self.ready else self.COLD_BYTES
            frame_limit = self.LIVE_FRAMES if self.ready else self.COLD_FRAMES
            if self.pending_bytes > byte_limit or conn.asr_audio_queue.qsize() >= frame_limit:
                self.fail(conn, "audio_backlog")
                return
            if self.ready and self.timer is None:
                self._watch_gap(conn)
        # The queue has one extra slot reserved for stop. Never block the loop.
        conn.asr_audio_queue.put_nowait((self.epoch, pcm))

    def _watch_gap(self, conn):
        self.timer = None
        if self.stopped or getattr(conn, "_closed", False):
            return
        loop = asyncio.get_running_loop()
        remaining = self.last_packet + self.GAP_SECONDS - loop.time()
        if remaining > 0:
            self.timer = loop.call_later(remaining, self._watch_gap, conn)
        elif not conn.client_voice_stop and (
            conn.client_have_voice or (conn.client_listen_mode == "manual" and conn.asr_audio)
        ):
            # Missing transport data is not acoustic silence. Never run a partial command.
            self.fail(conn, "audio_gap")

    def cancel(self, conn, *, restart=False):
        self.stopped = not restart
        stop = getattr(conn.asr, "stop_ws_connection", None)
        if callable(stop):
            try:
                stop()
            except Exception as exc:
                conn.logger.bind(tag=__name__).warning(f"关闭语音通道异常: {type(exc).__name__}")
        conn.reset_audio_states()

    def fail(self, conn, reason):
        self.cancel(conn)
        conn.logger.bind(tag=__name__).warning(f"本轮语音输入已取消: {reason}")
        epoch = self.epoch

        async def report():
            if epoch == self.epoch and not getattr(conn, "_closed", False):
                await self.notify(conn, "empty", reason=reason)

        asyncio.create_task(report())
