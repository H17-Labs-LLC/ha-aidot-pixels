"""A per-bulb light entity for each AiDot RGBIC string ("<name> Pixels"), with our own effects.

The entity keeps the intended head (color, white or off) of every position: "the color it is should be the color it
is". Every change is sent as a diff (only positions that changed) and confirmed by the light. The whole frame is sent
again when the light reconnects or is turned back on, and every REASSERT_S seconds while a pattern is showing.
Animations run here, inside Home Assistant.

If something else takes over the light (the AiDot app, the regular AiDot entity, Matter: anything that changes the
light's reported RGBW, white or effect), this entity stops its animation, shows no effect, and doesn't fight back
until it's told to paint again. Our own paints don't change those reported values, so they can't trigger it.
"""
from __future__ import annotations

import asyncio
import colorsys
import logging
import random
import time
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from datetime import timedelta

from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity

from . import protocol as P

_LOGGER = logging.getLogger(__name__)
DOMAIN = "aidot_pixels"
REASSERT_S = 300
WARM = P.white_head(2700)
RED, GREEN, WHITE, BLUE = P.rgb_head("ff0000"), P.rgb_head("00ff00"), P.rgb_head("ffffff"), P.rgb_head("0000ff")
GOLD, ORANGE, PURPLE = P.rgb_head("ffb000"), P.rgb_head("ff5000"), P.rgb_head("aa00ff")


