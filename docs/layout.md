# Layout

Where code goes in this repo, and the structure ratchet that holds it there. The shape is `webapp-tray`, declared in `.fleet.toml`; the canonical rules are project-scaffolding's `docs/repo-layout.md`. The exhaustive module-by-module inventory is [`docs/architecture.md`](architecture.md); this page is the map a change is placed by.

```
home-automation/
├── app/                       # UI and process layer — imports src, never the reverse
│   ├── webapp/                # the product: FastAPI + static PWA, plus the background tasks the app lifespan owns
│   │   ├── server.py          # app assembly, lifespan, auth wiring
│   │   ├── middleware.py      # token / password gate, request logging
│   │   ├── manager.py         # adopt-or-spawn / restart / stop for the webapp (the tray's entry to it)
│   │   ├── bind.py            # where the webapp listens: the app's inputs to the vendored src/remote_bind.py, for both launchers
│   │   ├── routers/           # one module per API area; hvac/ holds the routes over every AC unit at once
│   │   └── static/            # the PWA: index.html (shell + nav), the shared modules (state, api, format, toggles, sheets) and the views that are not part of a domain
│   │       ├── network/ security/ presence/ energy/ devices/   # the domain views' JS modules, one folder per domain
│   │       ├── views/         # each view's markup: a pane file and a dialogs file, included into index.html
│   │       ├── styles/        # base.css plus one stylesheet per view
│   │       ├── vendor/        # third-party browser libraries, unmodified
│   │       └── _vendored/     # components copied byte-for-byte from project-scaffolding
│   ├── tray/                  # the Windows tray that owns the webapp lifecycle
│   └── streamlit_spike.py     # standalone Streamlit POC, launched by scripts/launch_app.bat
├── src/                       # UI-free domain logic; shared helpers, cross-domain stores and the list_* CLIs at the top level
│   ├── security/              # RISCO client, alarm scene, overrides, schedules and their stores
│   ├── presence/              # presence engine and block state, iCloud client, roster, places, travel time, calendar
│   ├── network/               # LAN/Wi-Fi client, groups, history, survey, DHCP
│   ├── energy/                # FusionSolar, Modbus, Athom circuits, PV forecast, tariff, sun position, UPS
│   ├── devices/               # HVAC, Tuya plugs, cameras, Elgato, Hyper-V, PC fleet, blinds
│   ├── voice/                 # voice satellite, Home Assistant client, web search
│   ├── hub/                   # calling the local LLM hub: the caller id and the served-model check (shared by every domain)
│   ├── data_structure/        # the databases Settings > Data structure shows, over the vendored schema reader
│   ├── notify/                # vendored notification package (byte-for-byte from project-scaffolding)
│   └── pools/                 # the named thread pools blocking work runs on (shared by every domain)
├── tests/                     # backend suite (cross-cutting tests at the top, the rest in domain subpackages) and the browser suite
│   ├── api/                   # API smoke tests through FastAPI's TestClient; hvac/, network/, presence/ and security/ hold those domains' routes
│   ├── security/              # alarm, RISCO, scene capture, overrides and schedules
│   ├── presence/              # presence engine, iCloud client, roster, places, travel time, calendar
│   ├── network/               # LAN/Wi-Fi client, groups, history, survey, DHCP
│   ├── energy/                # FusionSolar, Modbus, Athom circuits, PV forecast, tariff, charts, UPS
│   ├── devices/               # HVAC, Tuya plugs, cameras, Elgato, Hyper-V, PC fleet, blinds
│   ├── voice/                 # voice satellite, Home Assistant client and config sync, web search
│   ├── hub/                   # the hub caller id and served-model check
│   ├── ratchets/              # tests of every ratchet gate wrapper and of the gate's verdict line
│   ├── harness/               # tests of the e2e harness's own helpers
│   └── e2e/                   # Playwright suite and its fixtures
├── docs/                      # durable reference, one topic per file
├── scripts/                   # gate, ratchets, cert and auth helpers, ops tools, the Streamlit spike launchers (launch_app.bat, launch_app.sh) and webapp.bat (headless server)
├── config/                    # committed *.sample.json templates; the live stores are gitignored
└── assets/                    # tray icon, Stream Deck art, the house model page template (house_model/) and the Home Assistant integration (home_assistant/) — not served by the PWA
```

