# How AiDot RGBIC lights are controlled (developer notes)

What we learned on 2026-12-04 getting per-bulb control of Linkind HT4 smart string lights from Home Assistant. These
notes come from:
- python-aidot 0.3.59, the library behind Home Assistant's built-in `aidot` integration;
- reading the AiDot Android app (static reading, for interoperability with lights we own);
- tests on two Linkind HT4 strings.

The AiDot app (`com.iotsolution.aidot`) is a thin Android shell around a React bundle. The device logic below is from
that bundle. The native TCP and BLE code wasn't read.

## Three ways in

| Path | What it can do | Notes |
|---|---|---|
| Matter (local) | on/off, one color, white, brightness | The whole string is one Extended Color Light. No zones, no effects. |
| AiDot cloud | 91 preset effects; custom Lua effect programs | Programs run on the controller; on the HT4 they address the 8 zones only. |
| AiDot local TCP | per-position color, white and off (`colorConfig`) | What `aidot_pixels` uses, over Home Assistant's own session. |

## The local link

- TCP port 10000. Each message is an 8-byte header (`0x1EED`, message type, body length) and an AES-ECB-encrypted
  JSON body.
  - The device's AES key and local password come with the device record from AiDot's cloud.
  - python-aidot handles the login, encryption and framing (`DeviceClient`).
- python-aidot sends `setDevAttrReq` / `getDevAttrReq` with `payload.attr` (on/off, RGBW, CCT, dimming).
- The app also sends **`devActionReq`**: the same envelope, with `payload.action` and `payload.in` instead of
  `payload.attr`:

  ```json
  {"method": "devActionReq", "service": "device", "seq": "...", "tst": 0,
   "payload": {"devId": "...", "parentId": "...", "userId": "...", "password": "...",
               "action": "colorConfig", "in": "<hex string>", "channel": "tcp", "ascNumber": 0}}
  ```

  The light replies `devActionResp`, echoing `seq`, with `ack.code` 200 (accepted) or -1 (refused).
- **A light listens to one local session at a time.** A second client can log in and even get 200s, but nothing it
  sends shows while Home Assistant's `aidot` integration holds the session. So `aidot_pixels` borrows HA's session.
- python-aidot logs every received message at WARNING (`reveive_data : {...}`, sic). That's the only place replies
  surface, so `aidot_pixels` watches that log line to confirm deliveries.

## `colorConfig`: paint positions (action, dp 15134)

`in` is a hex string:

| Kind | Format | Example |
|---|---|---|
| Color | `RRGGBB` + `0000` + one byte per position | red on 0, 2, 4: `ff00000000000204` |
| White | `000000` + Kelvin as 4 hex digits + positions | 2700 K on 7: `0000000a8c07` |
| Off | `0000000000` + positions | |
| All (app only) | head + `ff` instead of a position list | acknowledged but ignored on the HT4; list positions instead |

Measured on the HT4 strings:

- **Position count = the device's `stripAdjustCount`** (in the cloud device record's `properties`). Positions at or
  above it are refused (-1), and so is any list containing one.
- The 66 ft (`LK.light.A002019`) has 256 positions, one per bulb.
- The 99 ft (`LK.light.A002030`) has 192 positions for 384 bulbs: **position p lights bulb p and bulb p+192**.
  - The string's plug has only 2 pins (+ and −). The data rides on the power wires, and each bulb answers to an
    address set at the factory. The 99 ft's second half carries the same addresses, so nothing in software can split
    the halves.
  - Writing `stripAdjustCount 384` is acknowledged but changes nothing.
- Lists of up to 48 positions render reliably. `aidot_pixels` sends at most 48 per message.
- Delivery: in a fast stream, some messages aren't confirmed in time. In one run of ~1,500 messages, 8 were resent
  (0.5%) and none were lost; pipelined bursts see more resends. `aidot_pixels` sends each batch pipelined, matches
  the replies by `seq`, and resends what wasn't confirmed (two rounds at most).
