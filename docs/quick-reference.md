# Quick reference: how the app works

A phone-first web app (installable PWA over a FastAPI backend) that reads and controls a household's air conditioning, energy flow, alarm, plugs, blinds, lights, cameras, network and presence, and runs the automations over them. Installing it: [start-here.md](start-here.md).

## Processes

| Process | Started by | Does |
|---|---|---|
| Tray (`python -m app.tray`) | `tray.bat`, usually from the Startup folder | Owns the webapp's lifecycle: spawns or adopts it, renews the certificate, offers Open, Copy URL, Restart webapp, Status and Quit |
| Webapp (`python -m app.webapp.serve`) | The tray, or `scripts\webapp.bat` without a tray | Serves the PWA and `/api/*`, and runs every background loop in the same process |
| Streamlit spike | `scripts\launch_app.bat`, by hand | A throwaway data view, not the product |

Home Assistant (its own VM), the SearXNG container, the local model hub and the voice transcriber are separate processes the webapp calls.

A second `tray.bat` does nothing while a tray is running. `tray.bat --restart` stops the tray, reclaims port 8447 even from an orphaned server, and starts a fresh one; it relies on the shared tray helper that the sister repo `fleet-config` installs, while a plain start works without it. The tray touches only processes of this repo's `.venv`.

## Ports

