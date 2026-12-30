# Home automation

Control your Mitsubishi Electric units from your phone — a mobile-first, installable **PWA** over **MELCloud Home**, ahead of building a solar load-balancing automation on top of it.

> **Platform note.** These units migrated from classic MELCloud (`app.melcloud.com`) to **MELCloud Home**, which is a different API. The classic `pymelcloud` library cannot see them. This project uses [`aiomelcloudhome`](https://github.com/erwindouna/aiomelcloudhome) — a pure-async client that does the PKCE login over HTTP (no browser). Use your **MELCloud Home** credentials in `.env`.

The product is a **FastAPI + static PWA**: one row per unit (its mode glyph, the room → set temperatures, and the power switch one tap away); tapping a row opens the unit sheet, which sends each change as it is made — a large setpoint stepper, power, mode as a segmented control, fan speed (a select when the unit offers six or more, segmented otherwise), then the vanes, the temperature rule, the schedules and the name. A unit whose WiFi adapter has lost its cloud connection (MELCloud Home's own `isConnected` flag) shows **an "Offline" chip and a red avatar badge**, and every control that would write to it — the row's power switch, and the sheet's setpoint, power, mode, fan and vanes — is disabled rather than silently swallowing the command; its last-known readings stay legible, and the locally-stored settings (display name, temperature rule, schedules) remain editable. It is reachable over **Tailscale**, behind a real Let's Encrypt HTTPS endpoint (`tailscale cert`) and an optional bearer token. Two ways to reach it once running:

- **Tailscale** (anywhere on the tailnet, including this PC): `https://<pc>.<tailnet>.ts.net:8447` — trusted cert, no per-device setup
- **By this PC's address** (a phone on the same network): `https://<pc-address>:8447` — with no tailnet certificate the app serves a self-signed one, so the browser warns once; tap Proceed, then sign in. Until a password is set the app stays on this PC and Settings says so; `remote_access: false` in `config/webapp_config.json` turns it off
- **Loopback** (plain desktop access on the PC): `http://localhost:8447` — plain HTTP; `https://localhost` would warn (the cert is for the `.ts.net` name — see [Webapp access](docs/platform/webapp-access.md))

> The **Streamlit app is a POC spike** (`app/streamlit_spike.py`) — a
> throwaway data/debug view, independent from the product. See
> [Streamlit spike](#streamlit-spike-poc).

## Layout

The top-level directory map — what each directory *is*. The exhaustive module-by-module reference (every file in `src/` and `app/webapp/`, one line each) lives in [`docs/architecture.md`](docs/architecture.md). Where new code goes, and the structure ratchet that holds it there: [`docs/layout.md`](docs/layout.md).

- **`src/`** — non-UI Python: the device clients (MELCloud HVAC, Huawei solar, RISCO alarm, Tuya, cameras, network, UPS, Elgato, presence), their `list_*` CLIs, the automation/tariff/forecast logic, and the atomic display-name / hidden / preference stores. No Streamlit/FastAPI imports.
- **`app/webapp/`** — **the product**: FastAPI (`server.py` + `middleware.py` + `routers/`) over the same core, serving the static PWA under `static/`, plus the lifecycle `manager.py` and the background tasks (energy sampler, HVAC/security/presence/wake-alarm automation, power monitor, contracted-power trip warning, SearXNG watchdog) owned by the app lifespan.
- **`app/tray/`** — the Windows tray that owns the webapp lifecycle (`tray.bat` → `python -m app.tray`); `single_instance.py` vendored verbatim from the scaffold. `tray_lifecycle.ps1` is never vendored per-app — `tray.bat` shells out to the one shared, machine-local copy fleet-config installs at `%USERPROFILE%\.claude\tray\tray_lifecycle.ps1`.
- **`assets/home_assistant/home_automation_app/`** — Home Assistant custom integration: a thin adapter over the `/api/*` endpoints exposing native `climate` / `switch` / `alarm_control_panel` / `binary_sensor` / `sensor` entities. See [`docs/home-assistant-integration/`](docs/home-assistant-integration/README.md).
- **`scripts/`** — ops helpers: `gen_tailscale_cert.py` (HTTPS cert), `gen_token.py` (auth; the login password is set in Settings › Security, or with `python -m src.password set`), `gen_web_push_keys.py`, `gen_icons.py`, `ha_config_sync.py` (voice-PE HA config deploy over SSH; see [Voice control](docs/voice/voice-control.md)).
- **`app/streamlit_spike.py`** — the independent Streamlit POC spike.
- **`config/`** — committed `*.sample.json` templates; the real per-feature JSON stores are gitignored.
- **`webapp/`** — runtime state (`certificates/`, `auth.log`, `webapp.log` — the rotating process log that survives the tray's DEVNULL launch, `slow-requests.log` — one line per over-budget request, the SQLite stores); gitignored.
- **`.env`** — every integration's credentials (gitignored; copy from `.env.example`, which lists one key block per integration — MELCloud, FusionSolar, RISCO, Tuya, Huawei Modbus, network router/AP, iCloud presence, Home Assistant, Google Calendar, SearXNG, Elgato, Athom, Tesla, and more). Each block is optional: the feature it backs degrades gracefully when its keys are absent, per [Feature reference](#feature-reference).

### Background polling (what fetches when)

The PWA does **not** poll everything continuously. Each tab's data is fetched only while that tab is active (the LAN/cloud reads are comparatively expensive); leaving a tab stops its timer. The matrix below is the contract — keep it in sync when cadences change.

| Data | Cadence | Polls while on | Notes |
| --- | --- | --- | --- |
| AC units | 30 s | Home, AC | One boot fetch on load; otherwise gated to these tabs. |
| Energy | 5 s active / 30 s slow | Energy (fast), Home (slow) | Served from one cached cloud read. |
| Plugs | 15 s | Devices | Tuya LAN reads. |
| Circuits | 15 s | Devices | Per-circuit Athom CT-clamp reads. |
| UPS | 15 s | Devices, Home | Local NUT/USB-HID read. |
| PC fleet | 15 s | Devices | Machine roster via the local hub proxy. |
| Lights | 15 s | Devices | Elgato LAN reads. |
| Charger | 60 s | Devices, Energy | Served from the charger sampler's last reading (home LAN). |
| Network | once on entry, then 15 s | Devices (once), Network sheet (poll) | AP SOAP + router reads: one read on entering Devices fills the Network group, then polled only while the Network sheet is open; speed test is button-only unless the opt-in nightly run is on (off by default). |
| Security | 10 s | Security, Home | RISCO cloud. |
| HA VM | 30 s | Devices | Hyper-V `Get-VM` on the host. |
| HA / Voice PE | once on entry, then 15 s | Devices (once), its sheets (poll) | Satellite state + recent interactions: polled only while the Voice satellites or Recent interactions sheet is open. |
| SearXNG status | 30 s | Settings | Search engine card. |
| Weather | ~10 min | (always) | Barely moves. |
| Build version | 5 min | (always) | Cheap; drives the build-identity footer. |

## Install and run

From a fresh clone to a running app, credentials, HTTPS and phone access included, follow [`docs/start-here.md`](docs/start-here.md); how it works once it runs (processes, ports, state, restarts) is one page, [`docs/quick-reference.md`](docs/quick-reference.md).

## Verification gate

One command runs byte-compile, then `fleet_ratchets.run_ratchets` (every ratchet enabled in `.fleet.toml`, then the backend suite), then routes the browser (e2e) phase to the size of the diff (docs-only skips it; a real UI change runs Chromium + WebKit):

```powershell
& .\scripts\verify-before-ship.ps1
```

Install the test dependencies first: `& .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt`. Suites, routing, runtime budgets and the live-adoption guard: [`docs/platform/testing.md`](docs/platform/testing.md).

## Feature reference

One line per feature; the reference for each (behaviour, config, endpoints, invariants) lives in `docs/`.

| Feature | Reference |
| --- | --- |
| HVAC automation (temperature rules, schedules, presets) and custom unit names | [`docs/climate/hvac.md`](docs/climate/hvac.md) |
| RISCO alarm, Security tab, alarm scene capture + AI verdict, auto-bypass override | [`docs/devices/security-alarm.md`](docs/devices/security-alarm.md) |
| Presence (iCloud Find My, display-only GPS watch, webhooks, home location), alarm automation, family locator, Web Push | [`docs/devices/presence.md`](docs/devices/presence.md) |
| Home network: devices, MAC pinning, Wi-Fi walk test, DHCP reservation plan | [`docs/devices/network.md`](docs/devices/network.md) · [`docs/devices/network-spike.md`](docs/devices/network-spike.md) |
| Huawei solar / energy flow (Modbus first, FusionSolar cloud fallback) | [`docs/energy/huawei-energy.md`](docs/energy/huawei-energy.md) |
| Contracted power and the warning before the meter trips (Telegram + voice) | [`docs/energy/contracted-power.md`](docs/energy/contracted-power.md) |
| Per-circuit monitoring (Athom CT clamps) | [`docs/energy/circuits.md`](docs/energy/circuits.md) |
| Energy history, daily rollups and the electricity tariff | [`docs/energy/energy-history.md`](docs/energy/energy-history.md) · [`docs/energy/tariff-model.md`](docs/energy/tariff-model.md) |
| Weather and solar forecast | [`docs/energy/weather-solar-forecast.md`](docs/energy/weather-solar-forecast.md) · [`docs/energy/pv-forecast.md`](docs/energy/pv-forecast.md) |
| Seasonal solar ceiling | [`docs/energy/solar-ceiling.md`](docs/energy/solar-ceiling.md) |
| House model: measured rooms, walls and windows from the floor plan and a phone scan | [`docs/climate/house-model.md`](docs/climate/house-model.md) |
| House heat model: which rooms lose heat and where, and what better windows or another AC schedule would change | [`docs/climate/house-thermal-model.md`](docs/climate/house-thermal-model.md) |
| Tuya / Smart Life plugs, covers and the Devices tab | [`docs/devices/tuya.md`](docs/devices/tuya.md) |
| Elgato lights | [`docs/devices/elgato-lights.md`](docs/devices/elgato-lights.md) |
| Tesla (read-only Fleet API ingestion, drives and charging sessions, the Devices car card and its history sheet, its settings and request budget) | [`docs/energy/tesla.md`](docs/energy/tesla.md) |
| Solar savings (the panels and the heat pump as one investment, tax breaks, the break-even date, on the Energy tab's Money view) | [`docs/energy/solar-savings.md`](docs/energy/solar-savings.md) |
| EV savings (every charge priced, the car's cost against the previous one, the break-even date, its inputs on the Car card) | [`docs/energy/ev-savings.md`](docs/energy/ev-savings.md) |
| Car trip trail (each drive's route, stops and speed from the car's reads and the household's phones over OwnTracks, tailnet only; per-phone setup) | [`docs/energy/car-trail.md`](docs/energy/car-trail.md) |
| Home charger (V2C Trydan: live reading, start/pause, current, dynamic mode, charging sessions) | [`docs/energy/charger.md`](docs/energy/charger.md) |
| Declared state machines (tab view state, SearXNG, Hyper-V VM, Tesla, home charger, daily fire latch) | [`docs/platform/state-machines.md`](docs/platform/state-machines.md) |
| Cameras | [`docs/devices/cameras.md`](docs/devices/cameras.md) · [`docs/devices/camera-spike.md`](docs/devices/camera-spike.md) |
| Wake alarms and timers, reminders, calendar | [`docs/voice/timers-reminders-calendar.md`](docs/voice/timers-reminders-calendar.md) |
| Voice control (hands-free, fully local), Voice PE satellites | [`docs/voice/voice-control.md`](docs/voice/voice-control.md) · [`docs/voice/voice-commands-howto.md`](docs/voice/voice-commands-howto.md) · [`assets/home_assistant/voice-pe-config/`](assets/home_assistant/voice-pe-config/README.md) · [`docs/voice/voice-model-benchmark.md`](docs/voice/voice-model-benchmark.md) |
| Home Assistant VM and the custom integration | [`docs/platform/home-assistant-vm.md`](docs/platform/home-assistant-vm.md) · [`docs/home-assistant-integration/`](docs/home-assistant-integration/README.md) |
| Search engine (SearXNG) — voice web-search backend | [`docs/voice/search-engine.md`](docs/voice/search-engine.md) |
| Activity log and usage log | [`docs/platform/activity-usage-logs.md`](docs/platform/activity-usage-logs.md) |
| Data structure: Settings shows each database's tables, links diagram and Copy Mermaid, structure only | [`docs/platform/data-structure.md`](docs/platform/data-structure.md) |
| Remote access, HTTPS (tailnet or self-signed cert), PWA install, token + password auth, restart from the build readout | [`docs/platform/webapp-access.md`](docs/platform/webapp-access.md) |
| Blind ¼ / ½ / ¾ presets from calibrated travel time | [`docs/devices/tuya.md`](docs/devices/tuya.md) |
| Home scenes: one-tap Leave / Arrive / Night (blinds, AC, alarm) | [`docs/platform/home-scenes.md`](docs/platform/home-scenes.md) |
| Generalized action alias (Stream Deck and similar callers) | [`docs/voice/action-alias.md`](docs/voice/action-alias.md) |
| Tests: backend suite, browser e2e, runtime budgets | [`docs/platform/testing.md`](docs/platform/testing.md) · [`docs/platform/playwright-ui-testing.md`](docs/platform/playwright-ui-testing.md) |
| Every screen, sheet, dialog and state, with its `data-surface` id; `python -m fleet_ratchets.ux_surface_map` writes it as a page with a diagram per area (`docs/ux-surface-map.md`, not committed) | [`docs/ux-surfaces.yaml`](docs/ux-surfaces.yaml) |
| Module-by-module inventory and the structure diagram | [`docs/architecture.md`](docs/architecture.md) · [`docs/architecture.mmd`](docs/architecture.mmd) |

## CLI

Print every device's live state:

```powershell
& .\.venv\Scripts\python.exe -m src.list_devices                  # Windows
```

```bash
./.venv/bin/python -m src.list_devices                            # POSIX
```

Print live per-circuit power from every discovered CT-clamp meter:

```powershell
& .\.venv\Scripts\python.exe -m src.list_circuits                 # Windows
```

```bash
./.venv/bin/python -m src.list_circuits                           # POSIX
```

Record an electricity invoice in the local ledger, then compare each recorded invoice with its estimate from monitored energy ([`docs/energy/tariff-model.md`](docs/energy/tariff-model.md)):

```powershell
& .\.venv\Scripts\python.exe -m src.energy.invoice_ledger add invoice.json   # Windows
& .\.venv\Scripts\python.exe -m src.energy.list_bills
```

```bash
./.venv/bin/python -m src.energy.invoice_ledger add invoice.json             # POSIX
./.venv/bin/python -m src.energy.list_bills
```

Print visible iCloud Find My presence entities:

```powershell
& .\.venv\Scripts\python.exe -m src.list_presence                 # Windows
```

```bash
./.venv/bin/python -m src.list_presence                           # POSIX
```

## Streamlit spike (POC)

A lightweight, **throwaway** data/debug view — independent from the product,
sharing only `src/devices/hvac/melcloud_client.py`. Not the real UI; kept only as a fast
way to eyeball the data.

```powershell
.\scripts\launch_app.bat                                          # Windows (http://localhost:8501)
```

```bash
./scripts/launch_app.sh                                                # POSIX
```

…or directly: `& .\.venv\Scripts\python.exe -m streamlit run app/streamlit_spike.py`.