def _hsv(h: float) -> str:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, 1, 1)
    return P.rgb_head("%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255)))


def _pattern(colors: list[str], offset: int = 0):
    return lambda n, step, st: [colors[(i - offset - step) % len(colors)] for i in range(n)]


def _rainbow(n, step, st, bands=16):
    width = max(1, n // bands)
    return [_hsv(((i + step) // width) / bands * 0.999) for i in range(n)]


def _twinkle(n, step, st):
    frame = [WARM] * n
    for p in random.sample(range(n), max(1, n // 16)):
        frame[p] = WHITE
    return frame


def _comet(n, step, st):
    frame = [P.OFF] * n
    head = step % (n + 6)
    for k, col in enumerate((WHITE, GOLD, ORANGE, P.rgb_head("801000"))):
        if 0 <= head - k < n:
            frame[head - k] = col
    return frame


# name -> (seconds per step, or None for a static pattern; frame function(n, step, state))
EFFECTS: dict[str, tuple[float | None, Any]] = {
    "Candy cane": (None, _pattern([RED, RED, WHITE, WHITE])),
    "Candy cane chase": (0.4, _pattern([RED, RED, WHITE, WHITE])),
    "Red and green": (None, _pattern([RED, GREEN])),
    "Red and green chase": (0.5, _pattern([RED] * 4 + [GREEN] * 4)),
    "Classic Christmas": (None, _pattern([RED, GREEN, BLUE, ORANGE, PURPLE])),
    "Warm twinkle": (0.6, _twinkle),
    "Rainbow": (None, _rainbow),
    "Rainbow wave": (0.25, _rainbow),
    "Comet": (0.12, _comet),
}


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities) -> None:
    async def add_when_ready() -> None:
        # Track device IDs that already have a *_pixels entity in the registry
        # so we don't exit the retry loop early while one of them is still connecting.
        known_ids = {
            e.unique_id.removesuffix("_pixels")
            for e in er.async_get(hass).entities.values()
            if e.platform == DOMAIN and e.unique_id.endswith("_pixels")
        }
        ents = []
        ready = []
        for attempt in range(120):  # the aidot entry may still be loading
            ents = [e for e in er.async_get(hass).entities.values() if e.platform == "aidot" and e.domain == "light"]
            ready = []
            for e in ents:
                try:
                    manager, coord = P.find(hass, e.entity_id)
                except Exception:
                    continue
                ready.append((e, manager, coord))
            if ents and len(ready) == len(ents):
                break
            # Only break early after 30s if every previously known *_pixels device is ready;
            # otherwise large setups (e.g. 25+ standard bulbs) can exit before the RGBIC string loads.
            ready_ids = {c.device_client.device_id for _, _, c in ready}
            if ready and attempt >= 6 and known_ids.issubset(ready_ids):
                break
            await asyncio.sleep(5)

        # Fetch stripAdjustCount once for the whole account instead of calling
        # async_get_all_device() per bulb when a non-strip bulb returns 0.
        cloud_counts: dict[str, int] = {}
        if ready:
            try:
                data = await ready[0][1].client.async_get_all_device()
                for d in data.get("device_list") or []:
                    did = d.get("id")
                    if did:
                        cloud_counts[did] = int((d.get("properties") or {}).get("stripAdjustCount") or 0)
            except Exception as err:
                _LOGGER.warning("aidot_pixels: cloud list fetch failed (%s)", type(err).__name__)

        new = []
        for e, manager, coord in ready:
            dev_id = coord.device_client.device_id
            model_id = getattr(coord.device_client.info, "model_id", "")
            n = cloud_counts.get(dev_id) or P.PIXELS_BY_MODEL.get(model_id, 0)
            # Fall back to DEFAULT_PIXELS for already-registered *_pixels entities
            # so a transient missing cloud property doesn't orphan the entity on restart.
            if n <= 0 and dev_id in known_ids:
                n = P.DEFAULT_PIXELS
            if n > 0:
                P._COUNTS[dev_id] = n
                light = PixelLight(coord, n)
                hass.data[DOMAIN]["lights"][dev_id] = light
                new.append(light)
        _LOGGER.info("aidot_pixels: %d pixel light(s)", len(new))
        async_add_entities(new)

    entry.async_create_background_task(hass, add_when_ready(), "aidot_pixels setup")

class PixelLight(RestoreEntity, LightEntity):
    _attr_has_entity_name = True
    _attr_name = None  # the light is its device's main feature: "<string name> Pixels"
    _attr_should_poll = False
    _attr_supported_color_modes = {ColorMode.RGB, ColorMode.COLOR_TEMP}
    _attr_supported_features = LightEntityFeature.EFFECT
    _attr_effect_list = list(EFFECTS)
    _attr_min_color_temp_kelvin = 1800
    _attr_max_color_temp_kelvin = 6500

    def __init__(self, coord, n: int) -> None:
        self._coord = coord
        self._dc = coord.device_client
        self._n = n
        self._attr_unique_id = f"{self._dc.device_id}_pixels"
        # Our own device per string (HA keeps devices per integration entry, so we can't join AiDot's).
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._dc.device_id)},
            name=f"{self._dc.info.name} Pixels",
            manufacturer="AiDot Pixels",
            model=f"{self._dc.info.model_id} ({n} positions)",
        )
        self._frame: list[str] = [WARM] * n
        self._shown: list[str | None] = [None] * n  # what we believe the light shows (None = unknown)
        self._lock = asyncio.Lock()
        self._anim: asyncio.Task | None = None
        self._step = 0
        self._external = False
        self._last_seen = None
        self._was_online = True
        self._last_full = 0.0
        self._settle_until = time.monotonic() + 15  # ignore the light's first reports after startup
        self._attr_is_on = False
        self._attr_effect = None
        self._attr_color_mode = ColorMode.COLOR_TEMP
        self._attr_color_temp_kelvin = 2700
        self._attr_rgb_color = None
        self._attr_brightness = None

    # ---- HA lifecycle -------------------------------------------------------------------------------------------
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._coord.async_add_listener(self._on_device_update))
        # The regular AiDot light entity: HA commands to it (UI, automations, scenes) update only its state, not the
        # light's reports, so watch it too.
        aidot_entity = er.async_get(self.hass).async_get_entity_id("light", "aidot", self._dc.device_id)
        if aidot_entity:
            self.async_on_remove(
                async_track_state_change_event(self.hass, [aidot_entity], self._on_aidot_entity_change)
            )
        st = self._coord.data
        self._last_seen = (st.rgbw, st.cct, st.effect)
        self._attr_brightness = st.dimming
        last = await self.async_get_last_state()
        extra = await self.async_get_last_extra_data()
        saved = (extra.as_dict().get("frame") if extra else None) or []
        if last is not None and last.state == "on" and st.on:
            effect = last.attributes.get(ATTR_EFFECT)
            if effect in EFFECTS:
                self._set_effect_frame(effect)
            elif len(saved) == self._n and all(isinstance(h, str) and len(h) == 10 for h in saved):
                self._frame = list(saved)  # a custom painting comes back exactly
            elif last.attributes.get(ATTR_RGB_COLOR):
                self._set_solid(P.rgb_head("%02x%02x%02x" % tuple(last.attributes[ATTR_RGB_COLOR])))
            elif last.attributes.get(ATTR_COLOR_TEMP_KELVIN):
                self._set_solid(P.white_head(last.attributes[ATTR_COLOR_TEMP_KELVIN]))
            self._attr_is_on = True
            self.hass.async_create_background_task(self._resume(), "aidot_pixels resume")
        self.async_on_remove(self._stop_anim)
        self.async_on_remove(async_track_time_interval(self.hass, self._reassert, timedelta(seconds=REASSERT_S)))
        self.async_on_remove(async_track_time_interval(self.hass, self._watchdog, timedelta(seconds=60)))

    @callback
    def _watchdog(self, _now=None) -> None:
        """If HA's aidot entry was reloaded, our coordinator is stale: reload AiDot Pixels to pick up the new one."""
        current = None
        for entry in self.hass.config_entries.async_entries("aidot"):
            devices = getattr(getattr(entry, "runtime_data", None), "device_coordinators", None) or {}
            current = devices.get(self._dc.device_id) or current
        if current is not self._coord and self.platform and self.platform.config_entry:
            _LOGGER.info("aidot_pixels: the AiDot integration was reloaded; reloading AiDot Pixels")
            self.hass.config_entries.async_schedule_reload(self.platform.config_entry.entry_id)

    async def _reassert(self, _now=None) -> None:
        """Static patterns: send the whole frame again now and then (animations do it in their own loop)."""
        if self._attr_is_on and not self._external and self.available and (self._anim is None or self._anim.done()):
            try:
                async with self._lock:
                    await self._push(full=True)
            except Exception as err:
                _LOGGER.debug("aidot_pixels: reassert skipped (%s)", err)

    @callback
    def _on_aidot_entity_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if old is None or new is None or new.state != "on" or not self._attr_is_on:
            return
        keys = ("rgbw_color", "rgb_color", "color_temp_kelvin", "effect", "color_mode")
        if old.state == "on" and any(old.attributes.get(k) != new.attributes.get(k) for k in keys):
            if time.monotonic() > self._settle_until:
                self._take_over_elsewhere()
                self.async_write_ha_state()

    @callback
    def _take_over_elsewhere(self) -> None:
        """Something else set a color, white or effect: step aside until told to paint again."""
        _LOGGER.info("aidot_pixels: %s was changed elsewhere; stopping", self.entity_id)
        self._external = True
        self._stop_anim()
        self._attr_effect = None
        self._shown = [None] * self._n

    async def _resume(self) -> None:
        await asyncio.sleep(3)
        async with self._lock:
            await self._push(full=True)
        self._start_anim_if_needed()

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return RestoredExtraData({"frame": list(self._frame)})

    @property
    def available(self) -> bool:
        return bool(self._coord.data.online and self._dc.connect_and_login)

    @callback
    def _on_device_update(self) -> None:
        st = self._coord.data
        seen = (st.rgbw, st.cct, st.effect)
        online = bool(st.online and self._dc.connect_and_login)
        if online and not self._was_online:
            self._settle_until = time.monotonic() + 10  # a reconnect re-reports state; don't read it as a takeover
        settled = time.monotonic() > self._settle_until
        if settled and self._last_seen is not None and seen != self._last_seen and self._attr_is_on:
            self._take_over_elsewhere()
        self._last_seen = seen
        if not st.on and self._attr_is_on:
            self._attr_is_on = False
            self._stop_anim()
        elif st.on and not self._attr_is_on and not self._external:
            self._attr_is_on = True
            self.hass.async_create_background_task(self._resume(), "aidot_pixels on")
        if online and not self._was_online and self._attr_is_on and not self._external:
            self._shown = [None] * self._n
            self.hass.async_create_background_task(self._resume(), "aidot_pixels reconnect")
        self._was_online = online
        self._attr_brightness = st.dimming
        self.async_write_ha_state()

    # ---- commands ----------------------------------------------------------------------------------------------
    async def async_turn_on(self, **kwargs: Any) -> None:
        self._external = False
        if not self._coord.data.on:
            await self._dc.async_turn_on()
            self._shown = [None] * self._n
        if ATTR_BRIGHTNESS in kwargs:
            await self._dc.async_set_brightness(kwargs[ATTR_BRIGHTNESS])
            self._attr_brightness = kwargs[ATTR_BRIGHTNESS]
        if ATTR_EFFECT in kwargs and kwargs[ATTR_EFFECT] in EFFECTS:
            self._stop_anim()
            self._set_effect_frame(kwargs[ATTR_EFFECT])
        elif ATTR_RGB_COLOR in kwargs:
            self._stop_anim()
            self._set_solid(P.rgb_head("%02x%02x%02x" % tuple(kwargs[ATTR_RGB_COLOR])))
            self._attr_rgb_color = tuple(kwargs[ATTR_RGB_COLOR])
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            self._stop_anim()
            self._set_solid(P.white_head(kwargs[ATTR_COLOR_TEMP_KELVIN]))
            self._attr_color_temp_kelvin = kwargs[ATTR_COLOR_TEMP_KELVIN]
        self._attr_is_on = True
        async with self._lock:
            await self._push(full=self._shown.count(None) == self._n)
        self._start_anim_if_needed()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._stop_anim()
        await self._dc.async_turn_off()
        self._attr_is_on = False
        self._shown = [None] * self._n
        self.async_write_ha_state()

    async def async_paint(self, positions: list[int], head: str) -> None:
        """The paint service: change some positions; any animation stops."""
        self._stop_anim()
        self._external = False
        self._attr_effect = None
        for p in positions:
            self._frame[p] = head
        if not self._coord.data.on:
            await self._dc.async_turn_on()
        self._attr_is_on = True
        async with self._lock:
            await self._push()
        self.async_write_ha_state()

    async def async_set_frame(self, frame: list[str | None]) -> None:
        self._stop_anim()
        self._external = False
        self._attr_effect = None
        for p, head in enumerate(frame):
            if head is not None:
                self._frame[p] = head
        if not self._coord.data.on:
            await self._dc.async_turn_on()
        self._attr_is_on = True
        async with self._lock:
            await self._push()
        self.async_write_ha_state()

    # ---- frame model -------------------------------------------------------------------------------------------
    def _set_solid(self, head: str) -> None:
        self._attr_effect = None
        self._frame = [head] * self._n
        if head.startswith("000000"):
            self._attr_color_mode = ColorMode.COLOR_TEMP
        else:
            self._attr_color_mode = ColorMode.RGB

    def _set_effect_frame(self, effect: str) -> None:
        self._attr_effect = effect
        self._step = 0
        _, fn = EFFECTS[effect]
        self._frame = fn(self._n, 0, None)
        self._attr_color_mode = ColorMode.RGB
        first = next((h for h in self._frame if not h.startswith("000000")), RED)
        self._attr_rgb_color = (int(first[0:2], 16), int(first[2:4], 16), int(first[4:6], 16))

    async def _push(self, full: bool = False) -> None:
        """Send what differs between the intended frame and what the light shows (everything when full)."""
        if full or time.monotonic() - self._last_full > REASSERT_S:
            changed = list(range(self._n))
            self._last_full = time.monotonic()
        else:
            changed = [p for p in range(self._n) if self._shown[p] != self._frame[p]]
        if not changed:
            return
        failed = await P.send(self._dc, P.frame_messages(self._frame, changed))
        for p in changed:
            self._shown[p] = None if p in failed else self._frame[p]

    # ---- animation ---------------------------------------------------------------------------------------------
    def _start_anim_if_needed(self) -> None:
        effect = self._attr_effect
        if effect in EFFECTS and EFFECTS[effect][0] and (self._anim is None or self._anim.done()):
            self._anim = self.hass.async_create_background_task(self._run(effect), f"aidot_pixels {effect}")

    @callback
    def stop(self) -> None:
        self._stop_anim()

    @callback
    def _stop_anim(self) -> None:
        if self._anim is not None and not self._anim.done():
            self._anim.cancel()
        self._anim = None

    async def _run(self, effect: str) -> None:
        interval, fn = EFFECTS[effect]
        try:
            while self._attr_is_on and self._attr_effect == effect and not self._external:
                t0 = time.monotonic()
                self._step += 1
                self._frame = fn(self._n, self._step, None)
                try:
                    async with self._lock:
                        await self._push()
                except Exception as err:  # disconnected: wait and keep going; a reconnect repaints everything
                    _LOGGER.debug("aidot_pixels: frame not sent (%s)", err)
                    await asyncio.sleep(2)
                await asyncio.sleep(max(0.0, interval - (time.monotonic() - t0)))
        except asyncio.CancelledError:
            pass
