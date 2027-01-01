"""The AiDot local paint protocol: colorConfig messages over HA's own AiDot session, confirmed by the light.

`colorConfig` (device action, dp 15134) takes a hex string:
  - color: RRGGBB + "0000" + one byte per position;
  - white: "000000" + Kelvin (4 hex digits) + positions;
  - off:   "0000000000" + positions.
A "head" below is the first 10 hex characters (color, white or off). A lone "ff" would mean "all positions" (the HT4
acknowledges it and ignores it), so "all" is always sent as explicit lists.

Delivery: the light can drop a message now and then. Each message carries a sequence number that the light echoes in
its `devActionResp`; python-aidot only logs those replies (`reveive_data : {...}`, sic, at WARNING), so a logging
handler watches for them. A batch is sent pipelined, then every unconfirmed message is resent (up to RETRIES rounds).
Requests are never logged: their payload carries the device's local password.

Silence: python-aidot's reader can get out of step after one garbled reply ("recv error: Invalid padding bytes"; it
skips the error and never reads another reply, seen 12-04). If SILENT_RESET sends in a row get no reply at all, the
light's connection is reset (python-aidot reconnects), and the Pixels light repaints when it's back.
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

_LOGGER = logging.getLogger(__name__)

PIXELS_BY_MODEL = {"LK.light.A002030": 192, "LK.light.A002019": 256}  # fallback if the cloud has no count
DEFAULT_PIXELS = 192
CHUNK = 48  # positions per message (seen to render reliably)
GAP = 0.02  # seconds between messages
ACK_TIMEOUT = 0.8
RETRIES = 2
OFF = "0000000000"

STATS = {"sent": 0, "acked": 0, "resent": 0, "refused": 0, "unacked": 0, "resets": 0}
SILENT_RESET = 3  # sends in a row with no reply at all -> reset the connection
_SILENT: dict[str, int] = {}
REPLIES_SEEN = [False]  # any reply ever confirmed; if not, after BLIND_AFTER sends, send without waiting
BLIND_AFTER = 30
_PENDING: dict[str, asyncio.Future] = {}
_COUNTS: dict[str, int] = {}
_SEQ = [0]


def rgb_head(hex6: str) -> str:
    return hex6.lower().lstrip("#") + "0000"


def white_head(kelvin: int) -> str:
    return "000000" + f"{int(kelvin):04x}"


class AckWatcher(logging.Handler):
    """Resolves pending sends from python-aidot's reply log lines. Never re-logs anything."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(level=logging.DEBUG)
        self._loop = loop

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if "devActionResp" not in msg or "reveive_data : " not in msg:
                return
            data = ast.literal_eval(msg.split("reveive_data : ", 1)[1])
            fut = _PENDING.get(str(data.get("seq", "")))
            if fut is not None:
                code = (data.get("ack") or {}).get("code")
                self._loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(code))
        except Exception:  # never let a parse problem reach the library's receive loop
            return


def find(hass, entity_id: str):
    """An AiDot light entity -> (the aidot device-manager coordinator, its device coordinator)."""
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None or ent.platform != "aidot":
        raise ServiceValidationError(f"{entity_id} is not an AiDot light")
    for entry in hass.config_entries.async_entries("aidot"):
        manager = getattr(entry, "runtime_data", None)
        devices = getattr(manager, "device_coordinators", None) or {}
        if ent.unique_id in devices:
            return manager, devices[ent.unique_id]
    raise HomeAssistantError(f"{entity_id}: its AiDot device isn't loaded")


async def pixel_count(manager, dc) -> int:
    """Positions from the device's stripAdjustCount in AiDot's cloud record (cached); 0 if the light has none."""
    dev_id = dc.device_id
    if dev_id not in _COUNTS:
        count = None
        try:
            data = await manager.client.async_get_all_device()
            for d in data.get("device_list") or []:
                if d.get("id") == dev_id:
                    count = int((d.get("properties") or {}).get("stripAdjustCount") or 0)
        except Exception as err:  # cloud unreachable: fall back to the model table
            _LOGGER.warning("aidot_pixels: couldn't read the position count from AiDot (%s)", type(err).__name__)
        # Treat 0 the same as None so an incomplete early cloud payload still falls back
        # to PIXELS_BY_MODEL, and avoid pinning 0 in _COUNTS for the rest of the session.
        if not count:
            count = PIXELS_BY_MODEL.get(getattr(dc.info, "model_id", ""), 0)
        if count > 0:
            _COUNTS[dev_id] = count
        return count
    return _COUNTS[dev_id]


def messages(head: str, positions: list[int]) -> list[tuple[str, list[int]]]:
    """(colorConfig `in`, positions) pairs of at most CHUNK positions each."""
    out = []
    for i in range(0, len(positions), CHUNK):
        chunk = positions[i : i + CHUNK]
        body = chunk if chunk != [255] else [255, 255]  # a lone "ff" would read as "all positions"
        out.append((head + "".join(f"{p:02x}" for p in body), chunk))
    return out