| Port | Serves | Notes |
|---|---|---|
| 8447 | The webapp | On every interface over HTTPS (HTTP/2) once an app password is set and `remote_access` is not false in `config/webapp_config.json`; until then loopback over HTTP, and Settings says so ([webapp-access.md](platform/webapp-access.md#remote-access)). The tray reads port, server and `remote_access` from that file (default 8447); `scripts\webapp.bat` always serves 8447 |
| 8501 | Streamlit spike | Only while launched by hand |
| :8000 | Local model hub (separate repo) | Camera scene verdict and voice web-search summaries |
| :8443 | Voice transcriber (separate repo) | Push-to-talk transcription |

Loopback callers bypass the auth gate; remote callers need the bearer token ([webapp-access.md](platform/webapp-access.md#auth-token--password)).

## Automation engines

Only the live instance runs the engines, because they act on the real alarm, AC units, blinds and household notifications. They start when the launcher sets `HOME_AUTOMATION_ENGINES=1`, which the tray and `scripts\webapp.bat` do. Any other boot (a sibling worktree, another port, a bare server command, the browser tests) serves the app with no engine, and its log says `automation engines off — …`. Among instances that opt in, one ownership lock decides which single process runs them.

To opt a development instance in on purpose, set the variable in that one shell (`$env:HOME_AUTOMATION_ENGINES = "1"`) before starting it, knowing it then acts on the real devices. Never put it in `.env`: that file is copied into every worktree, so the webapp refuses an opt-in it finds there and logs why.

## Background loops

| Loop | Does | Default cadence |
|---|---|---|
| Energy sampler | Records the solar series and rollups | 60 s |
| Telemetry sampler | Records device readings | 5 min |
| HVAC automation | Temperature rules and schedules; setpoint nudges at most every 15 min per unit | 60 s |
| Alarm and blind schedules | Fire each entry at its time | 60 s |
| Wake alarms and timers | Ring due entries and notify | 15 s |
| Presence refresher | Cached Find My read | 15 min |
| Presence automation | Arms or disarms from presence state | 10 s |
| Power monitor | UPS mains loss and return alerts | 60 s |
| Home Assistant trace collector | Recent voice interactions | 15 s |
| SearXNG watchdog | Brings the search container back | 120 s |
| Nightly speed test | Opt-in, off by default | Once a night |
| Tesla sampler | Off until switched on in Settings › Tesla and charger; slowed or paused by its budget guard | [tesla.md](energy/tesla.md#cost) |
| Charger sampler | Reads the home charger and records its charging session; idle until `V2C_CHARGER_MAC` is set | 60 s |

All of these are engines (previous section). Every instance also keeps in-memory snapshots of slow reads, fetched only while someone is reading them, and logs a process-health line every 5 minutes. What the page polls, per tab, is in the [README polling table](../README.md#background-polling-what-fetches-when).

## Integrations

| Integration | Reached over | Details |
|---|---|---|
| MELCloud Home (AC units; not classic MELCloud) | Cloud | [hvac.md](climate/hvac.md) |
| Huawei inverter and meter | Local Modbus first, FusionSolar cloud as fallback | [huawei-energy.md](energy/huawei-energy.md) |
| Athom circuit meters, Elgato lights | Local network | [circuits.md](energy/circuits.md), [elgato-lights.md](devices/elgato-lights.md) |
| Tuya plugs and blinds | Local network with keys from `devices.json` | [tuya.md](devices/tuya.md) |
| RISCO alarm | Cloud | [security-alarm.md](devices/security-alarm.md) |
| iCloud Find My and iPhone Shortcuts | Cloud and inbound webhooks | [presence.md](devices/presence.md) |
| Cameras, router, access point | Local network | [cameras.md](devices/cameras.md), [network.md](devices/network.md) |
| Tesla | Fleet API, read-only | [tesla.md](energy/tesla.md) |
| V2C Trydan home charger | Local network, found by MAC; read and control | [charger.md](energy/charger.md) |
| Weather and solar forecast | Open-Meteo, no key | [weather-solar-forecast.md](energy/weather-solar-forecast.md), [pv-forecast.md](energy/pv-forecast.md) |
| Home Assistant and voice satellites | HA calls this app's API; this app calls HA | [home-assistant-integration/](home-assistant-integration/README.md), [voice-control.md](voice/voice-control.md) |
| Google Calendar, Web Push, Telegram | Cloud | [timers-reminders-calendar.md](voice/timers-reminders-calendar.md), [presence.md](devices/presence.md#web-push-setup) |

Each is optional apart from MELCloud Home: a feature without its keys degrades on its own.

## Where state lives

All of it is git-ignored, so a pull never overwrites it.

| State | Location |
|---|---|
| Credentials | `.env` |
| Settings, names, schedules, rules, OAuth tokens, push keys, password hash | `config/` (committed `*.sample.json` files are the templates) |
| Tuya device keys | `devices.json` in the repository root |
| History databases: energy, telemetry, usage, Tesla, network history and Wi-Fi survey | This app's own folder under the runtime data root, outside the repository (location and overrides: `src/runtime_data.py`). Back it up separately from the checkout |
| Restart record and page bundle cache | The same runtime data folder |
| Certificates, iCloud sessions, camera captures | `webapp/` |
| Activity and event logs | `logs/` ([activity-usage-logs.md](platform/activity-usage-logs.md)) |
| Process logs | `webapp/webapp.log` (webapp), `webapp/watchdog.log` (tray boot), `webapp/auth.log` (failed sign-ins), `webapp/slow-requests.log` |

What each database holds is shown in the app under Settings ([data-structure.md](platform/data-structure.md)).

## Restart matrix

The restart command, from the repository root:

```powershell
& .\.venv\Scripts\python.exe -m src.restart_check restart --port 8447
```

It succeeds only when a new process serves the checkout's commit. Without the shared tray helper, use **Restart webapp** in the tray menu.

| You changed | Do |
|---|---|
| Python under `src/` or `app/` | Restart |
| Page files under `app/webapp/static/` | Restart: asset versions and the page bundle are computed at start |
| `.env`, `config/webapp_config.json`, certificates | Restart |
| Another file in `config/` by hand | Restart, so no cached value survives |
| `requirements.txt` | `& .\.venv\Scripts\python.exe -m pip install -r requirements.txt`, then restart |
| `assets/home_assistant/home_automation_app/` | Copy to the HA VM and restart Home Assistant ([steps](home-assistant-integration/README.md#deployment-check)) |
| `assets/home_assistant/voice-pe-config/` | `& .\.venv\Scripts\python.exe -m scripts.ha_config_sync deploy` ([options](../assets/home_assistant/voice-pe-config/README.md#deploy-by-code-preferred--scriptsha_config_syncpy)) |
| `app/streamlit_spike.py` | Relaunch `scripts\launch_app.bat` |
| Docs, tests, other scripts | Nothing |

The build the running process serves is `GET /api/version` (`git_sha`, `built_at`), also shown in the page foot. Compare it with `git rev-parse --short HEAD` before calling a change live: a healthy `/healthz` alone does not prove it. The page foot also restarts the app ([webapp-access.md](platform/webapp-access.md#restart-from-the-build-readout)).

## Go deeper

- [architecture.md](architecture.md): every module, one line each. [layout.md](layout.md): where new code goes.
- [webapp-access.md](platform/webapp-access.md): HTTPS, phone install, auth and in-app restart.
- [testing.md](platform/testing.md): the gate and the test suites.
- [state-machines.md](platform/state-machines.md): the declared state machines.
