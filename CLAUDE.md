# Project Instructions

Claude Code reads this file directly as project memory; other agents (Cursor, Codex, …) reach it via the `AGENTS.md` pointer.

> Universal dev-workflow directives (plan mode, asking, editing, git, branch/PR, docs) live in `~/.claude/CLAUDE.md`, not restated here. This file owns only what is specific to this project's shape.
## Streamlit conventions
*Apply only to the Streamlit **spike** (`app/streamlit_spike.py`) — the product is the FastAPI + PWA webapp under `app/webapp/`, not Streamlit.*

- `st.set_page_config(layout="wide", page_title="...")` MUST be the first Streamlit call.
- Use `width="stretch"` (and `width="content"` where appropriate). **Never** introduce new `use_container_width=True` — deprecated; migrate existing uses you touch.
- All mutable state in `st.session_state`. No module-level globals.
- `@st.cache_data` for DataFrames/files; `@st.cache_resource` for DB clients/models.
- Every widget needs a stable, explicit `key=`.
- UI code only in the UI directory (e.g. `app/`); data logic in the non-UI package (e.g. `src/`). Never import `streamlit` from non-UI code.
- User feedback via `st.error()` / `st.warning()` / `st.success()`, not `st.write()`.
- **App layout:** `app.py` handles only page config, shared state, the sidebar, and routing. `st.tabs()` for sub-sections within a view; sidebar radio only when asked.
## End-to-end UI testing
*Apply only if this project serves a browser UI.*

Two loops, kept separate — don't conflate them. The canonical setup lives in the sister repo `project-scaffolding` (its playwright doc); this repo's [`docs/platform/playwright-ui-testing.md`](docs/platform/playwright-ui-testing.md) lists the local differences.

### Iterative verification (headed, agent-driven)
- Drive the running app via the **Playwright MCP server in `--headed` mode** (Claude Code, Codex CLI). Without MCP support, fall back to a small `playwright` Python script run via Bash with `headless=False`.
- Boot the app **once** on a fixed port (Streamlit default: 8501) and leave it running. Do NOT restart between iterations unless `set_page_config` or top-level imports changed.
- Prefer the a11y `snapshot` tool over `screenshot` (DOM is far cheaper in tokens); screenshot only on failure or as final visual confirmation.
- Cap actions per cycle (≤ 5 actions, then report). Stop and ask if the page state is unexpected; don't loop blindly.
- Target widgets via their stable `key=` using `page.get_by_role(..., name=...)` or `page.get_by_test_id(...)`.
- Do NOT create files under `tests/e2e/` for verification — throwaway, conversation-only. Promotion to a permanent test is a separate, deliberate decision.

### Regression suite (headless, pytest-playwright)
Optional. Lives at `tests/e2e/`. **Don't create the folder until the first regression test is actually justified.**

