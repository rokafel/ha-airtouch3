# AirTouch 3 (local) for Home Assistant

Local control of a Polyaire AirTouch 3 ducted air-conditioning controller over your LAN (TCP port 8899). No cloud.

## What you get

| Entity | What it does |
|---|---|
| `climate.<system>_air_conditioner` | AC power, mode (heat/cool/auto/dry/fan), fan speed, setpoint |
| `climate.<zone>` (one per zone) | Zone on/off, current temperature, target temperature |
| `sensor.<zone>_temperature` | Zone temperature for history graphs |
| `sensor.<zone>_damper` | Current damper opening (diagnostic) |
| `select.<zone>_control_mode` | Temperature or fixed-percentage control (config) |
| `button.<system>_sync_time` | Push Home Assistant's time to the unit |

A zone's mode follows the AC, since AirTouch 3 zones can't heat or cool on their own. Setting a zone's target temperature switches that zone to temperature control automatically.

## Install (HACS)

1. HACS → three dots → **Custom repositories** → add `https://github.com/rokafel/ha-airtouch3`, category **Integration**.
2. Download **AirTouch 3 (local)**, then restart Home Assistant.
3. **Settings → Devices & services → Add integration → AirTouch 3**, then enter the unit's IP address.

Give the AirTouch a fixed IP address. If it is on a different VLAN, allow TCP 8899 from Home Assistant to the unit.

## How it behaves

- **Gentle on the unit.** Commands are queued and spaced at least 0.4 s apart. The default poll is every 30 s. The AirTouch 3 can lock up if it's flooded.
- **No hanging.** If the unit stops answering, a request gives up after 8 s and the integration reconnects on the next poll.
- **Safe toggles.** The protocol only has on/off *toggles*, so the integration reads fresh state first, toggles only when needed, then checks the result. It never retries in a loop.
- **Stepped setpoints.** The unit only accepts +1/-1 changes. Setting 24 °C sends one step at a time, re-reads the state after each step, and stops if the value doesn't move.

## Troubleshooting

Turn on debug logging:

```yaml
logger:
  logs:
    custom_components.airtouch3: debug
```

## Credits

The protocol work and state parsing come from [bradmatt275/ha-airtouch3](https://github.com/bradmatt275/ha-airtouch3) (MIT), which builds on [ozczecho/vzduch-dotek](https://github.com/ozczecho/vzduch-dotek). This fork reworks the connection handling and replaces the switch, button and select controls with climate entities.
