"""The xiaozhi WebSocket protocol, as spoken by xiaozhi-hub-server.

Client → hub: hello (features mcp, Opus 16 kHz mono), listen start/stop, abort, mcp
replies, binary Opus frames. Hub → client: hello (session_id, its audio parameters), stt,
llm, tts start/sentence_start/stop, mcp requests, server, binary Opus frames.
"""
import asyncio
from collections import deque
import json
import logging

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

log = logging.getLogger(__name__)


class Hub:
    def __init__(self, url, device_id, client_id, token, on_json, on_audio, on_closed):
        self.url = url
        self.headers = {'Authorization': f'Bearer {token}', 'Protocol-Version': '1',
                        'Device-Id': device_id, 'Client-Id': client_id}
        self.on_json, self.on_audio, self.on_closed = on_json, on_audio, on_closed
        self.ws = None
        self.session_id = None
        self.audio_params = {'sample_rate': 24000, 'frame_duration': 60}
        self._reader = None
        self._closing = False
        self.features = {}
        # A single worker even across reconnects: a tool may have started a device action
        # in an executor already. Never retry it or run another one concurrently.
        self._tool_calls = deque()
        self._tool_worker = None

    @property
    def connected(self):
        return self.ws is not None and not self._closing

    async def connect(self):
        """Open the channel and exchange hellos; raises on failure."""
        ws = await connect(self.url, additional_headers=self.headers, open_timeout=5,
                           ping_interval=20, ping_timeout=20, close_timeout=3,
                           max_size=10 * 1024 * 1024, compression=None)
        try:
            await ws.send(json.dumps({
                'type': 'hello', 'version': 1, 'transport': 'websocket',
                # no 'aec': with it the hub cuts a reply off as soon as its VAD hears anything. Only the
                # wake word or the button interrupts here (app.py), and the mic isn't uploaded during a reply
                # vad_end: the hub says when its VAD decides the user finished (the page shows "recognising")
                # ready_on_tts_start: messages and audio are handled in order, so audio right after "tts start"
                # plays (the hub need not wait before a cached reply such as "我在")
                # emoji: False — ThinkSmart View renders clean spoken text + native rich cards (no ESP32 LCD faces)
                'features': {'mcp': True, 'vad_end': True, 'ready_on_tts_start': True, 'emoji': False},
                'audio_params': {'format': 'opus', 'sample_rate': 16000, 'channels': 1, 'frame_duration': 20},
            }))
            deadline = asyncio.get_running_loop().time() + 10.0
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError('hello timeout')
                msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
                if isinstance(msg, str):
                    data = json.loads(msg)
                    if isinstance(data, dict) and data.get('type') == 'hello':
                        break
        except BaseException:
            await ws.close()
            raise
        self.session_id = data.get('session_id')
        self.audio_params.update(data.get('audio_params') or {})
        self.features = data.get('features') or {}   # vad_end: the hub tells when it recognised nothing
        self._closing = False
        self.ws = ws
        self._reader = asyncio.create_task(self._read(ws))
        log.info('connected to hub, session %s, audio %s', self.session_id, self.audio_params)

    async def _tool_error(self, ws, payload, code, message):
        if self.ws is ws and self.connected and payload.get('id') is not None:
            await self.send({'type': 'mcp', 'payload': {
                'jsonrpc': '2.0', 'id': payload['id'], 'error': {'code': code, 'message': message},
            }})

    async def _drain_tools(self):
        try:
            while self._tool_calls:
                ws, data = self._tool_calls.popleft()
                if self.ws is not ws or self._closing:
                    continue
                try:
                    await self.on_json(data)
                except Exception as exc:
                    log.warning('tool handler failed: %s', type(exc).__name__)
                    await self._tool_error(ws, data['payload'], -32603, 'Tool execution failed')
        finally:
            self._tool_worker = None

    async def _read(self, ws):
        try:
            async for msg in ws:
                if self.ws is not ws or self._closing:
                    break
                if isinstance(msg, bytes):
                    self.on_audio(msg)
                else:
                    try:
                        data = json.loads(msg)
                    except ValueError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    # Keep hello/list, VAD, TTS and interruption acknowledgements in wire order.
                    # Only slow tool execution moves off the WebSocket receive path.
                    payload = data.get('payload')
                    if (data.get('type') == 'mcp' and isinstance(payload, dict)
                            and payload.get('method') == 'tools/call'):
                        if payload.get('id') is None:
                            continue
                        if len(self._tool_calls) >= 8 or len(msg) > 65536:
                            await self._tool_error(ws, payload, -32001, 'Tool queue full or request too large')
                            continue
                        self._tool_calls.append((ws, data))
                        if self._tool_worker is None:
                            self._tool_worker = asyncio.create_task(self._drain_tools())
                        continue
                    await self.on_json(data)
        except ConnectionClosed:
            pass
        except Exception:
            log.exception('hub reader failed')
        finally:
            try:
                self._tool_calls = deque(item for item in self._tool_calls if item[0] is not ws)
                if self.ws is ws:
                    self.ws = None
                    self._closing = False
                    log.info('hub connection closed')
                    await self.on_closed()
            finally:
                await ws.close()   # after a handler error it is still open: don't leave the hub's session hanging

    async def send(self, msg):
        if self.ws is None or self._closing:
            return False
        msg.setdefault('session_id', self.session_id)
        try:
            await self.ws.send(json.dumps(msg, ensure_ascii=False))
            return True
        except (ConnectionClosed, OSError):
            return False

    async def send_audio(self, packet):
        if self.ws is not None and not self._closing:
            try:
                await self.ws.send(packet)
            except (ConnectionClosed, OSError):
                pass

    async def close(self):
        ws, reader = self.ws, self._reader
        if ws is not None:
            self._closing = True
            await ws.close()
        if reader is not None and reader is not asyncio.current_task():
            try:
                await asyncio.wait_for(reader, timeout=1.2)
            except asyncio.TimeoutError:
                reader.cancel()
                try:
                    await reader
                except (asyncio.CancelledError, Exception):
                    pass
            except Exception:
                pass
