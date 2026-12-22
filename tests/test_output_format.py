"""The audio format sent to the media player."""

import asyncio
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.components import ffmpeg, tts

from custom_components.mic_to_mediaplayer import reply_audio
from custom_components.mic_to_mediaplayer.interceptor import PipelineInterceptor

FLAC_URL = "/api/tts_proxy/abc.flac"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


@pytest.fixture(autouse=True)
def tools():
    ffmpeg.get_ffmpeg_manager.return_value = SimpleNamespace(binary="ffmpeg")
    tts.async_get_stream.side_effect = None
    tts.async_create_stream.reset_mock()


def interceptor(output_format="auto", sonos=False):
    hass = MagicMock()
    hass.data = {}
    hass.async_create_background_task = lambda coro, _: asyncio.ensure_future(coro)
    result = PipelineInterceptor(
        hass, "assist_satellite.a", "media_player.b", None, output_format
    )
    result._is_sonos = sonos
    return result


def encode(*encoding, seconds=3):
    return subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i"]
        + [f"sine=frequency=300:duration={seconds}:sample_rate=22050", *encoding]
        + ["pipe:1"],
        check=True,
        capture_output=True,
    ).stdout


def pipeline_plays(audio, pause=0.0, error=None):
    """Let the pipeline's stream deliver ``audio``, then ``error``."""

    async def stream_result():
        for start in range(0, len(audio), 4096):
            yield audio[start : start + 4096]
            await asyncio.sleep(pause)
        if error:
            raise error

    tts.async_get_stream.return_value = SimpleNamespace(
        async_stream_result=stream_result
    )


def replies(ic):
    return ic.hass.data["mic_to_mediaplayer_replies"]


async def fetch(ic, url):
    chunks = replies(ic)[url.rsplit("/", 1)[-1]].async_stream()
    return b"".join([chunk async for chunk in chunks])


def probe(audio):
    """Return what ffprobe says about ``audio``, and its length in seconds."""
    info = subprocess.run(
        ["ffprobe", "-loglevel", "error", "-show_entries"]
        + ["stream=codec_name,sample_rate", "-of", "csv=p=0", "pipe:0"],
        input=audio,
        check=True,
        capture_output=True,
    ).stdout.decode()
    pcm = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", "pipe:0"]
        + ["-f", "s16le", "-ac", "1", "-ar", "8000", "pipe:1"],
        input=audio,
        check=True,
        capture_output=True,
    ).stdout
    return info.strip().split(",")[0], len(pcm) / 16000


@pytest.mark.parametrize(
    ("output_format", "sonos", "url", "wanted"),
    [
        ("auto", True, FLAC_URL, "mp3"),
        ("auto", True, "/api/tts_proxy/abc.mp3", None),
        ("auto", True, "/api/tts_proxy/abc.wav", None),
        ("auto", True, "/api/tts_proxy/abc.FLAC", "mp3"),
        ("auto", False, FLAC_URL, None),
        ("original", True, FLAC_URL, None),
        ("mp3", False, FLAC_URL, "mp3"),
        ("mp3", False, "/api/tts_proxy/abc.mp3", None),
        ("wav", False, FLAC_URL, "wav"),
        ("wav", True, "/api/tts_proxy/abc.mp3", "wav"),
    ],
)
def test_wanted_format(output_format, sonos, url, wanted):
    assert interceptor(output_format, sonos)._wanted_format(url) == wanted


@needs_ffmpeg
@pytest.mark.parametrize("source", [["-f", "flac"], ["-f", "wav"], ["-f", "mp3"]])
@pytest.mark.parametrize(("wanted", "codec"), [("mp3", "mp3"), ("wav", "pcm_s16le")])
def test_the_pipelines_audio_is_converted(source, wanted, codec):
    pipeline_plays(encode(*source))
    ic = interceptor(wanted)

    async def run():
        # Asked for although it may already be in that format.
        url = await reply_audio.async_convert_reply(
            ic.hass, tts.async_get_stream(), wanted
        )
        assert url.endswith(f".{wanted}")
        # A group of speakers fetches it more than once.
        return await asyncio.gather(fetch(ic, url), fetch(ic, url))

    first, second = asyncio.run(run())

    assert first == second
    name, length = probe(first)
    assert name == codec
    assert length == pytest.approx(3, abs=0.15)


