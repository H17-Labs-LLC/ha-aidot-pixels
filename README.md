# AiDot Pixels: per-bulb control of AiDot / Linkind RGBIC lights in Home Assistant

<p align="center">
  <img src="https://github.com/H17-Labs-LLC/ha-aidot-pixels/releases/download/v0.2.1/demo.gif" width="240"
       alt="Red, green and blue bands running along a coiled Linkind 66 ft string, driven from Home Assistant">
  <br><sub>A Linkind HT4 66 ft string, still coiled, running a red/green/blue band test from Home Assistant (<a href="https://github.com/H17-Labs-LLC/ha-aidot-pixels/releases/download/v0.2.1/demo.mp4">MP4</a>).</sub>
</p>

Control every bulb of AiDot and Linkind RGBIC string lights from Home Assistant, locally: any color or white on any
bulb, Christmas patterns and animations, and your own designs.

In other words: **per-pixel, individually addressable LED control (like WLED) for AiDot / Linkind smart Christmas
string lights**, including the Linkind HT4 66 ft, which has 256 individually controllable bulbs.
It's a budget route to per-pixel Christmas lights: a stock smart string plus this free add-on, instead of
dedicated (and much pricier) pixel-light products. For scale, on Amazon in December 2026: the Linkind 66 ft (256
individually addressable bulbs) was $39.99, and the 99 ft $69.99.

The AiDot app can already paint individual bulbs, but Home Assistant's built-in AiDot integration can't, and over
Matter the whole string is a single light. This add-on uses the same local command the AiDot app uses, through the
connection Home Assistant's AiDot integration already has. It needs no extra login and no hardware changes.

## Tested lights

| Light | Positions | Per bulb? |
|---|---|---|
| Linkind Smart String Lights **66 ft** (HT4, AiDot model `LK.light.A002019`) | 256 | **Yes: every bulb is individually addressable** |
| Linkind Smart String Lights **99 ft** (HT4, `LK.light.A002030`, controller LKHT4S01) | 192 | **No: each position lights two bulbs**, bulb n and bulb n+192. The second half repeats the first. |

**Buying tip:** for true per-bulb control, get the 66 ft. Use two for more length.

The 99 ft's doubling is built into the bulbs, not the controller. Its plug carries only power, the data rides on it,
and each bulb answers to an address set at the factory. The 99 ft has addresses 0-191 twice, so no app, add-on or
firmware can split the halves. AiDot's own app also offers 192 positions for it.

Other AiDot RGBIC lights will probably work: the add-on reads each light's position count from AiDot. Please open an
issue with your model and what you see.

## What you get

- **A "Pixels" light for each string,** for example `light.smart_string_lights_ht4_66ft_2_pixels`, named
  "Smart String Lights HT4-66ft_2 Pixels". It works like any light:
  - on/off, color, white and brightness;
  - an effect list with our own patterns, running inside Home Assistant.

  | Static | Moving |
  |---|---|
  | Candy cane, Red and green, Classic Christmas, Rainbow | Candy cane chase, Red and green chase, Warm twinkle, Rainbow wave, Comet |

  Use it from the dashboard, scenes, automations, schedules and voice, like any other light.
- **Actions for your own designs:** `aidot_pixels.paint` (chosen bulbs), `aidot_pixels.set_frame` (a pattern along the
  string) and `aidot_pixels.stats`.

## Requirements

- Home Assistant 2026.11 or newer.
- The light added in the AiDot app.
- Home Assistant's built-in [AiDot integration](https://www.home-assistant.io/integrations/aidot/) set up with your
  AiDot account.
- The light and Home Assistant on the same local network.

Adding the light to Home Assistant over Matter as well is optional. If you do, add it in the AiDot app first, then
use the AiDot app's "Matter QR Code" page.

## Install

1. **HACS:** add `https://github.com/H17-Labs-LLC/ha-aidot-pixels` as a custom repository (type: Integration), install
   "AiDot Pixels", and restart Home Assistant. **Manual:** copy `custom_components/aidot_pixels/` into your
   `config/custom_components/` and restart.
2. **Settings → Devices & services → Add integration → AiDot Pixels.** There's nothing to fill in; it finds your
   strings. Adding `aidot_pixels:` to `configuration.yaml` does the same.