- Add a test only when all three hold: (1) silent breakage would hurt, (2) a unit test under `tests/` can't catch it, (3) the behavior has stabilized.
- Runs via `& .\.venv\Scripts\python.exe -m pytest tests/e2e/` (Windows) / `./.venv/bin/python -m pytest tests/e2e/` (POSIX).
- **One shared session fixture boots the app once per pytest run.** Fixed or free port; **adopt** an instance already listening rather than spawning a second.
- **Boot failure is a hard failure — never `pytest.skip`** (a skipping suite reports green on a build it never tested).
- Budget by runtime, not test count — no fixed cap on test count. No Page Object Model. Don't gate commits on e2e.
- **Local runtime contract (re-measured 2026-11-30): 64 executions (86 collected, 22 WebKit nodes deselected) across 28 tests, 62 passing and 2 skipped, 1m46s–1m51s on the gate's 4 xdist workers** (4m50s serial; `E2E_WORKERS` overrides, [`docs/platform/testing.md`](docs/platform/testing.md) § "Browser E2E suite") — three runs in a worktree on a box shared with other lanes; a quiet-box figure replaces this on the next quiet run, and the per-test seconds are in the primary checkout's `webapp/verify-progress.log`. Each test is a *flow* — scenario steps run in order on one page by `tests/e2e/_flow.py`; add a scenario as a step, not a `test_` ([`docs/platform/testing.md`](docs/platform/testing.md) § "Browser E2E suite"). Both browsers run by default, except modules listed in `CHROMIUM_ONLY_MODULES` in `tests/e2e/conftest.py` and steps/tests marked `@pytest.mark.chromium_only` (DOM-state/network-wiring with no layout, touch, nav, phone-width or engine-specific assertion — skipped on WebKit, never deleted; when in doubt it stays on both). `test_design_conformance.py` runs the 4 viewports × 2 themes of `_geometry.py`'s matrix as steps of one test; re-count executions via `pytest tests/e2e --collect-only`. Investigate if a full run on 4 workers exceeds **~2.5 min** on a quiet box; re-derive whenever the baseline is re-measured.
- When you remove a feature, remove its e2e test in the same commit.
- **Screenshot baseline** (`tests/e2e/shots`, gate's last stage): a move-only PR changes no shot and quotes the gate's `shot baseline: PASS -- N of N committed shot(s) recaptured, 0 drifted` line; a deliberate UI change re-baselines in the same PR — run `tests/e2e/webapp/test_shot_baseline.py --browser chromium`, review `git diff --stat -- tests/e2e/shots`, `git add tests/e2e/shots` ([`docs/platform/testing.md`](docs/platform/testing.md) § "Screenshot baseline").
## UX surface
*The design-conformance gate the `/issue-{start,finish,yolo}` skills read (convention: `project-scaffolding#83`). This is a live, parseable block — the product is the FastAPI + static PWA under `app/webapp/`.*

- design spec applies: yes        # `no` would make the gate a permanent no-op; this repo serves a real PWA
- paths:
  - app/webapp/static/**/*.css
  - app/webapp/static/**/*.{js,html}
- key views:                      # the app is a single tabbed SPA served at `/`
  - /          (home — card grid, energy tile, bottom nav)
## Verification (before declaring a task done)
Windows / PowerShell:
- Syntax: `& .\.venv\Scripts\python.exe -m py_compile <file>`
- CLI smoke: `& .\.venv\Scripts\python.exe -m src.list_devices` (HVAC) · `& .\.venv\Scripts\python.exe -m src.list_energy` (FusionSolar energy) · `& .\.venv\Scripts\python.exe -m src.list_circuits` (Athom per-circuit clamps)
- Webapp boot check: `& .\.venv\Scripts\python.exe -m uvicorn app.webapp.server:app --host 127.0.0.1 --port 8447` then `curl -k https://127.0.0.1:8447/healthz`, `…/api/units` and `…/api/energy` (loopback bypasses the token).
- Streamlit spike boot check: `& .\.venv\Scripts\python.exe -m streamlit run app/streamlit_spike.py --server.headless true`

**Pre-ship gate — one command, routes itself:** `& .\scripts\verify-before-ship.ps1`. Runs byte-compile, then the vendored ratchets below and the backend suite through `fleet_ratchets.run_ratchets` **unconditionally** (`tests -p no:cacheprovider --ignore=tests/e2e` — API smoke via FastAPI `TestClient` under `tests/api/` + unit tests over the `src/` domain logic; cloud fetchers are monkeypatched, nothing touches MELCloud/FusionSolar/Tuya/Risco; re-count with `--collect-only -q`, [`docs/platform/testing.md`](docs/platform/testing.md) § "Backend suite"), then routes **only** the browser phase.

**Ratchets.** Each is a vendored script configured by its `.fleet.toml [<name>_ratchet]` table, with baseline `.ratchets/<name-with-hyphens>.json`, run by `fleet_ratchets.run_ratchets` (`python scripts/<name>_ratchet.py` runs one alone) and fixed at the source rather than with `--allow-additions`; the rule, its exit codes and how to fix a hit are in `docs/<name>-ratchet.md`. `[test_value_ratchet]` instead runs after the tests, on `new-test-value` alone; a new test module records its baseline entry with `--allow-additions` (`docs/ratchets/testing/test-value-ratchet.md`).

- `[static_ratchet]`: `docs/ratchets/code/static-ratchet.md`. Node is a prerequisite.
- `[comment_ratchet]`: `docs/ratchets/code/comment-ratchet.md`. `docstrings` and `history_phrases` are on.
- `[docs_ratchet]`: `docs/ratchets/writing/docs-ratchet.md`.
- `[structure_ratchet]`: `docs/ratchets/code/structure-ratchet.md`. Shape `webapp-tray`; where new code goes: `docs/layout.md`.
- `[instruction_ratchet]`: `docs/ratchets/writing/instruction-ratchet.md`.
- `[doc_refs_ratchet]`: `docs/ratchets/writing/doc-refs-ratchet.md`. `allow_refs` lists the other services' ports the docs name on purpose.
- `[dead_code_ratchet]`: `docs/ratchets/code/dead-code-ratchet.md`. `allow` lists the Home Assistant setup hooks it calls by name.
- `[conventions_ratchet]`: `docs/ratchets/code/conventions-ratchet.md`. Local: `secret-compare` routes through `src/secret_compare.py`; `git-wrapper` is off, no helper.
- `[runtime_write_ratchet]`: `docs/ratchets/safety/runtime-write-ratchet.md`.
- `[usage_track_ratchet]`: `docs/ratchets/web/usage-track-ratchet.md`.
- `[ux_surface_ratchet]`: `docs/ratchets/web/ux-surface-ratchet.md`. The ids are the e2e `surface(page, "<id>")` names. `[design_lint_ratchet]`: `docs/ratchets/web/design-lint-ratchet.md`.
- `[request_budget_ratchet]`: `docs/ratchets/web/request-budget-ratchet.md`.
- `[windows_only_ratchet]`: `docs/ratchets/testing/windows-only-ratchet.md`.
- `[probe_fake_ratchet]`: `docs/ratchets/testing/probe-fake-ratchet.md`. A `MAC_NIGHTLY: unverified` line goes into the report as unverified, never passed.
- `[personal_data_ratchet]`: `docs/ratchets/safety/personal-data-ratchet.md`. `[port_host_ratchet]` (resolver `src/webapp_config.py`): `docs/ratchets/machine/port-host-ratchet.md`. `[clean_tree_ratchet]` (smoke `tests/clean_tree_smoke.py`): `docs/ratchets/machine/clean-tree-ratchet.md`.
- `[glossary_ratchet]`: `docs/ratchets/writing/glossary-ratchet.md`. Also `[security_ratchet]`: `docs/ratchets/safety/security-ratchet.md`. semgrep, pip-audit and gitleaks are isolated tools on `PATH`.
**Browser phase routing:** `scripts/classify_e2e.py` classifies the branch's changed files against the `.fleet.toml` `[e2e]` rules and runs a slice proportionate to the diff — `skip` (backend/docs/meta-only), `static` (inert asset — narrow smoke target, Chromium only), or `full` (real UI/behaviour — whole `tests/e2e`, Chromium + WebKit). Fail-safe to `full` on any mixed, unmatched, or ambiguous diff (home-automation#603, project-scaffolding#180). On CI (`$env:CI -eq "true"`) routing is bypassed and the whole suite runs on Chromium only (WebKit runs nightly on the real Mac). Each run leaves per-test seconds in `webapp/verify-progress.run.log` (`tests/_progress_log.py`) — first place to look when a gate wedges or goes red — and every browser-phase run is appended to the primary checkout's `webapp/verify-progress.log` (last 20), the `[e2e] progress_log` history `/e2e-audit` reads (#778). Install test deps first: `& .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt`.

Run the browser suite directly when iterating: `& .\.venv\Scripts\python.exe -m pytest tests/e2e` — boots its own disposable instance by default (#538), Chromium + WebKit projections; `--browser chromium` for a faster loop. To run against the tray's occupied :8447 instead, set `E2E_LIVE=1` — read-only adoption only, guarded by the vendored `tests/e2e/_e2e_live_guard.py` (a bare run with the port occupied and no flag refuses). `[e2e]` table schema: `project-scaffolding/docs/e2e-routing.md`; anti-drift guard `tests/unit/gate/test_classify_e2e.py` loads the real `.fleet.toml` and must be updated in the same PR as any new e2e-relevant directory.

## CI expectations
- No hosted workflow: `.github/workflows/` is empty. The Mac Mini nightly (`project-scaffolding`'s `nightly-mac`, this repo's `[ci.nightly]` table in `.fleet.toml`) is the one CI. It runs the WebKit e2e leg and the iOS Simulator smoke from a fresh `.venv` and the committed `config/*.sample.json` twins whenever `main` moved since the last green night, and every Sunday. **Advisory, not a merge gate**: the local gate (`scripts/verify-before-ship.ps1`) is the per-change contract, and a red night files a `ci-red-main` issue through the hub, so `/issue-finish` has no CI run to wait on.
- The `unit` leg joins once the backend suite's Windows-desktop tests carry the `windows_only` marker; until then the unit suite runs only in the local gate.

## Internal architecture
[`docs/architecture.mmd`](docs/architecture.mmd) — hand-authored Mermaid of this repo's internal structure (`fleet-config#256`). Update it in the same PR as any material structural change (new device integration, relocated automation task, moved script) — same anti-staleness contract as `.fleet.toml`'s `description`. Not auto-generated, not gate-covered; exhaustive per-file inventory: [`docs/architecture.md`](docs/architecture.md).

## This repository
Proof-of-concept for reading and controlling Mitsubishi Electric HVAC units, ahead of a **solar load-balancing automation** (shift HVAC load to match PV generation; solar-output estimates live in sister repo `pvgis`).

**Platform:** MELCloud Home (a different API from classic MELCloud) via [`aiomelcloudhome`](https://github.com/erwindouna/aiomelcloudhome); credentials in `.env`. Why classic `pymelcloud` sees zero devices: README "Platform note" (canonical — don't restate here).

**Layout:** *(directory roles + conventions; exhaustive per-module inventory: [`docs/architecture.md`](docs/architecture.md) — don't grow a per-file catalogue here or in the README.)*
- `src/devices/hvac/melcloud_client.py` — async auth + fetch + control (the shared, UI-free core). `fetch_devices()` walks buildings → air-to-air units; `set_device_state()` writes via `control_ata_unit`. Capabilities drive modes, fan speeds, per-mode temperature bounds, and the two vanes.
- `src/list_devices.py` — CLI that prints each unit's live state.
- `src/energy/` — UI-free reads, none raises: `huawei_client.py` (solar/energy flow; tries `huawei_modbus.py` first, falls back to the FusionSolar cloud) and `athom_client.py` + `circuit_prefs.py` (per-circuit CT clamps). CLIs `src/list_energy.py` / `src/list_circuits.py`. Per-module detail: [`docs/architecture.md`](docs/architecture.md), [`docs/energy/huawei-energy.md`](docs/energy/huawei-energy.md), [`docs/energy/circuits.md`](docs/energy/circuits.md). Don't break:
  - Sign split: cloud `meterActivePower` is positive when importing, Modbus register `37113` is positive when **exporting**; each source splits into `grid_import_w`/`grid_export_w` in exactly one place and the two never share a helper. PV comes from `32080` (AC output), not `32064` (DC input).
  - The cloud stays sole source for `fetch_energy_day()` and today's kWh counters (meter registers are lifetime totals and would corrupt HA's `TOTAL_INCREASING` sensors). A cloud day bucket is accepted only when `productPower + meterActivePower == usePower` (±5 W); otherwise step back.
  - The dongle tolerates one client at a time: reads are lock-serialised, the session closes every cycle, and this app is the sole collector (HA reads `/api/energy`, never the dongle). `HUAWEI_MODBUS_HOST` is a cold-start hint; a failed read re-resolves by MAC via `resolve_ip_by_mac`.
  - Athom: every channel is returned whether or not a clamp is fitted, and an empty mDNS sweep never deletes a known meter. `hidden` is presentation only — the API still returns every channel, and nothing is dropped for reading 0 W.
- `src/webapp_config.py` — webapp host/port + auth secrets (`auth_token`, plus the legacy plaintext `auth_password` checked only until `src/password.py` stores a hash); real `config/webapp_config.json` gitignored, `…sample.json` committed.
- `src/devices/hvac/display_names.py` — unit-ID → display-name overrides, persisted atomically to gitignored `config/display_names.json` (`…sample.json` committed). `src/devices/tuya/tuya_display_names.py` and `src/security/security_display_names.py` reuse its atomic load/save/set verbatim, only the path differs, so the three rename stores never diverge.
- `src/security/risco_client.py` — async, UI-free RISCO Cloud alarm core; `fetch_security_state()` returns flattened `SecurityState`, and arm/disarm/bypass go through the native WebUI command path. The cloud API exposes no per-detector battery, only a generic per-zone `trouble` boolean — don't reintroduce an aggregate low-battery flag (an unreliable proxy).
- `app/webapp/` — **the product**: FastAPI (`server.py` + `middleware.py` + `routers/`) over the same core, serving a static PWA (`static/`). `GET /api/units` → `fetch_devices()`; `POST /api/units/{id}` → `set_device_state(...)`; `GET /api/energy` → `fetch_energy_state()`. One shared row per AC unit (power on the row) + a top energy-flow tile; a per-unit instant sheet for the setpoint, mode, fan, vanes, rule, schedules and name (#881). `manager.py` (adopt-or-spawn / restart / stop for uvicorn, host/port from `webapp_config`) lives here at the canonical fleet path `app.webapp.manager` so the `projects.toml` `restart_cmd` is identical to every other tray-owned app.
- `app/tray/` — the Windows tray that owns the webapp lifecycle (`tray.bat` → `python -m app.tray`). `tray.py` (pystray icon + menu), `__main__.py` (entry); imports `WebappManager` from `app.webapp.manager`. `single_instance.py` is vendored verbatim from `project-scaffolding` — never edit per-app. `watchdog.py` is also vendored verbatim (`retry_with_backoff` wraps the initial `manager.start()` at tray boot; `BreadcrumbLog` writes tray-boot breadcrumbs to `webapp/watchdog.log` — a `pythonw`-hosted tray has no `sys.stderr`, so `logging.basicConfig()` alone discards everything). `tray_lifecycle.ps1` is never vendored per-app — `tray.bat` shells out to the shared machine-local copy fleet-config installs at `%USERPROFILE%\.claude\tray\tray_lifecycle.ps1`.
- `assets/home_assistant/home_automation_app/` — Home Assistant custom integration (#235): a thin, reusable adapter over the FastAPI `/api/*` endpoints. Exposes HVAC as `climate`, Tuya plugs as `switch`, RISCO as `alarm_control_panel` + zone `binary_sensor`, FusionSolar flow as `sensor`. Must not import `src.*` or duplicate device logic; HA is just another API client. Deployment docs: `docs/home-assistant-integration/README.md`.
- `scripts/` — `gen_tailscale_cert.py` (HTTPS via `tailscale cert` — a real Let's Encrypt leaf for the tailnet `.ts.net` name; `--check` auto-renews within 30 days of expiry), `gen_token.py` (auth; the login password is set with `python -m src.password set`, the vendored `src/password.py`), `gen_icons.py` (PWA icons; Pillow dev-only), `ha_config_sync.py` (#243 — deploy the repo-owned voice-PE HA config into the HA VM's `/config` over SSH via the Terminal & SSH add-on: `preflight`/`deploy`/`rollback`/`probe`, managed-block replace in `configuration.yaml`, timestamped remote backups, `ha core check`, guarded `--restart`; HA secrets stay live-only — only key names are verified, never values).
- `app/streamlit_spike.py` — the independent POC spike (throwaway data/debug view; shares only `src/devices/hvac/melcloud_client.py`), launched via `scripts/launch_app.bat` on :8501.

**Interacting with the Home Assistant VM — SSH first, browser only as fallback (#243).** Read [`docs/platform/home-assistant-vm.md`](docs/platform/home-assistant-vm.md) before touching the HA VM (SSH, `ha` CLI, `scp`, HA REST API, `scripts/ha_config_sync.py`, or any browser-driven HA step) — it holds the full procedure, the SSH-first order of preference, and when the browser is allowed.

**Credentials & secrets:** `MELCLOUD_EMAIL` / `MELCLOUD_PASSWORD` in `.env` (the MELCloud Home login). Repo is **public** — never commit credentials, the bearer token / password (`config/webapp_config.json`), the TLS keys (`webapp/certificates/`), or unit/room names. All gitignored.

**Security model:** where the webapp listens comes only from the vendored `src/remote_bind.py` through `app/webapp/bind.py`: remote access is on unless `webapp_config.json` sets `remote_access` false, serving every interface on :8447 over HTTPS (the tailnet Let's Encrypt certificate when `webapp/certificates/` holds one, else a self-signed leaf it makes once), and **until a password is set the app stays on loopback** and Settings says so. Every caller but this PC signs in with the bearer token — **loopback bypasses the token** (local `curl`/tests need no auth; remote needs `Authorization: Bearer` or `?token=`). Full model (cert provisioning, trusted `.ts.net` URL, no-cloudflared/no-passkey rationale): [`docs/platform/webapp-access.md`](docs/platform/webapp-access.md).

**Restart recipe:** webapp owned by the **tray** (`tray.bat` → `python -m app.tray`, on :8447, HTTPS whenever remote access is on and a password is set). No hot-reload across imported-module changes, so after editing `src/` or `app/`: **`.\.venv\Scripts\python.exe -m src.restart_check restart --port 8447` (`./.venv/Scripts/python.exe` in Git Bash; same in every shell; run it in the foreground)** — it runs this checkout's `tray.bat --restart` by absolute path (kills the old tray subtree, orphan-proof-reclaims `:8447` scoped to this repo's `.venv` by CommandLine, starts a fresh tray) and exits non-zero unless a different process serves `HEAD`. Never type the bare `tray.bat --restart`: it is not found from any shell here (by hand only `.\tray.bat` in PowerShell, `./tray.bat` in Git Bash), and Git Bash `cmd.exe /c "tray.bat --restart"` exits 0 having restarted nothing. New code is live when the served build identity matches: `GET /api/version` returns `{git_sha, built_at}` (PWA footer `Build: <sha> · <ts>`) — `git_sha` must match `git rev-parse --short HEAD` (a `/healthz` 200 alone is not enough; a stale process passes it). The 6 AC rows rendering is the secondary confirm. `scripts/webapp.bat` is the headless/dev alternative (no tray). Streamlit spike is a separate manual launch on :8501. **Automation engines** (alarm/blind schedules, presence, HVAC, wake alarms, samplers, watchdogs) start only when the launcher sets `HOME_AUTOMATION_ENGINES=1`: the tray and `scripts/webapp.bat` do, nothing else does (#876). So a worktree, design-review or manual instance runs none (its startup log says so). Never set it in `.env` (copied into every worktree; refused at boot); `docs/quick-reference.md` "Automation engines" has the deliberate per-shell opt-in.

**TLS renewal:** Let's Encrypt leaf (~90 days), renewal **automated, not calendar-driven** — both boot paths (`scripts/webapp.bat`, the tray's `WebappManager.start()`) run `scripts/gen_tailscale_cert.py --check`, re-issuing only within 30 days of expiry. One-time prereq: enable HTTPS in the Tailscale admin console (DNS → HTTPS Certificates). See [`docs/platform/webapp-access.md`](docs/platform/webapp-access.md).

See `docs/start-here.md` for setup, `README.md` for layout and usage. Before naming anything, read the fleet glossary (`docs/fleet-glossary.md`) and this repo's `GLOSSARY.md`. The glossary ratchet (`fleet_ratchets.glossary_ratchet`) in the gate fails a new use of a word either lists under _Avoid_.