- **python-aidot reader bug (0.3.59):** after one garbled reply (`recv error: Invalid padding bytes`), its receive
  loop skips the error and continues out of step with the stream, so it never reads another reply until the
  connection is reset. Status updates stop too. `aidot_pixels` resets the connection after three silent sends in a
  row. (That recovery path hasn't been triggered in testing yet.)
- A paint replaces any running effect and stays until something else is sent.

## Effects through the cloud (python-aidot's `AidotClient`)

- `async_get_all_effects(device)` lists presets, favorites and DIY effects (`primitiveEffectId` like `p_1973`).
- `GET /devices/{id}/v3.0/effectModeParams?primitiveEffectIds=...` returns the effect:
  - `script` (Lua source), `frameDuration` (ms), `rule`, `effectHash`;
  - `params`: `paramType` 1 is a number (min/max), 3 a color `[r,g,b]`, 4 a palette `[[pos 0-255, r, g, b], ...]`.
- Running one: `POST /devices/execute/diffCommand` with
  `[{"devId": ..., "effectUniqueID": "p_...", "action": "runLScript", "in": [{"sessionId": <random int31>}]}]`.
  python-aidot sends no `params`; the line is there, commented out.
- **Your own program:** put `"script": "<Lua>"` and `"scriptLength": n` in `in[0]`, with any valid preset's
  `effectUniqueID`, and the controller runs your script.
  - The cloud doesn't check `effectHash`.
  - `"effectUniqueID": -1` inside `in[0]` gets HTTP 500.
  - On the HT4, `onRender`'s `index` runs 0-7 (the 8 zones), even with `pixelCount` passed.

### The Lua effect API (as AiDot's own effects use it)

- Callbacks: `onInit(ctx)`, `onParamChanged(ctx)`, `onFrame(ctx)`, `onRender(ctx, index)` (returns a color).
- Context: `ctx.pixelCount`, `ctx.width`, `ctx.height`, `ctx.Time(cycle_ms)` (0..1), `ctx.getCpt(key)` (a palette;
  `.getColor(pos)`), `ctx.getColor(key)`, `ctx.getNumber(key)`.
- Helpers: `Color.RGB(r, g, b)`, `Color.HSV(h, s, v)`, `WaveForm.Wave(t)`, `WaveForm.Triangle(t)`, `math.*`,
  `os.date("*t")`, Lua 5.4 integer operators.

```lua
-- three colors across the 8 zones of an HT4
function onRender(ctx, index)
  if index < 3 then return Color.RGB(0, 0, 255) elseif index < 6 then return Color.RGB(0, 255, 0) end
  return Color.RGB(160, 0, 255)
end
```

## Other things in the app (read, not tested)

- `colorSync` (attribute, dp 418): a whole-strip snapshot. In the app's generic helper it's `01` + count (2 bytes) +
  `RRGGBB0000` per position; the HT4 family uses a "V3" variant not decoded here. If decoded, one message per frame
  would allow faster animations.
- The app's HT4 paint screen has "Pixel Mode" and "Step Mode" ("Controls in groups of 8 LEDs") and draws
  `stripAdjustCount` dots (default 256 for this family).
- Local `runLScript` with raw Lua:
  `in: [{"sessionId", "effectUniqueID": -1, "script", "scriptLength", "frameDuration": 24, "params": {}}]`. Normal
  effects are compiled to Lua 5.4 bytecode on the phone and sent in chunks. Whether the local route renders more than
  the 8 zones is untested.
- `startSCR` streams per-pixel frames for the app's "splicing" and AI effects (`pixelCount` up to 800).
- `lightScriptFlags` (hex bytes) holds:
  - version (bytes 0-1);
  - code size (512 x byte 2) and MQTT packet size (512 x byte 3);
  - protocol version (byte 4);
  - `supportLocalLScript` (bit 4 of byte 10).
