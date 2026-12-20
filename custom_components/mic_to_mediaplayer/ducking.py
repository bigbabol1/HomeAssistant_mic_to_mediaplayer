"""Lower a media player while someone talks to a satellite.

Music or a film in the room makes speech hard to recognize, so the player is
turned down from the wake word on and turned back up when the turn is over.
The part that matters is the way back: a speaker left quiet is worse than one
that was never turned down.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Hashable
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_DATA_DUCKERS = f"{DOMAIN}_duckers"
# media_player.MediaPlayerEntityFeature.VOLUME_SET
_FEATURE_VOLUME_SET = 4
# Nothing is heard from these, or only a pause.
_SILENT_STATES = {"idle", "paused", "off", "standby", "unknown", "unavailable"}
# A turn that shows no progress for this long gives the volume back.
_HOLD_LIMIT_S = 60.0
# Volume changes this soon after turning the player down are still our own:
# a group reports its speakers one after the other.
_SETTLE_S = 2.0
# Players round the volume to their own steps.
_TOLERANCE = 0.015
# A change up to this much is taken for "a bit louder" rather than a level.
_STEP = 0.1
_CALL_LIMIT_S = 10.0
_RETRY_AFTER_S = (1.0, 5.0, 30.0)
# How long a reply waits for the volume to be back.
_MAKE_WAY_LIMIT_S = 2.0


@callback
def async_get_ducker(hass: HomeAssistant, entity_id: str) -> Ducker:
    """Return the ducker of a player, which all its satellites share."""
    duckers = hass.data.setdefault(_DATA_DUCKERS, {})
    if entity_id not in duckers:
        duckers[entity_id] = Ducker(hass, entity_id)
    return duckers[entity_id]


def _close(one: float, other: float) -> bool:
    return abs(one - other) <= _TOLERANCE


def _volume(state: State | None) -> float | None:
    if state is None or state.state in ("off", "unavailable", "unknown"):
        return None
    return state.attributes.get("volume_level")


class Ducker:
    """Keep one media player turned down for as long as someone holds it."""

    def __init__(self, hass: HomeAssistant, entity_id: str) -> None:
        """Initialize the ducker."""
        self.hass = hass
        self._entity_id = entity_id
        # Who needs the player quiet, and when that claim runs out.
        self._holds: dict[Hashable, asyncio.TimerHandle] = {}
        self._reduction = 0.0
        # Replies being handed to the player, which wants its normal volume.
        self._replies = 0
        # The volume to go back to; None while the player is not turned down.
        self._original: float | None = None
        # What the player reports as its volume while turned down.
        self._lowered = 0.0
        self._lowered_seen = False
        self._settled_at: float | None = None
        self._heard = ""
        self._task: asyncio.Task | None = None
        self._unsub_state: Any = None
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_on_stop)

    # -- What the satellites ask for --

    @callback
    def hold(self, token: Hashable, reduction: float) -> None:
        """Turn the player down until ``token`` is released."""
        self._reduction = reduction
        self._set_limit(token, _HOLD_LIMIT_S)
        self._update()

    @callback
    def extend(self, token: Hashable, seconds: float = 0.0) -> None:
        """Keep a hold alive, for ``seconds`` more than the usual limit."""
        if token in self._holds:
            self._set_limit(token, _HOLD_LIMIT_S + seconds)

    @callback
    def heard(self, text: str | None) -> None:
        """Note what was said, which may have been about the volume."""
        self._heard += f" {text or ''}"

    @callback
    def release(self, token: Hashable, delay: float = 0.0) -> None:
        """Give up a hold, after ``delay`` if a follow-up may take over."""
        if token not in self._holds:
            return
        if delay:
            self._set_limit(token, delay)
            return
        self._holds.pop(token).cancel()
        self._update()

    async def async_make_way(self, token: Hashable) -> None:
        """Bring the volume back for a reply, until ``reply_handed_over``."""
        self._replies += 1
        self.release(token)
        self._update()
        await self._async_settle(_MAKE_WAY_LIMIT_S)

    @callback
    def reply_handed_over(self) -> None:
        """Note that the player is done with the call that played a reply.

        Until then its volume may be the one it uses for announcements, which
        must not be mistaken for the normal one.
        """
        self._replies -= 1
        self._update()

    async def async_release_all(self, tokens: Any = None) -> None:
        """Drop the given holds, or all, and wait for the volume."""
        for token in list(self._holds) if tokens is None else list(tokens):
            self.release(token)
        await self._async_settle(_CALL_LIMIT_S)

    @property
    def holds(self) -> list[Hashable]:
        """Return the current holds."""
        return list(self._holds)

    @property
    def reply_volume(self) -> float | None:
        """Return the volume a reply should have, if not the present one."""
        return None if self._original is None else self._volume_to_restore()

    # -- Turning down and up --

    @callback
    def _set_limit(self, token: Hashable, seconds: float) -> None:
        if token in self._holds:
            self._holds[token].cancel()
        self._holds[token] = asyncio.get_running_loop().call_later(
            seconds, self.release, token
        )

    def _wanted(self) -> bool:
        return bool(self._holds) and not self._replies

    @callback
    def _update(self) -> None:
        """Start working towards the wanted volume, one call at a time."""
        if self._wanted() == (self._original is not None):
            return
        if self._task is None or self._task.done():
            self._task = self.hass.async_create_task(self._async_apply())

    async def _async_apply(self) -> None:
        while (lower := self._wanted()) != (self._original is not None):
            if not await (self._async_lower() if lower else self._async_restore()):
                return

    async def _async_settle(self, limit: float) -> None:
        if self._task is not None and not self._task.done():
            await asyncio.wait({self._task}, timeout=limit)

    async def _async_lower(self) -> bool:
        """Turn the player down. Return False if there is nothing to do."""
        state = self.hass.states.get(self._entity_id)
        volume = _volume(state)
        if (
            not volume
            or state.state in _SILENT_STATES
            or state.attributes.get("is_volume_muted")
            or not state.attributes.get("supported_features", 0) & _FEATURE_VOLUME_SET
        ):
            return False
        target = round(volume * (1 - self._reduction), 2)
        if _close(volume, target):
            return False

        self._original = volume
        self._heard = ""
        self._lowered = target
        self._lowered_seen = False
        self._settled_at = None
        self._unsub_state = async_track_state_change_event(
            self.hass, [self._entity_id], self._on_state_change
        )
        _LOGGER.debug("Lowering %s from %s to %s", self._entity_id, volume, target)
        try:
            await self._async_set_volume(target)
        except Exception as err:  # noqa: BLE001
            # It may have arrived all the same, so it is still undone later.
            _LOGGER.warning("Could not lower %s: %r", self._entity_id, err)
        self._settled_at = asyncio.get_running_loop().time() + _SETTLE_S
        return True

    async def _async_restore(self) -> bool:
        """Turn the player back up. Return False if it has to wait."""
        for pause in (*_RETRY_AFTER_S, None):
            if _volume(self.hass.states.get(self._entity_id)) is None:
                # Switched off or gone: _on_state_change continues from here.
                _LOGGER.debug("Restoring %s once it is back", self._entity_id)
                return False
            volume = self._volume_to_restore()
            if volume is None:
                _LOGGER.debug("%s got a new volume, keeping it", self._entity_id)
                break
            _LOGGER.debug("Restoring %s to %s", self._entity_id, volume)
            try:
                await self._async_set_volume(volume)
                break
            except Exception as err:  # noqa: BLE001
                if pause is None:
                    _LOGGER.error(
                        "Could not set %s back to its volume of %d%%: %r",
                        self._entity_id,
                        round(volume * 100),
                        err,
                    )
                    break
            await asyncio.sleep(pause)
            if self._wanted():
                return True
        self._original = None
        self._unsub_state()
        self._unsub_state = None
        return True

    def _volume_to_restore(self) -> float | None:
        """Return the volume to go back to, or None to keep the present one.

        The volume may have been changed in the meantime, by hand or by the
        very request that was spoken. A level is kept. "A bit louder" was
        worked out from the lowered volume, so the same step is applied to
        the original one.
        """
        original = self._original
        now = _volume(self.hass.states.get(self._entity_id))
        if now is None or _close(now, self._lowered) or _close(now, original):
            return original
        step = now - self._lowered
        level_was_said = str(round(now * 100)) in re.findall(r"\d+", self._heard)
        if abs(step) > _STEP + _TOLERANCE or level_was_said:
            return None
        return round(min(1.0, max(0.0, original + step)), 2)

    @callback
    def _on_state_change(self, event: Any) -> None:
        volume = _volume(event.data.get("new_state"))
        if volume is None or self._original is None:
            return
        settling = (
            not self._lowered_seen
            or self._settled_at is None
            or asyncio.get_running_loop().time() < self._settled_at
        )
        if (
            settling
            and volume != _volume(event.data.get("old_state"))
            and not _close(volume, self._original)
        ):
            # Our own change, as the player rounds it. A player that is
            # polled may report it late.
            self._lowered_seen = True
            self._lowered = volume
        self._update()

    async def _async_set_volume(self, volume: float) -> None:
        async with asyncio.timeout(_CALL_LIMIT_S):
            await self.hass.services.async_call(
                "media_player",
                "volume_set",
                {"entity_id": self._entity_id, "volume_level": volume},
                blocking=True,
            )

    async def _async_on_stop(self, _event: Any) -> None:
        await self.async_release_all()