def frame_messages(frame: list[str], positions: list[int] | None = None) -> list[tuple[str, list[int]]]:
    """Messages that paint `positions` (default all) of `frame`, grouped by head, biggest group first."""
    groups: dict[str, list[int]] = {}
    for p in range(len(frame)) if positions is None else positions:
        groups.setdefault(frame[p], []).append(p)
    out = []
    for head, idx in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        out.extend(messages(head, idx))
    return out


async def _send_native(dc, msgs: list[tuple[str, list[int]]]) -> set[int]:
    """python-aidot with async_send_device_action (replies matched by seq): pipelined, with resends."""
    pending = list(msgs)
    for attempt in range(RETRIES + 1):
        if not pending:
            return set()
        tasks = []
        for arg, pos in pending:
            tasks.append((arg, pos, asyncio.ensure_future(dc.async_send_device_action("colorConfig", arg, ACK_TIMEOUT))))
            STATS["sent"] += 1
            if attempt:
                STATS["resent"] += 1
            if GAP:
                await asyncio.sleep(GAP)
        nxt = []
        for arg, pos, task in tasks:
            try:
                reply = await task
            except ConnectionError as err:
                raise HomeAssistantError("the light isn't connected locally right now") from err
            except Exception:  # timeout: resend
                nxt.append((arg, pos))
                continue
            if (reply.get("ack") or {}).get("code") == 200:
                STATS["acked"] += 1
            else:
                STATS["refused"] += 1
        pending = nxt
    STATS["unacked"] += len(pending)
    return {p for _, pos in pending for p in pos}


async def send(dc, msgs: list[tuple[str, list[int]]]) -> set[int]:
    """Send pipelined, then resend the unconfirmed. Returns the positions never confirmed."""
    from aidot.models import DeviceActionRequest  # python-aidot, installed with HA's aidot integration

    if hasattr(dc, "async_send_device_action"):  # python-aidot with reply support (PR #15 upstream)
        return await _send_native(dc, msgs)
    blind = not REPLIES_SEEN[0] and STATS["sent"] >= BLIND_AFTER
    if blind and STATS["sent"] == BLIND_AFTER:
        _LOGGER.warning("aidot_pixels: no replies visible from the lights; sending without confirmation")
    loop = asyncio.get_running_loop()
    pending = list(msgs)
    confirmed = 0
    for attempt in range(RETRIES + 1):
        if not pending:
            return set()
        if not dc.connect_and_login or dc.writer is None:
            raise HomeAssistantError("the light isn't connected locally right now")
        batch = []
        for arg, pos in pending:
            _SEQ[0] += 1
            seq = "hp" + str(_SEQ[0]).zfill(7)
            req = DeviceActionRequest.from_params(
                method="devActionReq",
                user_id=dc.user_id,
                device_id=dc.device_id,
                password=dc.password,
                ascNumber=dc.ascNumber,
                attr={},
                seq=seq,
                simpleVersion=dc._simpleVersion,
            ).to_dict()
            req["payload"].pop("attr", None)
            req["payload"]["action"] = "colorConfig"
            req["payload"]["in"] = arg
            fut = loop.create_future()
            _PENDING[seq] = fut
            dc.writer.write(dc.get_send_packet(json.dumps(req).encode(), 1))
            await dc.writer.drain()
            STATS["sent"] += 1
            if attempt:
                STATS["resent"] += 1
            batch.append((seq, arg, pos, fut))
            if GAP:
                await asyncio.sleep(GAP)
        if blind:  # replies can't be seen (e.g. python-aidot logs them below WARNING): don't wait or resend
            for seq, *_ in batch:
                _PENDING.pop(seq, None)
            return set()
        await asyncio.wait([b[3] for b in batch], timeout=ACK_TIMEOUT)
        pending = []
        for seq, arg, pos, fut in batch:
            _PENDING.pop(seq, None)
            if not fut.done():
                pending.append((arg, pos))
            elif fut.result() == 200:
                STATS["acked"] += 1
                REPLIES_SEEN[0] = True
                confirmed += 1
            else:
                confirmed += 1
                STATS["refused"] += 1
                _LOGGER.warning("aidot_pixels: the light refused a paint (code %s)", fut.result())
    STATS["unacked"] += len(pending)
    if pending:
        _LOGGER.warning("aidot_pixels: %d message(s) never confirmed by the light", len(pending))
    dev = dc.device_id
    if msgs and confirmed == 0 and REPLIES_SEEN[0]:
        _SILENT[dev] = _SILENT.get(dev, 0) + 1
        if _SILENT[dev] >= SILENT_RESET:
            _SILENT[dev] = 0
            STATS["resets"] += 1
            _LOGGER.warning("aidot_pixels: no replies from the light; resetting its connection (python-aidot reconnects)")
            await dc.reset()
    else:
        _SILENT[dev] = 0
    return {p for _, pos in pending for p in pos}
