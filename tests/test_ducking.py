"""The player is turned down during a turn, and always turned back up."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import PipelineEventType as Type

from custom_components.mic_to_mediaplayer import ducking as module
from custom_components.mic_to_mediaplayer import interceptor as interceptor_module
from custom_components.mic_to_mediaplayer.ducking import Ducker
from custom_components.mic_to_mediaplayer.interceptor import PipelineInterceptor

PLAYER = "media_player.b"


@pytest.fixture(autouse=True)
def short_times(monkeypatch):
    monkeypatch.setattr(module, "_SETTLE_S", 0.03)
    monkeypatch.setattr(module, "_RETRY_AFTER_S", (0.01, 0.01))
    monkeypatch.setattr(module, "_CALL_LIMIT_S", 0.2)
    monkeypatch.setattr(interceptor_module, "_FOLLOW_UP_S", 0.1)
    monkeypatch.setattr(interceptor_module, "_WAKE_WORD_STAGE_S", 0.02)
    monkeypatch.setattr(interceptor_module, "_LATE_START_S", 0.1)


class Player:
    """A media player in a Home Assistant that only knows this one."""

    def __init__(self, monkeypatch, volume=0.4, state="playing", steps=100):
        self.state = self._state(state, volume)
        self.steps = steps
        self.calls = []
        self.fail = 0
        self.listeners = []
        self.hass = MagicMock()
        self.hass.data = {}
        self.hass.states.get = lambda _: self.state
        self.hass.async_create_task = lambda coro: asyncio.ensure_future(coro)
        self.hass.services.async_call = self.call
        monkeypatch.setattr(module, "async_track_state_change_event", self.track)

    @staticmethod
    def _state(state, volume, muted=False, features=4):
        attributes = {"is_volume_muted": muted, "supported_features": features}
        if volume is not None:
            attributes["volume_level"] = volume
        return SimpleNamespace(state=state, attributes=attributes)

    def track(self, _hass, _ids, listener):
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    async def call(self, _domain, service, data, blocking=False):
        await asyncio.sleep(0.001)
        if service != "volume_set":
            self.calls.append((service, data))
            return
        self.calls.append(data["volume_level"])
        if self.fail:
            self.fail -= 1
            raise RuntimeError("no answer")
        self.set(volume=data["volume_level"])

    def set(self, volume=-1, state=None):
        """Report a new volume or state."""
        old = self.state
        if volume == -1:
            volume = old.attributes.get("volume_level")
        if volume is not None:
            volume = round(round(volume * self.steps) / self.steps, 4)
        self.state = self._state(state or old.state, volume)
        for listener in list(self.listeners):
            listener(SimpleNamespace(data={"old_state": old, "new_state": self.state}))

    @property
    def volume(self):
        return self.state.attributes.get("volume_level")


async def settle(seconds=0.02):
    await asyncio.sleep(seconds)


def during_a_turn(player, change=None, reduction=0.7):
    """Run a turn with ``change`` in the middle; return the lowered volume."""

    async def run():
        ducker = Ducker(player.hass, PLAYER)
        ducker.hold("turn", reduction)
        await settle()
        lowered = player.volume
        if change is not None:
            await settle(0.04)
            change(ducker)
            await settle()
        ducker.release("turn")
        await settle(0.06)
        assert not player.listeners or player.volume is None
        return lowered

    return asyncio.run(run())


def test_down_and_back_up(monkeypatch):
    player = Player(monkeypatch)

    assert during_a_turn(player) == 0.12
    assert player.calls == [0.12, 0.4]


@pytest.mark.parametrize(
    "state",
    [
        Player._state("paused", 0.4),
        Player._state("off", None),
        Player._state("playing", None),
        Player._state("playing", 0.0),
        Player._state("playing", 0.4, muted=True),
        Player._state("playing", 0.4, features=0),
        None,
    ],
)
def test_nothing_to_turn_down(monkeypatch, state):
    player = Player(monkeypatch)
    player.state = state
    ducker = Ducker(player.hass, PLAYER)

    async def run():
        ducker.hold("turn", 0.7)
        await settle()
        ducker.release("turn")
        await settle()

    asyncio.run(run())

    assert player.calls == []


def test_player_with_coarse_steps_comes_back(monkeypatch):
    player = Player(monkeypatch, steps=10)

    assert during_a_turn(player) == 0.1
    assert player.calls == [0.12, 0.4]


def test_group_that_changes_bit_by_bit_comes_back(monkeypatch):
    player = Player(monkeypatch)

    async def call(_domain, _service, data, blocking=False):
        start = player.volume
        for part in (0.3, 0.6, 1):
            player.set(volume=start + (data["volume_level"] - start) * part)

    player.hass.services.async_call = call

    assert during_a_turn(player) == 0.12
    assert player.volume == 0.4


@pytest.mark.parametrize(
    ("said", "new", "expected"),
    [
        ("Set the volume to 60", 0.6, 0.6),
        ("Set the volume to 20", 0.2, 0.2),
        ("A bit louder", 0.22, 0.5),
        ("A bit quieter", 0.02, 0.3),
        ("What time is it", None, 0.4),
    ],
)
def test_volume_request_during_the_turn(monkeypatch, said, new, expected):
    player = Player(monkeypatch)

    def change(ducker):
        ducker.heard(said)
        if new is not None:
            player.set(volume=new)

    during_a_turn(player, change)

    assert player.volume == pytest.approx(expected)


def test_failed_restore_is_tried_again(monkeypatch):
    player = Player(monkeypatch)

    def change(_):
        player.fail = 2

    during_a_turn(player, change)

    assert player.volume == 0.4


def test_failed_lowering_is_undone(monkeypatch):
    player = Player(monkeypatch)
    player.fail = 1

    during_a_turn(player)

    assert player.calls == [0.12, 0.4]


@pytest.mark.parametrize("away", ["unavailable", "off"])
def test_player_gone_during_the_turn_is_restored_when_back(monkeypatch, away):
    player = Player(monkeypatch)

    async def run():
        ducker = Ducker(player.hass, PLAYER)
        ducker.hold("turn", 0.7)
        await settle()
        player.set(volume=None, state=away)
        ducker.release("turn")
        await settle()
        assert player.calls == [0.12]
        player.set(volume=0.12, state="idle")
        await settle()

    asyncio.run(run())

    assert player.volume == 0.4
    assert not player.listeners


def test_shared_player_waits_for_the_last_satellite(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ducker = Ducker(player.hass, PLAYER)
        ducker.hold("a", 0.7)
        await settle()
        ducker.hold("b", 0.7)
        ducker.release("a")
        await settle()
        assert player.volume == 0.12
        ducker.release("b")
        await settle()

    asyncio.run(run())

    assert player.calls == [0.12, 0.4]


def test_forgotten_hold_runs_out(monkeypatch):
    monkeypatch.setattr(module, "_HOLD_LIMIT_S", 0.05)
    player = Player(monkeypatch)

    async def run():
        Ducker(player.hass, PLAYER).hold("turn", 0.7)
        await settle(0.12)

    asyncio.run(run())

    assert player.calls == [0.12, 0.4]


def test_quick_release_does_not_overtake_the_lowering(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ducker = Ducker(player.hass, PLAYER)
        ducker.hold("turn", 0.7)
        await asyncio.sleep(0)
        ducker.release("turn")
        await settle()

    asyncio.run(run())

    assert player.calls == [0.12, 0.4]


def test_no_lowering_while_a_reply_uses_its_own_volume(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ducker = Ducker(player.hass, PLAYER)
        await ducker.async_make_way("turn")
        player.set(volume=0.74)
        ducker.hold("next", 0.7)
        await settle()
        assert player.calls == []
        player.set(volume=0.4)
        ducker.reply_over("turn")
        await settle()
        assert player.volume == 0.12
        ducker.release("next")
        await settle()

    asyncio.run(run())

    assert player.volume == 0.4


# -- Whole turns --


def satellite(player, platform="cast", ducking=70, length=0.1, reply_volume=0):
    ic = PipelineInterceptor(
        player.hass,
        "assist_satellite.a",
        PLAYER,
        ducking=ducking,
        reply_volume=reply_volume,
    )
    ic._is_sonos = platform == "sonos"
    ic._is_music_assistant = platform == "music_assistant"
    ic._reply_length = AsyncMock(return_value=length)
    ic._signal_tts_finished = MagicMock()
    ic._persistent_switch_on = MagicMock(return_value=False)
    ic._call_esphome_service = AsyncMock()
    ic._wait_for_media_player_idle = AsyncMock()
    return ic


def send(ic, *types, continue_conversation=False):
    data = {
        Type.STT_END: {"stt_output": {"text": "Hello"}},
        Type.INTENT_END: {
            "intent_output": {
                "response": {"speech": {"plain": {"speech": "Hi"}}},
                "continue_conversation": continue_conversation,
            }
        },
        Type.TTS_END: {"tts_output": {"url": "http://ha/a.mp3", "token": "a.mp3"}},
    }
    for event_type in types:
        ic._intercepted_on_pipeline_event(
            SimpleNamespace(type=event_type, data=data.get(event_type))
        )


LISTEN = (Type.RUN_START, Type.STT_START)
ANSWER = (Type.STT_END, Type.INTENT_END, Type.TTS_START, Type.TTS_END, Type.RUN_END)


def reply_call(player):
    return next(call[1] for call in player.calls if isinstance(call, tuple))


def test_sonos_stays_down_until_the_reply_has_ended(monkeypatch):
    monkeypatch.setattr(interceptor_module, "_STABLE_IDLE_S", 0.02)
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player, platform="sonos")
        send(ic, *LISTEN)
        await settle()
        send(ic, *ANSWER)
        await settle(0.06)
        assert player.volume == 0.12
        await settle(0.12)

    asyncio.run(run())

    assert reply_call(player)["extra"] == {"volume": 40}
    assert player.volume == 0.4


def test_other_player_is_back_up_before_the_reply(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player)
        send(ic, *LISTEN)
        await settle()
        send(ic, *ANSWER)
        await settle(0.05)

    asyncio.run(run())

    assert [c if isinstance(c, float) else c[0] for c in player.calls] == [
        0.12,
        0.4,
        "play_media",
    ]
    assert "extra" not in reply_call(player)


def test_sonos_stays_down_into_the_follow_up(monkeypatch):
    monkeypatch.setattr(interceptor_module, "_STABLE_IDLE_S", 0.0)
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player, platform="sonos", length=0.02)
        send(ic, *LISTEN)
        await settle()
        send(ic, *ANSWER, continue_conversation=True)
        await settle(0.06)
        send(ic, *LISTEN)
        await settle(0.15)
        assert player.volume == 0.12
        # Nobody answered.
        send(ic, Type.ERROR, Type.RUN_END)
        await settle()

    asyncio.run(run())

    assert [c for c in player.calls if isinstance(c, float)] == [0.12, 0.4]


def test_follow_up_that_never_comes(monkeypatch):
    monkeypatch.setattr(interceptor_module, "_STABLE_IDLE_S", 0.0)
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player, platform="sonos", length=0.02)
        send(ic, *LISTEN)
        await settle()
        send(ic, *ANSWER, continue_conversation=True)
        # A wake word stage opens the next run at once and then just waits.
        send(ic, Type.RUN_START, Type.WAKE_WORD_START)
        await settle(0.2)

    asyncio.run(run())

    assert player.volume == 0.4


@pytest.mark.parametrize("end", [(Type.ERROR, Type.RUN_END), (Type.RUN_END,)])
def test_turn_without_a_reply(monkeypatch, end):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player)
        send(ic, *LISTEN)
        await settle()
        assert player.volume == 0.12
        send(ic, *end)
        await settle()

    asyncio.run(run())

    assert player.calls == [0.12, 0.4]


def test_unload_gives_the_volume_back(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player)
        send(ic, *LISTEN)
        await settle()
        await ic.async_stop()
        assert player.volume == 0.4

    asyncio.run(run())


def test_switched_off_changes_nothing(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player, ducking=0)
        send(ic, *LISTEN, *ANSWER)
        await settle()

    asyncio.run(run())

    assert [call[0] for call in player.calls] == ["play_media"]


# -- From the wake word on --


def test_down_while_the_wake_word_is_verified(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player)
        send(ic, Type.RUN_START)
        await settle(0.06)
        assert player.volume == 0.12
        send(ic, Type.WAKE_WORD_END, Type.STT_START)
        await settle()
        send(ic, *ANSWER)
        await settle(0.2)

    asyncio.run(run())

    assert [c for c in player.calls if isinstance(c, float)] == [0.12, 0.4]


def test_refused_wake_word_gives_the_volume_back(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player)
        send(ic, Type.RUN_START)
        await settle(0.06)
        send(ic, Type.RUN_END)
        await settle()

    asyncio.run(run())

    assert player.calls == [0.12, 0.4]


def test_run_that_ends_at_once_changes_nothing(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player)
        send(ic, Type.RUN_START, Type.RUN_END)
        await settle(0.06)
        send(ic, Type.RUN_START)
        await ic.async_stop()
        await settle(0.06)

    asyncio.run(run())

    assert player.calls == []


def test_wake_word_found_by_home_assistant(monkeypatch):
    """Its run is open all the time, and must not keep the player down."""
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player)
        # Even if the stage is announced late, and at once from then on.
        send(ic, Type.RUN_START)
        await settle(0.06)
        send(ic, Type.WAKE_WORD_START)
        await settle()
        assert player.calls == [0.12, 0.4]
        send(ic, Type.WAKE_WORD_END, Type.STT_START)
        await settle()
        assert player.volume == 0.12
        send(ic, Type.RUN_END, Type.RUN_START)
        await settle(0.06)
        assert player.calls == [0.12, 0.4, 0.12, 0.4]
        # The satellite now finds the wake word itself.
        send(ic, Type.STT_START, Type.RUN_END, Type.RUN_START)
        await settle(0.06)
        assert player.volume == 0.12
        send(ic, Type.RUN_END)
        await settle()

    asyncio.run(run())

    assert player.volume == 0.4


# -- A volume for replies --


@pytest.mark.parametrize("ducking", [0, 70])
@pytest.mark.parametrize(
    ("platform", "extra"),
    [("sonos", {"volume": 22}), ("music_assistant", {"announce_volume": 22})],
)
def test_player_that_takes_the_volume_with_the_reply(
    monkeypatch, platform, extra, ducking
):
    player = Player(monkeypatch)
    monkeypatch.setattr(interceptor_module, "_STABLE_IDLE_S", 0.05)

    async def run():
        ic = satellite(player, platform, ducking=ducking, reply_volume=22)
        send(ic, *LISTEN)
        await settle()
        send(ic, *ANSWER)
        await settle(0.3)

    asyncio.run(run())

    assert reply_call(player)["extra"] == extra
    assert 0.22 not in player.calls
    assert player.volume == 0.4


@pytest.mark.parametrize(
    ("ducking", "calls"), [(0, [0.22, 0.4]), (70, [0.12, 0.22, 0.4])]
)
def test_other_player_is_set_for_the_reply(monkeypatch, ducking, calls):
    player = Player(monkeypatch)
    during = []

    async def run():
        ic = satellite(player, ducking=ducking, reply_volume=22, length=0.1)
        ic._wait_for_media_player_idle = lambda: asyncio.sleep(0.15)
        send(ic, *LISTEN)
        await settle(0.05)
        send(ic, *ANSWER)
        await settle(0.1)
        during.append(player.volume)
        await settle(0.2)

    asyncio.run(run())

    assert "extra" not in reply_call(player)
    assert during == [0.22]
    assert [c for c in player.calls if isinstance(c, float)] == calls


@pytest.mark.parametrize(
    ("watched", "low_until"),
    # Missed a late start, or music goes on afterwards and hides the end.
    [(0.0, 0.2), (5.0, 0.3)],
)
def test_reply_volume_lasts_as_long_as_the_reply(monkeypatch, watched, low_until):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player, ducking=0, reply_volume=22, length=0.2)
        ic._wait_for_media_player_idle = lambda: asyncio.sleep(watched)
        send(ic, *LISTEN, *ANSWER)
        await settle(low_until - 0.05)
        assert player.volume == 0.22
        await settle(0.12)
        assert player.volume == 0.4

    asyncio.run(run())


def test_failed_play_call_still_undoes_the_reply_volume(monkeypatch):
    player = Player(monkeypatch)
    call = player.hass.services.async_call

    async def failing(domain, service, data, blocking=False):
        await call(domain, service, data)
        if service == "play_media":
            raise RuntimeError("no")

    player.hass.services.async_call = failing

    async def run():
        ic = satellite(player, reply_volume=22)
        send(ic, *LISTEN)
        await settle()
        send(ic, *ANSWER)
        await settle(0.3)

    asyncio.run(run())

    assert player.volume == 0.4


def test_unload_during_the_reply_undoes_its_volume(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player, ducking=0, reply_volume=22, length=0.5)
        ic._wait_for_media_player_idle = lambda: asyncio.sleep(1)
        send(ic, *LISTEN, *ANSWER)
        await settle(0.05)
        assert player.volume == 0.22
        await ic.async_stop()
        assert player.volume == 0.4

    asyncio.run(run())


def off_player(monkeypatch, volume):
    """A Cast speaker is off when silent; only its entity knows the volume."""
    player = Player(monkeypatch, volume=None, state="off")
    entity = SimpleNamespace(volume_level=volume)
    player.hass.data["media_player"] = SimpleNamespace(get_entity=lambda _: entity)
    call = player.call

    async def with_entity(domain, service, data, blocking=False):
        if service == "volume_set":
            player.calls.append(data["volume_level"])
            entity.volume_level = data["volume_level"]
        else:
            await call(domain, service, data)

    player.hass.services.async_call = with_entity
    return player, entity


def test_reply_volume_on_a_speaker_that_is_off(monkeypatch):
    player, entity = off_player(monkeypatch, 0.4)

    async def run():
        ic = satellite(player, reply_volume=22)
        send(ic, *LISTEN)
        await settle()
        send(ic, *ANSWER)
        await settle(0.05)
        assert entity.volume_level == 0.22
        await settle(0.3)

    asyncio.run(run())

    assert [c for c in player.calls if isinstance(c, float)] == [0.22, 0.4]


def test_speaker_with_unknown_volume_keeps_it(monkeypatch):
    player, _ = off_player(monkeypatch, None)

    async def run():
        ic = satellite(player, reply_volume=22)
        send(ic, *LISTEN, *ANSWER)
        await settle(0.3)

    asyncio.run(run())

    assert [call[0] for call in player.calls] == ["play_media"]


def test_volume_asked_for_before_the_reply_stays(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ic = satellite(player, reply_volume=22)
        send(ic, *LISTEN)
        await settle(0.06)
        send(ic, Type.STT_END)
        player.set(volume=0.22)  # "a bit louder", from the lowered 0.12
        send(ic, Type.INTENT_END, Type.TTS_END, Type.RUN_END)
        await settle(0.4)

    asyncio.run(run())

    assert player.volume == 0.5


def test_next_turn_right_after_a_reply_with_its_own_volume(monkeypatch):
    player = Player(monkeypatch)

    async def run():
        ducker = Ducker(player.hass, PLAYER)
        await ducker.async_make_way("reply", 0.22)
        ducker.hold("next", 0.7)
        await settle()
        assert player.volume == 0.22
        ducker.reply_over("reply")
        await settle()
        assert player.volume == 0.12
        ducker.release("next")
        await settle()

    asyncio.run(run())

    assert player.calls == [0.22, 0.12, 0.4]