## Use

```yaml
# An effect on the Pixels light
action: light.turn_on
target:
  entity_id: light.smart_string_lights_ht4_66ft_2_pixels
data:
  effect: Candy cane chase
```

```yaml
# Some bulbs red (positions start at 0); takes the AiDot light or its Pixels light
action: aidot_pixels.paint
data:
  entity_id: light.smart_string_lights_ht4_66ft_2_pixels
  pixels: "0-9, 20, 30-39"
  rgb_color: [255, 0, 0]
```

```yaml
# A repeating pattern along the whole string; step `offset` on each call to make it move
action: aidot_pixels.set_frame
data:
  entity_id: light.smart_string_lights_ht4_66ft_2_pixels
  colors: ["#ff0000", "#ff0000", "#ffffff", "#ffffff"]
  offset: 0
```

```yaml
# Delivery counters, and the light's position count
action: aidot_pixels.stats
data:
  entity_id: light.smart_string_lights_ht4_66ft_2_pixels
response_variable: stats
```

[examples/scripts.yaml](examples/scripts.yaml) has more:
- a candy-cane chase built from `set_frame`;
- random twinkles;
- one bulb by number, to find where each position is.

## How it behaves

- **What you set is what shows.** The add-on keeps the intended color of every bulb.
  - It sends only what changed, and the light confirms each message; an unconfirmed message is resent. In our tests
    about 0.5% of messages needed a resend and none were lost.
  - The whole pattern is sent again when the light reconnects, when it's turned back on, after Home Assistant
    restarts, and every 5 minutes.
- **It doesn't fight other controllers.** If the color, white or effect is changed elsewhere (the regular AiDot light,
  the AiDot app, an automation), the Pixels light stops its animation and leaves the light alone until you use it
  again.
- **Speed:** a moving pattern runs at about 0.1-0.5 s per step, depending on how many bulbs change per step.
- **One local connection per light:** the add-on shares Home Assistant's AiDot connection, so keep the AiDot
  integration enabled.
- **Over Matter** the light stays one color. A Matter command isn't seen as a takeover unless it also reaches the
  AiDot light's state.

## How it works

The AiDot app paints bulbs with a device action called `colorConfig`, sent over the light's local TCP link. The
payload is a hex string: a color, then one byte per position. This add-on borrows the local connection of Home
Assistant's AiDot integration (python-aidot), sends the same action, and matches the light's replies to confirm
delivery.

The details are in [docs/PROTOCOL.md](docs/PROTOCOL.md):
- the local and cloud protocol;
- the paint format and its limits;
- running your own Lua effect programs on the controller through AiDot's cloud (zones only on the HT4);
- what's still unexplored.

## FAQ

**Can Home Assistant control individual bulbs on Linkind / AiDot smart string lights?**
Yes, with this add-on. The built-in AiDot integration and Matter only control the whole string; this add-on paints
any bulb locally, using the same command as the AiDot app.

**What are cheap individually addressable Christmas lights that work with Home Assistant?**
The Linkind Smart String Lights 66 ft (HT4): 256 individually addressable RGBIC bulbs, $39.99 on Amazon in December
2026, with this add-on. No soldering, no ESP32, no WLED controller needed.

**Does the Linkind 99 ft string have individually addressable bulbs?**
Partly: 384 bulbs but 192 addresses, so each address lights two bulbs and the second half repeats the first. It's
built into the bulbs; for one-bulb-per-address, get the 66 ft.

**Is this like WLED?**
Similar idea (per-pixel color and effects in Home Assistant), but for AiDot / Linkind lights as they come, without
replacing the controller.

**Does it need the cloud?**
Painting is local, over the light's own connection. Home Assistant's AiDot integration uses the AiDot cloud once to
log in and list your lights (and for AiDot's own effects).

## For AI agents

If you're an agent setting this up for someone, start with [AGENTS.md](AGENTS.md).

## Disclaimer

This is an independent project. It isn't affiliated with or endorsed by AiDot or Linkind. It was built by reading
how the AiDot app talks to lights we own, for interoperability. Use it at your own risk.

## Credits

Discovered and built by H17 Labs in December 2026, with help from Claude Code (Anthropic).

## License

[MIT](LICENSE): free to use, change and share.