@needs_ffmpeg
def test_nothing_is_synthesized_again():
    pipeline_plays(encode("-f", "flac"))
    ic = interceptor(sonos=True)

    url = asyncio.run(ic._url_in_output_format(FLAC_URL))

    assert url.startswith("/api/mic_to_mediaplayer/reply/") and url.endswith(".mp3")
    assert tts.async_get_stream.call_args.args[1] == "abc.flac"
    tts.async_create_stream.assert_not_called()


def test_players_that_need_no_conversion_keep_the_url():
    ic = interceptor(sonos=False)

    assert asyncio.run(ic._url_in_output_format(FLAC_URL)) == FLAC_URL
    assert ic.hass.data == {}


@needs_ffmpeg
def test_playing_starts_before_the_reply_is_complete():
    pipeline_plays(encode("-f", "wav", seconds=20), pause=0.01)
    ic = interceptor(sonos=True)

    async def run():
        url = await ic._url_in_output_format(FLAC_URL)
        reply = replies(ic)[url.rsplit("/", 1)[-1]]
        assert not reply._done
        return await fetch(ic, url)

    assert probe(asyncio.run(run()))[1] == pytest.approx(20, abs=0.15)


@pytest.mark.parametrize("failure", ["gone", "broken", "empty", "no_ffmpeg", "source"])
def test_any_failure_plays_the_original(failure):
    pipeline_plays(
        {"broken": b"not audio" * 100, "no_ffmpeg": b"x"}.get(failure, b""),
        error=RuntimeError("the TTS service is down") if failure == "source" else None,
    )
    if failure == "gone":
        tts.async_get_stream.return_value = None
    if failure == "no_ffmpeg" or shutil.which("ffmpeg") is None:
        ffmpeg.get_ffmpeg_manager.return_value = SimpleNamespace(binary="/missing")
    ic = interceptor("mp3")

    assert asyncio.run(ic._url_in_output_format(FLAC_URL)) == FLAC_URL
    assert "mic_to_mediaplayer_replies" not in ic.hass.data


def test_a_reply_that_never_comes_plays_the_original(monkeypatch):
    monkeypatch.setattr(reply_audio, "_FIRST_AUDIO_S", 0.05)

    async def stream_result():
        await asyncio.sleep(5)
        yield b""

    tts.async_get_stream.return_value = SimpleNamespace(
        async_stream_result=stream_result
    )
    ic = interceptor("mp3")

    async def run():
        async with asyncio.timeout(2):
            return await ic._url_in_output_format(FLAC_URL)

    assert asyncio.run(run()) == FLAC_URL


@needs_ffmpeg
def test_the_log_says_why_a_conversion_failed(caplog):
    pipeline_plays(b"not audio" * 100)

    asyncio.run(interceptor("mp3")._url_in_output_format(FLAC_URL))

    assert "Invalid data" in caplog.text


@needs_ffmpeg
def test_old_replies_are_dropped(monkeypatch):
    pipeline_plays(encode("-f", "flac", seconds=1))
    ic = interceptor("mp3")

    async def run():
        await ic._url_in_output_format(FLAC_URL)
        await ic._url_in_output_format(FLAC_URL)
        assert len(replies(ic)) == 2
        for reply in replies(ic).values():
            reply.created -= reply_audio._KEEP_S + 1
        await ic._url_in_output_format(FLAC_URL)

    asyncio.run(run())

    assert len(replies(ic)) == 1
    ic.hass.http.register_view.assert_called_once()
