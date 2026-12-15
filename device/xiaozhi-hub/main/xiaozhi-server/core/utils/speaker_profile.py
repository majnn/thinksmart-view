"""Opt-in, same-home voice style. Never forwards an identity to the LLM."""
import asyncio
import os
import re

import aiohttp

MAX = 96000  # First 3 seconds of VAD-confirmed PCM, 16 kHz mono, s16le.
MIN = 38400
TOKEN = os.environ.get("THINKSMART_SPEAKER_TOKEN", "")
ENABLED = bool(re.fullmatch(r"[0-9a-f]{64}", TOKEN))
LOCAL = "http://127.0.0.1:18694"
HINTS = {
    "brief": "当前这次答复优先简短，先讲结论。",
    "gentle": "当前这次答复使用温和、简单自然的语气。",
    "steps": "当前这次答复适合给出简短、清楚的步骤。",
}


def offer(conn, pcm):
    if not ENABLED or not pcm:
        return
    buf = getattr(conn, "_speaker_pcm", None)
    if buf is None:
        buf = conn._speaker_pcm = bytearray()
    room = MAX - len(buf)
    if room > 0:
        buf.extend(pcm[:room])


def clear(conn):
    if getattr(conn, "_speaker_pcm", None) is not None:
        conn._speaker_pcm = None


def take(conn):
    buf = getattr(conn, "_speaker_pcm", None)
    clear(conn)
    return bytes(buf) if ENABLED and buf and MIN <= len(buf) <= MAX else None


async def _json(response):
    if response.status != 200 or response.content_type != "application/json":
        return {}
    import json
    raw = await response.content.readexactly(response.content_length) if (
        response.content_length is not None and 0 < response.content_length <= 1024) else b""
    value = json.loads(raw)
    return value if isinstance(value, dict) else {}


async def _style(pcm):
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=.24), trust_env=False,
        headers={"Authorization": "Bearer " + TOKEN},
    ) as sess:
        # The Hub sends no audio while the Mac has no enrolled profiles.
        async with sess.get(LOCAL + "/health", allow_redirects=False) as response:
            if (await _json(response)).get("enrolled") is not True:
                return None
        async with sess.post(
            LOCAL + "/identify", data=pcm, headers={"Content-Type": "application/octet-stream"},
            allow_redirects=False,
        ) as response:
            payload = await _json(response)
            v = payload.get("style")
            return v if payload.get("match") is True and isinstance(v, str) and v in HINTS else None


async def style_for(pcm):
    if not ENABLED or not pcm or not MIN <= len(pcm) <= MAX or len(pcm) % 2:
        return None
    try:
        return await asyncio.wait_for(_style(pcm), timeout=.28)
    except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, aiohttp.ClientError):
        return None


def decorate(messages, style):
    hint = HINTS.get(style) if isinstance(style, str) else None
    if not hint or not messages or messages[0].get("role") != "system":
        return messages
    return [{**messages[0], "content": messages[0]["content"] + "\n\n" + hint}, *messages[1:]]
