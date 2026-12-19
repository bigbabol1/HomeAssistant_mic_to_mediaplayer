"""When a reply on a Sonos counts as finished."""

import asyncio
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components import ffmpeg, tts

from custom_components.mic_to_mediaplayer import interceptor as module
from custom_components.mic_to_mediaplayer.interceptor import PipelineInterceptor

URL = "http://ha.local:8123/api/tts_proxy/abc.mp3"
LENGTH = 0.4
SETTLE = 0.1


@pytest.fixture(autouse=True)
def short_times(monkeypatch):
    monkeypatch.setattr(module, "_STABLE_IDLE_S", SETTLE)
    monkeypatch.setattr(module, "_POLL_S", 0.01)


def make(state, sonos=True, length=LENGTH):
    """Return an interceptor whose player always reports ``state``."""
    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    hass.services.async_call = AsyncMock()
    hass.states.get.return_value = SimpleNamespace(state=state)
    ic = PipelineInterceptor(hass, "assist_satellite.a", "media_player.b")
    ic._is_sonos = sonos
    ic._reply_length = AsyncMock(return_value=length)
    ic._signal_tts_finished = MagicMock()
    ic._persistent_switch_on = MagicMock(return_value=False)
    ic._call_esphome_service = AsyncMock()
    ic._wait_for_media_player_idle = AsyncMock()
    return ic


def play(ic, continue_flag=True):
    """Play a reply and return how long it took to count as finished."""

    async def run():
        loop = asyncio.get_running_loop()
        started = loop.time()
        await ic._play_tts_on_media_player(URL, ic._run_seq, continue_flag)
        return loop.time() - started

    return asyncio.run(run())


@pytest.mark.parametrize("state", ["playing", "paused", "idle"])
def test_sonos_reply_ends_after_its_length_whatever_the_state(state):
    ic = make(state)

    took = play(ic)

    assert LENGTH + SETTLE <= took < LENGTH + SETTLE + 0.3
    ic._wait_for_media_player_idle.assert_not_awaited()
    ic._signal_tts_finished.assert_called_once()
    ic._call_esphome_service.assert_awaited_once_with("start_follow_up")


def test_unknown_length_falls_back_to_the_state():
    ic = make("playing", length=None)

    play(ic)

    ic._wait_for_media_player_idle.assert_awaited_once()
    ic._signal_tts_finished.assert_called_once()


def test_other_players_are_not_measured():
    ic = make("playing", sonos=False)

    play(ic)

    ic._reply_length.assert_not_called()
    ic._wait_for_media_player_idle.assert_awaited_once()


def test_speaker_without_announcements_is_watched_after_the_length():
    ic = make("idle")
    started_playing = SimpleNamespace(state="playing")

    async def play_media(*args, **kwargs):
        ic.hass.states.get.return_value = started_playing

    ic.hass.services.async_call.side_effect = play_media

    play(ic)

    ic._wait_for_media_player_idle.assert_awaited_once()


def test_failed_play_call_signals_at_once():
    ic = make("playing")
    ic.hass.services.async_call.side_effect = RuntimeError("websocket")

    assert play(ic) < LENGTH

    ic._signal_tts_finished.assert_called_once()
    ic._call_esphome_service.assert_not_awaited()


def test_new_run_during_the_reply_is_not_signalled():
    ic = make("playing")

    async def run():
        task = asyncio.create_task(ic._play_tts_on_media_player(URL, 0, True))
        await asyncio.sleep(LENGTH / 2)
        ic._run_seq += 1
        await task

    asyncio.run(run())

    ic._signal_tts_finished.assert_not_called()


def measure(audio):
    async def stream_result():
        # In pieces, as a reply still being synthesized arrives.
        for start in range(0, len(audio), 4096):
            yield audio[start : start + 4096]

    tts.async_get_stream.side_effect = None
    tts.async_get_stream.return_value = SimpleNamespace(
        async_stream_result=stream_result
    )
    ffmpeg.get_ffmpeg_manager.return_value = SimpleNamespace(binary="ffmpeg")
    ic = PipelineInterceptor(MagicMock(), "assist_satellite.a", "media_player.b")
    return asyncio.run(ic._reply_length(URL))


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize(
    "encoding", [["-f", "mp3", "-q:a", "0"], ["-f", "wav"], ["-f", "flac"]]
)
def test_length_of_audio_converted_through_a_pipe(encoding):
    audio = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i"]
        + ["sine=frequency=300:duration=7.5", *encoding, "pipe:1"],
        check=True,
        capture_output=True,
    ).stdout

    assert measure(audio) == pytest.approx(7.5, abs=0.15)
    assert tts.async_get_stream.call_args.args[1] == "abc.mp3"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_broken_audio_has_no_length():
    assert measure(b"not audio" * 100) is None


def test_missing_stream_has_no_length():
    tts.async_get_stream.side_effect = None
    tts.async_get_stream.return_value = None
    ic = PipelineInterceptor(MagicMock(), "assist_satellite.a", "media_player.b")

    assert asyncio.run(ic._reply_length(URL)) is None
