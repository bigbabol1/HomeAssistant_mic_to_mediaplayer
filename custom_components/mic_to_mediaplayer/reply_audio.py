"""Convert a reply to the format a media player needs, and serve it.

The satellite keeps the audio it asked for. The player gets the same audio in
another format, so the reply is only synthesized once.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any

from aiohttp import web
from homeassistant.components import ffmpeg
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, OUTPUT_FORMAT_MP3, OUTPUT_FORMAT_WAV

_LOGGER = logging.getLogger(__name__)

_DATA_REPLIES = f"{DOMAIN}_replies"
_URL = f"/api/{DOMAIN}/reply"
# How long a reply can be fetched, counted from its start.
_KEEP_S = 600.0
# How long the first piece of audio may take, which includes the synthesis.
_FIRST_AUDIO_S = 30.0
_CONTENT_TYPES = {OUTPUT_FORMAT_MP3: "audio/mpeg", OUTPUT_FORMAT_WAV: "audio/wav"}
_FFMPEG_OUTPUT = {
    # A constant bitrate, as a pipe leaves no way to add the length afterwards.
    OUTPUT_FORMAT_MP3: (
        *("-f", "mp3", "-ar", "44100", "-b:a", "128k"),
        *("-write_xing", "0", "-flush_packets", "1"),
    ),
    OUTPUT_FORMAT_WAV: ("-f", "wav", "-c:a", "pcm_s16le", "-flush_packets", "1"),
}


class ReplyAudio:
    """One reply, converted while it is still being synthesized."""

    def __init__(self, hass: HomeAssistant, source: Any, audio_format: str) -> None:
        """Start converting ``source``, a stream of Home Assistant's tts."""
        self.content_type = _CONTENT_TYPES[audio_format]
        self.created = time.monotonic()
        self.error: Exception | None = None
        self._chunks: list[bytes] = []
        self._done = False
        self._news = asyncio.Event()
        self._task = hass.async_create_background_task(
            self._convert(ffmpeg.get_ffmpeg_manager(hass).binary, source, audio_format),
            f"{DOMAIN}_convert_reply",
        )

    async def async_wait_for_audio(self) -> None:
        """Wait for the first audio. Raise if there is none."""
        try:
            async with asyncio.timeout(_FIRST_AUDIO_S):
                while not self._chunks and not self._done:
                    await self._news.wait()
        except TimeoutError:
            self._task.cancel()
            raise
        if not self._chunks:
            raise self.error or ValueError("no audio")

    async def async_stream(self) -> AsyncIterator[bytes]:
        """Yield the audio from the start, as far as it gets."""
        position = 0
        while True:
            while position < len(self._chunks):
                yield self._chunks[position]
                position += 1
            if self._done:
                return
            await self._news.wait()

    def _tell(self) -> None:
        self._news.set()
        self._news = asyncio.Event()

    async def _convert(self, binary: str, source: Any, audio_format: str) -> None:
        process = None
        helpers: list[asyncio.Task] = []
        try:
            process = await asyncio.create_subprocess_exec(
                binary,
                *("-hide_banner", "-loglevel", "error", "-i", "pipe:0"),
                *(*_FFMPEG_OUTPUT[audio_format], "pipe:1"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            feed = asyncio.create_task(self._feed(process.stdin, source))
            complaints = asyncio.create_task(process.stderr.read())
            helpers = [feed, complaints]
            while chunk := await process.stdout.read(4096):
                self._chunks.append(chunk)
                self._tell()
            await feed
            if await process.wait():
                raise ValueError((await complaints).decode(errors="replace").strip())
        except Exception as err:  # noqa: BLE001
            self.error = err
            _LOGGER.debug("Converting a reply to %s failed: %r", audio_format, err)
        finally:
            for helper in helpers:
                helper.cancel()
            if process is not None and process.returncode is None:
                process.kill()
            self._done = True
            self._tell()

    @staticmethod
    async def _feed(stdin: asyncio.StreamWriter, source: Any) -> None:
        try:
            async for chunk in source.async_stream_result():
                stdin.write(chunk)
                await stdin.drain()
        except ConnectionError:
            # ffmpeg gave up, and says why itself.
            pass
        finally:
            stdin.close()


class ReplyAudioView(HomeAssistantView):
    """Serve converted replies to media players, which cannot log in.

    As with Home Assistant's own replies, the address is the secret.
    """

    requires_auth = False
    url = f"{_URL}/{{token}}"
    name = f"api:{DOMAIN}:reply"

    def __init__(self, replies: dict[str, ReplyAudio]) -> None:
        """Initialize the view."""
        self._replies = replies

    async def head(self, request: web.Request, token: str) -> web.StreamResponse:
        """Tell the type of a reply; some players ask for it first."""
        if (reply := self._replies.get(token)) is None:
            return web.Response(status=404)
        return web.Response(content_type=reply.content_type)

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        """Send a reply, while it may still be converted."""
        if (reply := self._replies.get(token)) is None:
            return web.Response(status=404)
        response = web.StreamResponse()
        response.content_type = reply.content_type
        await response.prepare(request)
        async for chunk in reply.async_stream():
            await response.write(chunk)
        await response.write_eof()
        return response


@callback
def _async_replies(hass: HomeAssistant) -> dict[str, ReplyAudio]:
    """Return the replies that can be fetched, without the old ones."""
    if (replies := hass.data.get(_DATA_REPLIES)) is None:
        replies = hass.data[_DATA_REPLIES] = {}
        hass.http.register_view(ReplyAudioView(replies))
    too_old = time.monotonic() - _KEEP_S
    for token in [key for key, reply in replies.items() if reply.created < too_old]:
        del replies[token]
    return replies


async def async_convert_reply(hass: HomeAssistant, source: Any, audio_format: str) -> str:
    """Return the relative URL of ``source`` in another format.

    Returns once there is audio to play, so that a failure is known while the
    original can still be played instead.
    """
    reply = ReplyAudio(hass, source, audio_format)
    await reply.async_wait_for_audio()
    token = f"{secrets.token_urlsafe(16)}.{audio_format}"
    _async_replies(hass)[token] = reply
    return f"{_URL}/{token}"