## Where new code goes

- A device client, a store, an automation rule or any logic with no UI: the `src/` domain subpackage it belongs to (`security`, `presence`, `network`, `energy`, `devices`, `voice`); only a shared helper, a cross-domain store or a `list_*` CLI sits at the top of `src/`. It never imports `app`, and the layer check fails a `src` module that does.
- A route: `app/webapp/routers/`. A background task the lifespan owns: `app/webapp/`.
- A view: one JS module, one stylesheet and its markup in `app/webapp/static/` (in its domain folder — `network/`, `security/`, `presence/`, `energy/`, `devices/` — when it has one), `app/webapp/static/styles/` and `app/webapp/static/views/` (`<view>.html` for the pane, `<view>-dialogs.html` for its dialogs, each pulled in by an `<!-- @include views/<file>.html -->` line in `index.html`), not a new section in `index.html` or `base.css`.
- A tray behaviour: `app/tray/`.
- A script an operator runs by hand, or a gate stage: `scripts/`.
- A third-party browser library: `app/webapp/static/vendor/`. A scaffold component copied verbatim: its `[vendored]` entry's `dest`, never edited in place.

## Tests

- API tests go in `tests/api/`, or its `hvac/`, `network/`, `presence/`, `security/` or `webapp/` subpackage for those domains' routes (`webapp/` holds the app-wide surfaces, such as the build readout's restart): they drive a route through `TestClient` with the cloud fetchers monkeypatched.
- Unit tests over `src/` domain logic go in the domain subpackage of `tests/` that owns the module (`security/`, `presence/`, `network/`, `energy/`, `devices/`, `voice/`; `schedules/` holds the shared schedule core). A ratchet gate test goes in `tests/ratchets/`, a test of the e2e harness's helpers in `tests/harness/`. Only cross-cutting tests (repo-wide guards, the webapp core, shared stores) sit at the top of `tests/`. Each subpackage has an `__init__.py`, and its name must not shadow an importable package, because pytest puts `tests/` on `sys.path`.
- Browser tests go in `tests/e2e/`. Its `conftest.py` holds the harness (server boot, browser lifecycle, collection hooks); a new API-stub fixture goes in `tests/e2e/fixtures/<area>.py` and is imported in `conftest.py`.

## Declared exceptions

The `webapp-tray` preset lists `app`, `src`, `tests`, `docs` as required and `scripts`, `data`, `brand`, `assets`, `config` as allowed. No tracked root folder is outside it, and `extra_roots` is empty.

- **`assets/home_assistant/home_automation_app/`** is the Home Assistant integration. Home Assistant needs the folder name `custom_components/home_automation_app/` on the HA machine only, which the documented copy produces, so the source folder lives under the untyped `assets/` root with that leaf name unchanged. It is a thin API client and imports nothing from `src`; `assets` is a runtime-write code folder, so the Python in it stays under the same guard as `src/`.

## The structure ratchet

`fleet_ratchets.structure_ratchet` is vendored byte-for-byte from project-scaffolding (`.fleet.toml` `[vendored]`, key `structure_ratchet`) and run by the pre-ship gate through `fleet_ratchets.run_ratchets`. It fails on:

- a new file over 1,000 lines, a new function over 100 lines, or a directory taking a new module past 40;
- a baselined offender growing past its size in `.structure-ratchet-baseline.json`;
- a `src` module importing `app`;
- a root folder that neither the preset nor `extra_roots` lists, or a required one with no tracked file.

Existing offenders sit in the baseline at their size at adoption: they may shrink but never grow, and splitting one is its own piece of work. Shrink the baseline with `--update-baseline`; only `--update-baseline --allow-additions` raises or adds an entry, and it shows in the diff. Exit 3 means nothing was checked and fails the gate.
