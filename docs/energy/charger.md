# Home charger (V2C Trydan)

The app reads and controls the home charger over the charger's own HTTP API on the local network. That API is free, needs no cloud and has no login.

## Setup

Set the charger's own MAC address as `V2C_CHARGER_MAC` in `.env`. Take it from the router's list of DHCP leases, where the unit names itself. Do not take it from a PC's ARP table: behind a Wi-Fi repeater, ARP shows the repeater's MAC for every device there, so the lookup finds the wrong device and the charger reads Unknown. Nothing else is needed: without a MAC the cards stay hidden and nothing is read. The MAC, the address and the unit's ids never go in the repository.

The address is not configured. `src/devices/car/charger_client.py` finds it from the MAC through the network inventory (access point, then router leases), keeps it in memory, and looks it up again when a read fails, at most every five minutes. An answer that is not a Trydan's is refused, so a device that took over an old address is never shown as the charger.

## Reading

| Request | Gives |
| --- | --- |
| `GET /RealTimeData` | Charge state, power (W), session energy (kWh), charging time (s), current per phase (A), the pause, lock and dynamic flags, the current limits, and the house, solar and grid power of the unit's own meter clamp |
| `GET /read/Intensity` | The set current. `RealTimeData` also has an `Intensity`, but that is what the unit offers the car at that moment: 0 with nothing plugged in |

The charger sampler (`app/webapp/charger_sampler.py`, an automation engine) reads once a minute. `GET /api/charger` shares that reading and answers `configured` and `reading`. A charger that does not answer has `reading: null`, which every view shows as Unknown with dashes, never as idle or 0 W. A field the unit leaves out is `null` too, and when the unit reports a fault with its meter clamp the three meter figures are `null`.

## Control

`POST /api/charger/control` takes exactly one of:

| Field | Effect |
| --- | --- |
| `paused` | `true` pauses charging, `false` lets it start again |
| `current_a` | The charging current, within the limits the unit reports (6 to 32 A at most) |
| `dynamic` | Dynamic mode: the unit adjusts the current itself, to the solar and house figures it measures |

The client reads the charger first, sends the command once, and then reads the setting back until it matches. Only a confirmed setting is a success. If the answer to the command is lost, the read-back decides; the command is never sent twice.

The charger accepts commands from anyone on the local network. The app does not widen that: its control route needs the app's sign-in like every other write, and nothing else in the app passes a command on. `HOME_AUTOMATION_NO_ACTUATE=1` refuses the writes in tests.

## Charging sessions

`src/devices/car/charger_sessions.py` writes one row per plug-in to `charging_sessions` in the [Tesla store](tesla.md#store), with `source = 'charger'` and location home. A pause keeps the session open; unplugging the car, or the unit's session counter restarting, ends it.

When the car recorded the same charge at home, the history shows the charger's figure and drops the car's, so no charge counts twice. The car's figure is the fallback for a charge the charger has no row for. Each reading of the counter while the car charges is kept in `charger_readings`, which is how [the savings view](ev-savings.md) knows the hours the energy was delivered in. The charger's local API has no log of past charges, so nothing from before the app began reading it can be imported.

The two differ slightly: the charger measures what it delivers, the car what reached the battery.

## In the app

- **Devices › Charger**: state, power, session energy and time, current per phase, and the control sheet.
- **Energy › Charger meter**: the unit's own house, solar and grid reading, next to the inverter's. It is a second meter on the same supply, so it is shown for comparison and never added to a total, stored in the energy history or used by an automation.
- **Settings › Tesla and charger**: whether the charger is connected.
