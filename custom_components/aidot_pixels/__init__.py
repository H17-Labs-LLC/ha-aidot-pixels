"""AiDot Pixels: per-bulb control of AiDot (Linkind) RGBIC lights from Home Assistant, locally.

Home Assistant's built-in `aidot` integration does on/off, color, white and AiDot's cloud effects. The AiDot app can
also paint single bulbs, with the device action `colorConfig` over the light's local TCP link (see protocol.py). This
integration:
  - adds a light entity per RGBIC string, "<name> Pixels" (light.py): on/off, color, white, brightness and our own
    effects, with every bulb's intended color kept and kept true on the light;
  - offers the services aidot_pixels.paint, aidot_pixels.set_frame and aidot_pixels.stats.
It borrows the local session HA's `aidot` integration already holds (a light listens to one session at a time), so it
needs no login of its own. Add it from Settings > Devices & services (or `aidot_pixels:` in configuration.yaml).

Positions per light come from the device's `stripAdjustCount` in AiDot's cloud record:
  - Linkind HT4 66 ft (LK.light.A002019): 256 positions, one bulb each;
  - Linkind HT4 99 ft (LK.light.A002030): 192 positions, each lighting two bulbs (n and n+192).
"""
from __future__ import annotations

import logging
import re

import voluptuous as vol

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
import homeassistant.helpers.config_validation as cv

from . import protocol as P

DOMAIN = "aidot_pixels"
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)
_LOGGER = logging.getLogger(__name__)


def _pixel_list(value) -> list[int]:
    """[0, 2, 4] or "0-47, 60, 62-70" -> sorted unique ints."""
    if isinstance(value, int):
        return [value]
    if isinstance(value, str):
        out: list[int] = []
        for part in re.split(r"[,\s]+", value.strip().strip("[]")):
            if not part:
                continue
            m = re.fullmatch(r"(\d+)-(\d+)", part)
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                out.extend(range(min(a, b), max(a, b) + 1))
            elif part.isdigit():
                out.append(int(part))
            else:
                raise vol.Invalid(f"bad pixel range: {part}")
        return sorted(set(out))
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            out.extend(_pixel_list(v))
        return sorted(set(out))
    raise vol.Invalid("pixels must be a list or a string like '0-47, 60'")


def _hex_color(value) -> str:
    """'#ff8800', 'ff8800' or [255, 136, 0] -> 'ff8800'."""
    if isinstance(value, str):
        s = value.strip().lstrip("#").lower()
        if re.fullmatch(r"[0-9a-f]{6}", s):
            return s
    elif isinstance(value, (list, tuple)) and len(value) == 3:
        return "".join(f"{max(0, min(255, int(c))):02x}" for c in value)
    raise vol.Invalid(f"bad color: {value!r}")


PAINT_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Optional("pixels"): _pixel_list,
        vol.Optional("rgb_color"): _hex_color,
        vol.Optional("color_temp_kelvin"): vol.All(vol.Coerce(int), vol.Range(min=1800, max=6500)),
        vol.Optional("off", default=False): cv.boolean,
    }
)
FRAME_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("colors"): vol.All(cv.ensure_list, [_hex_color]),
        vol.Optional("repeat", default=True): cv.boolean,
        vol.Optional("offset", default=0): vol.Coerce(int),
        vol.Optional("delay_ms"): vol.Coerce(int),  # accepted for compatibility; pacing is automatic now
    }
)


def _head(rgb: str | None, kelvin: int | None, off: bool) -> str:
    if off:
        return P.OFF
    if kelvin:
        return P.white_head(kelvin)
    if rgb:
        return P.rgb_head(rgb)
    raise ServiceValidationError("give rgb_color, color_temp_kelvin or off: true")


def _target(hass: HomeAssistant, entity_id: str):
    """An AiDot light or its Pixels light -> (our PixelLight or None, manager, device coordinator)."""
    reg = er.async_get(hass)
    ent = reg.async_get(entity_id)
    if ent is not None and ent.platform == DOMAIN:
        dev_id = ent.unique_id.removesuffix("_pixels")
        aidot_id = reg.async_get_entity_id("light", "aidot", dev_id)
        if aidot_id is None:
            raise ServiceValidationError(f"{entity_id}: its AiDot light is gone")
        entity_id = aidot_id
    manager, coord = P.find(hass, entity_id)
    return hass.data[DOMAIN]["lights"].get(coord.device_client.device_id), manager, coord


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data[DOMAIN] = {"lights": {}}
    logging.getLogger("aidot.device_client").addHandler(P.AckWatcher(hass.loop))
    if logging.getLogger("aidot.device_client").getEffectiveLevel() > logging.WARNING:
        _LOGGER.warning("aidot_pixels: aidot.device_client logs above WARNING, so deliveries can't be confirmed")

    async def paint(call: ServiceCall) -> None:
        light, manager, coord = _target(hass, call.data["entity_id"])
        n = await P.pixel_count(manager, coord.device_client)
        head = _head(call.data.get("rgb_color"), call.data.get("color_temp_kelvin"), call.data["off"])
        pixels = call.data.get("pixels")
        pixels = list(range(n)) if pixels is None else pixels
        bad = [p for p in pixels if p < 0 or p >= n]
        if bad:
            raise ServiceValidationError(f"pixels must be 0-{n - 1}; got {bad[:5]}")
        if light is not None:
            await light.async_paint(pixels, head)
        else:
            await P.send(coord.device_client, P.messages(head, pixels))

    async def set_frame(call: ServiceCall) -> None:
        light, manager, coord = _target(hass, call.data["entity_id"])
        n = await P.pixel_count(manager, coord.device_client)
        colors = [P.rgb_head(c) for c in call.data["colors"]]
        offset = call.data["offset"]
        if call.data["repeat"]:
            frame = [colors[(i - offset) % len(colors)] for i in range(n)]
        else:
            frame = [None] * n
            for i, c in enumerate(colors):
                if 0 <= i + offset < n:
                    frame[i + offset] = c
        if light is not None:
            await light.async_set_frame(frame)
        else:
            positions = [p for p in range(n) if frame[p] is not None]
            await P.send(coord.device_client, P.frame_messages(frame, positions))

    async def stats(call: ServiceCall) -> ServiceResponse:
        out = dict(P.STATS)
        if call.data.get("entity_id"):
            _, manager, coord = _target(hass, call.data["entity_id"])
            out["positions"] = await P.pixel_count(manager, coord.device_client)
        return out

    hass.services.async_register(DOMAIN, "paint", paint, schema=PAINT_SCHEMA)
    hass.services.async_register(DOMAIN, "set_frame", set_frame, schema=FRAME_SCHEMA)
    hass.services.async_register(
        DOMAIN, "stats", stats, schema=vol.Schema({vol.Optional("entity_id"): cv.entity_id}),
        supports_response=SupportsResponse.ONLY,
    )
    if DOMAIN in config and not hass.config_entries.async_entries(DOMAIN):
        hass.async_create_task(
            hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_IMPORT}, data={})
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.LIGHT])
    return True


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device_entry) -> bool:
    """Allow removing leftovers: devices that aren't a live Pixels light (e.g. a string removed from AiDot)."""
    ours = {i[1] for i in device_entry.identifiers if i[0] == DOMAIN}
    return not (ours & set(hass.data[DOMAIN]["lights"]))


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    for light in list(hass.data[DOMAIN]["lights"].values()):
        light.stop()
    hass.data[DOMAIN]["lights"].clear()
    return await hass.config_entries.async_unload_platforms(entry, [Platform.LIGHT])
