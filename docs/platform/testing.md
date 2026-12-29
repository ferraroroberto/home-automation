# Testing

## Tests

Two suites, both run with the same interpreter and `pytest`. One pre-ship gate
command runs both and routes the browser suite proportionately to the diff:

```powershell
& .\scripts\verify-before-ship.ps1
```

Byte-compiles the repo, then runs `fleet_ratchets.run_ratchets` unconditionally: every
ratchet enabled in `.fleet.toml`, then the backend suite inside the runtime write
probe. All of them run before the verdict, and a stage that exits 3 is NOT
CONFIRMED and fails. The gate then
classifies the branch's changed files against `.fleet.toml`'s `[e2e]` table
(`scripts/classify_e2e.py`, vendored byte-identical from `project-scaffolding`)
and runs a browser slice proportionate to the diff: a backend/docs/meta-only
change skips the browser suite entirely, an inert static asset gets a narrow
Chromium-only smoke check, and any real UI/behaviour change (including a
change to the e2e harness itself) gets the full Chromium + WebKit run. Any
mixed, unmatched, or ambiguous diff fails safe to the full suite — routing
never narrows coverage on uncertainty. On CI the full suite always runs, on Chromium only.
The gate's last stdout line is `GATE-RESULT: PASS` or `GATE-RESULT: FAIL` on every path, so a caller that must pipe it asserts on that line instead of the pipe's exit code (`tests/unit/ratchets/test_gate_result.py`).

The gate records the backend suite's run in a machine-local ledger (`scripts/unit_ledger.py`) and then runs the test value ratchet (`fleet_ratchets.test_value_ratchet`, `.fleet.toml` `[test_value_ratchet]`) with `--rules new-test-value`: a test module new in the diff has to show its value, for example by covering a line no other module covers. A new module also records its entry in `.ratchets/test-value.json` in the same change, with `--update-baseline --allow-additions`. The weekly burst (`scripts/run-weekly-burst.bat`, a scheduled job) runs the suite in a fresh clone and rebuilds the coverage map the ratchet reads; the ledger, map and burst results sit in the `test-value` folder of this app's runtime-data directory. Rules and exit codes: [`test-value-ratchet.md`](../ratchets/testing/test-value-ratchet.md).

The static ratchet (`fleet_ratchets.static_ratchet`, vendored byte-identical from
`project-scaffolding`; `.fleet.toml` `[static_ratchet]`) compares the tree with
the committed `.static-ratchet-baseline.json` and fails on any duplicate block
(jscpd through `npx`, so Node must be installed), unused import/variable
(ruff `F401,F841`) or ruff bug (`B`) / security (`S`) finding (`S113` strict) that
is not already in it. Existing debt is baselined, so the
count can only go down; shrink the baseline in the PR that removes debt with
`python -m fleet_ratchets.static_ratchet --update-baseline`. A detector that cannot run
(no `npx`, no network on the first `npx`, ruff missing) exits 3, which the gate
reports as NOT CONFIRMED and fails, never as a pass.

The docs ratchet (`fleet_ratchets.docs_ratchet`, vendored byte-identical from
`project-scaffolding`; `.fleet.toml` `[docs_ratchet]`) enforces the README and
docs convention: docs state what is true now and why. It fails when the root
`README.md` passes 40 KiB or its baselined size, and when `README.md` or any
`docs/**/*.md` file holds more history markers than
`.docs-ratchet-baseline.json` records for it: an issue reference, a dated
heading or a changelog heading (fenced code, URLs and link targets do not
count). Existing markers are baselined, so each file's count can only go down;
lower the baseline in the PR that rewords a doc with
`python -m fleet_ratchets.docs_ratchet --update-baseline`, and prefer a present-tense
sentence to `--allow-additions`. It reads the whole tree and is never
path-routed. Exit 3 (git or a doc unreadable, a fence that never closes) is
NOT CONFIRMED and fails, never a pass.

There is no hosted CI. The Mac Mini nightly (`project-scaffolding` nightly-mac)
is the repo's one CI: it builds a fresh `.venv` from the requirements files on
the real Mac, checks out only committed files with each `config/*.sample.json`
copied to its live name, and runs the WebKit/iPhone e2e projection plus an iOS
Simulator smoke whenever `main` moved since the last green night and every
Sunday. It needs no secret, and no test reaches a real device, camera, calendar
or push service. The local gate is the per-change contract; a red nightly files
a `ci-red-main` issue. To reproduce a clean-machine red locally, run the suite
from a checkout that has only the sample config files.

Every gate run writes a per-test progress log: phase markers from the script,
plus a `START`/`DONE (<s>)` line per browser test and a traceback excerpt under
each `FAILED` line from the `tests/_progress_log.py` pytest plugin. The live
run goes to `webapp/verify-progress.run.log` in the checkout running the gate
(it names the active test if a run wedges). Every run that reached the browser
phase is then appended to the **primary** checkout's
`webapp/verify-progress.log`, keeping the last 20, whichever worktree it ran
in. That history is the timing source `.fleet.toml` `[e2e] progress_log`
declares for fleet-config's `/e2e-audit`, which ranks the suite by seconds and
reads its red history from it. Both files are gitignored.

### Backend suite — fast, no network or browser

A Python-level layer under `tests/` (excluding `tests/e2e/`) exercises the real
backend in-process:

- **API smoke** (`tests/api/`) drives `app.webapp.server:app` with FastAPI's
  `TestClient` (presenting as a loopback caller, so the bearer gate is bypassed
  exactly as it is for local probes). It asserts `/healthz`, `/api/version`, and
  `/` answer, and that `/api/units` + `/api/energy` flatten their fetched data —
  with the cloud fetchers **monkeypatched**, so it never calls
  MELCloud Home / FusionSolar / Tuya / Risco.
- **Unit tests** cover the `src/` domain logic, one module per concern —
  presence (client, engine, automation, refresher), the network stack, cameras,
  Tuya, UPS, voice, telemetry, tariff and energy history, `ha_config_sync`,
  push notifications, PV forecast and the rest — driving the real code against
  `tmp_path` fixtures with every cloud fetcher monkeypatched.

The suite leaves no ports in `TIME_WAIT`, which matters on a box shared with the
live apps. Each Windows event loop builds a loopback socket pair, so
`tests/conftest.py` makes the pair close with a reset. The API `client` also runs
every request on one shared loop (not entered, so the app's lifespan stays off),
and `tests/api/conftest.py` cancels leftover tasks and clears cookies after each
test.

No test can move a real device. `tests/conftest.py` sets
`HOME_AUTOMATION_NO_ACTUATE=1` at import (the e2e boot sets it too), and every
device write calls `src/devices/actuation_guard.py`'s `refuse_if_blocked()` first, so a
test that forgets to fake a device raises `ActuationBlocked` instead of opening
the blinds or disarming the alarm. An autouse fixture also points the Tuya
`devices.json` and the blind alarm, schedule, timing and position stores at temp paths. A test
that hands a write function its own fake device, session or client lifts the
guard with the `device_writes_allowed` fixture; `tests/unit/devices/test_actuation_guard.py`
proves each write function refuses before any socket or subprocess call.

No test can read one either, from inside its own process. `tests/conftest.py`
installs `watch_off_host()` (`tests/e2e/_isolation.py`), which refuses every
connection, datagram and `getaddrinfo` lookup that is not loopback, and fails the
test that tried: product code treats a refused device as unreachable, so the
refusal alone would pass unseen. Fake the read the failure names. On Windows the
watch also wraps asyncio's Proactor, whose overlapped I/O raises no audit event.
Child processes (`ping`, `netsh`, a spawned server) are not watched.

No test writes the live logs. The app attaches `webapp.log`, `auth.log` and
`slow-requests.log` when it is built, so `tests/conftest.py` points
`HOME_AUTOMATION_LOG_DIR` (read by `src/runtime_files.py`) at a temp folder,
which spawned servers inherit; `tests/unit/webapp/test_live_log_isolation.py`
fails if a handler reaches the checkout's `webapp/`. A new log file takes its
path from `src.runtime_files.log_path`.

Together that is ~1,170 tests across 93 modules. Treat the number
as indicative and re-count rather than trusting it — add `--collect-only -q` to
the run command below.

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
& .\.venv\Scripts\python.exe -m pytest tests -p no:cacheprovider --ignore=tests/e2e
```

### Browser E2E suite

A Playwright browser-E2E suite lives in `tests/e2e/`. It boots the real
webapp — always its **own disposable instance**, with the energy sampler off;
if the configured port is already taken it *refuses* rather than
adopting whatever is there, unless `E2E_LIVE=1` explicitly opts in (see
`tests/e2e/_e2e_live_guard.py` and CLAUDE.md) — and drives the PWA, **stubbing
`/api/units`, the `/api/energy*` endpoints, and `/api/tuya*` with fixtures** (one module per area under `tests/e2e/fixtures/`) so
it never touches the live cloud, the LAN, or actuates real HVAC. Coverage
includes the Home/AC/Energy/Devices tab navigation, the Home AC summary, an
Energy-tab render (hero numbers + charts), and the Devices tab (metered-plug
watts, a switch round-trip, cover controls, light controls, and an offline
device). Runs in two
projections — Chromium desktop + WebKit on an iPhone 14 (except the Chromium-only
modules below).

**The instance sees none of the household's configuration.** Its config root
(`HOME_AUTOMATION_CONFIG_DIR`, resolved by `src/runtime_files.py` for `config/` and
the root `devices.json`) is a per-run temp folder seeded from the
`config/*.sample.json` twins; every variable `.env` or `.env.example` names is
dropped from what it inherits; and `load_dotenv` is off
(`PYTHON_DOTENV_DISABLED`). It serves under an audit hook
(`tests/e2e/_isolation.py`): any open, rename, create or delete of the checkout's
`.env`, `devices.json` or a non-sample file under `config/` fails the run at
teardown, naming the file, and a missing watch report is NOT CONFIRMED, never a
pass. Both suites' own test process is held to the same files by
`tests/conftest.py`: a test that changes one fails, naming it. `tests/unit/harness/test_e2e_isolation.py` holds the environment, the hook and
every store's default path without a browser. A new store takes its default path
from `src.runtime_files.CONFIG_DIR`. mDNS discovery needs no configuration, so the
same wrapper switches it off (`block_lan_discovery`): the instance finds no Elgato
light or circuit meter on the LAN and reads none. The UPS, the search engine
(Docker) and the PC-fleet hub answer invented readings (`pin_host_reads`), and
every database is created empty at boot (`seed_databases`), so a screen reads the
same on every run. Public weather still answers for real.

**Parallel workers.** The gate runs every tier but the static smoke on 4
pytest-xdist workers (`-n 4 --dist loadgroup`; `E2E_WORKERS` overrides the count,
`0` or `1` is serial, and `E2E_LIVE=1` is always serial). Each worker is a pytest
process with its own disposable instance, so the harness keeps apart what one
process could own alone: the port (a worker takes only ports whose remainder by
the worker count is its index), `webapp/e2e-autoboot-gw<N>.log`, and every
database. The controller alone writes the progress log (report lines tagged
`[gwN]`; a worker's own breadcrumbs wait in `<name>.gw<N>.log` until it folds
them in), runs the browser-helper sweep and the wedged-helper count, and refuses
an occupied port before a worker starts. `test_browser_isolation.py` carries an
`xdist_group`, because its ledger needs both projections in one process.
`tests/unit/harness/test_e2e_parallel.py` pins these. A test that is red on workers and
green serially shares state: fix that rather than re-running. The Mac nightly runs
serially.

Measured over three runs of the full suite on a box shared with other lanes:
106–111 s on 4 workers (81–86% mean CPU) against 290 s serial (55%) the same hour,
and peak host `TIME_WAIT` 735–1261 against 850, of 16384 dynamic ports.

**No write reaches the server.** A write that got through could still move a
device found without configuration. An autouse context route (`fixtures/stubs.py`) sits under
every page stub: any `POST`, `PUT`, `PATCH` or `DELETE` under `/api/` that no
stub answered is refused and fails the test, naming the method and path. Stub
each write a test makes; the usage log's posts are the one exception, answered
there. A `GET` no stub answers is served by the instance.

Test modules are scoped **one per feature area** — `test_tabs.py` is pure nav
and tab switching, while tab content lives in
`test_home_tab.py`, `test_home_assistant.py`, `test_ac_tab.py`, `test_energy_tab.py`,
`test_security_tab.py`, `test_cameras.py` and `test_presence.py`. `tests/e2e/_app.py`
holds the shared openers the feature modules use: `boot_home()`, and `boot_ac()`
for the AC tab. A flow whose module nears the file-size limit keeps some steps
in a `_<area>.py` module beside it (`_ac_day_plan.py` for the AC day plan),
still run by the one flow test.

**One test per flow.** The fleet budget is fewer than 15 browser tests per
repo; this app has more distinct surfaces than that, so each surface holds one
test — a *flow* — and the scenarios it used to hold are its **steps**.
`tests/e2e/_flow.py`'s `run_flow` runs a flow's steps in order on one page. A
step is a plain `_name(page, base_url, <fixtures>)` function, written exactly
as a test would be. Between steps the runner returns the page to what a new
test sees: a blank page, this origin's storage and the cookies cleared, every
route and init script added since removed, the always-on stubs
(`fixtures/stubs.py`) reinstalled, and the starting viewport and media
emulation restored. Data fixtures (`sample_*`) reach each step as a fresh copy.
A failing step's name is on the error, and the flow stops there.

A new scenario is a new step in its module's flow, not a new `test_` function.
Steps run as follows:
- A step marked `@pytest.mark.chromium_only` is skipped on WebKit, and a flow
  whose steps are all marked carries the mark itself, so it is deselected there.
- A step that takes an extra argument (a theme, a width) is passed
  `(step, {"theme": "dark"})`.
- `page.clock.install()` cannot be undone, so the steps that install the clock
  are the **last** steps of their flow, and the flow carries `own_context`.
- A module-level fixture that installs routes runs once per test, so a flow
  passes the same call as `run_flow(..., per_step=...)` to repeat it before
  every step.
- `tests/unit/harness/test_e2e_flow.py` pins the reset, the fresh-fixture copies, the
  WebKit skip and the step name on a failure.

**Loopback sockets.** Every closed TCP connection to the app leaves an (ephemeral
port, app port) pair in TIME_WAIT for minutes, and Windows fails a `connect()`
that lands on one with `net::ERR_ADDRESS_IN_USE` instead of trying another port, so
a run that opens many connections (or a second gate on the same host) fails a
page that is fine. The harness keeps its share small:
- **A context outlives its test** (`tests/e2e/_shared_context.py`). `context`
  (which `page` builds on) is one context per distinct context arguments per
  projection, reset after every test: pages closed, routes, cookies and
  permissions cleared, the app origin's local storage and service workers
  cleared (through a routed scratch page, so the reset opens no socket). A test
  with its own `browser_context_args` (a phone viewport) gets its own context by
  that key. The reset cannot undo **context-level** state, so a test that
  installs the page clock carries `@pytest.mark.own_context` (a fresh context,
  closed afterwards); `tests/unit/harness/test_e2e_shared_context.py` fails a test
  file that installs the clock without it. A reset that raises discards the
  context. `test_shot_baseline.py` leases its pinned variant contexts from the
  same pool (`LeasingBrowser`), so the four screens of one variant reuse its sockets.
- **The server already speaks keep-alive**, and the harness's own client is one
  `/healthz` readiness poll per boot, so there is no per-request client to pool.
  The serve-from-disk route of the scaffold's `_loopback.py` does not apply: the
  suite tests its own server.
- **A drained pool is named** (`tests/e2e/_port_pool.py`). A failure carrying
  `ERR_ADDRESS_IN_USE` (or Playwright's Node-side `connect ENOBUFS`) leads with
  `PORT POOL EXHAUSTED`, and the run ends with a section of that name listing the
  tests: wait a few minutes and re-run, don't debug the page.
  `tests/unit/harness/test_e2e_port_pool.py` pins both in a child pytest.
- **Measure before cutting more.** Sample `netstat -ano -p tcp` once a second
  through a full run and count the distinct loopback `TIME_WAIT` pairs whose
  server end is a port that began listening during the run (the host's other apps
  add their own pairs on their own ports). The run summary's `shared contexts:`
  line says how many contexts were created for how many tests. Never touch the
  dynamic port range or `TcpTimedWaitDelay` to make room.

**Design inventory.** `tests/e2e/_surface.py` is the
vendored `surface(page, "<tab>.<surface>")` call: inert in a normal run, but when
`/design-review <this app> --e2e` (or `measure --e2e`) sets
`DESIGN_SURFACE_CAPTURE` it screenshots and inventories the open surface in both
themes. Call it directly in the test body, after the assertions and any `shot()`,
in the first test that opens each dialog, sheet or state; the name is unique per
app. In capture mode the vendored hook deselects every test without a `surface(`
call. The walk runs on `scripts/design_review_synthetic.py`, a disposable webapp
with the suite's isolated environment and pinned reads (above), never the tray;
it also answers each unconfigured device source empty (`SETTLED_READS`), so no
failure toast is caught mid-flight. A surface captured while a background read is
still out waits for it (`wait_reads_settled`), and one the toast is not part of
hides it (`hide_toast`). `pytest tests/e2e --e2e-autoboot` boots the suite's own
disposable instance even while the tray owns this checkout's port, which the
live-instance guard would otherwise refuse.

**Screenshot baseline.** A move-only change (a stylesheet split, a markup move) must
not change a pixel, and the gate proves it instead of asking for a look on a phone.
`tests/e2e/webapp/test_shot_baseline.py` captures the home, AC, energy and security tabs and the AC day plan at
phone (390x844 at scale 3) and desktop (1280x900), light and dark, through the
vendored `tests/e2e/_shot.py` (pinned clock, time zone and locale; Chromium only) into
the committed `tests/e2e/shots/`. The last gate stage, `scripts/shot_baseline.py`
(config: `.fleet.toml` `[shot_baseline]`), compares what the run recaptured with the
committed PNGs, fails on a visible change naming the shots, and restores the tree, so a
verification run leaves no rewritten PNG behind. Exit 3 is NOT CONFIRMED and fails.

- The shots hold fixture data only. The booted app answers some reads from the
  sample config, this machine or the internet, so the test stubs those
  (`_MACHINE_STATE`: build version, weather, cameras, reminders, wake alarms, UPS, presence
  automation); a screen that adds such a read adds its stub, or its shot would carry
  this machine's state into the public repo.
- Every screen waits for the build readout's restart underline before it leaves home
  (`_open_app`): the underline arrives with the `/api/restart` answer, and one that lands
  just after a tab switch is anti-aliased differently.
- The baseline is this machine's rasteriser, so the gate skips the comparison on CI.
- A drift is either an intended UI change (re-baseline) or something unpinned on screen
  (fix the capture). Never widen a band or allowlist a shot to get green.
- Re-baseline a deliberate UI change in the same PR: run
  `& .\.venv\Scripts\python.exe -m pytest tests/e2e/webapp/test_shot_baseline.py --browser chromium`,
  review `git diff --stat -- tests/e2e/shots` and the moved images, then
  `git add tests/e2e/shots` and commit them with the change.

A full run executes 62 nodes (84 collected, 22 WebKit nodes deselected) from 29 tests in 6m08s,
measured on a box shared with other lanes. `test_design_conformance.py` runs the viewport × theme matrix below as
steps of one test. CLAUDE.md tracks this as a runtime budget, not a fixed test-count cap.

Modules named in `CHROMIUM_ONLY_MODULES` (`tests/e2e/conftest.py`) run on
Chromium only: they assert DOM state, request wiring or copy, with no layout,
touch-target, nav, safe-area or phone-width check. Add a module there only when
that holds for every test in it; a module with even one layout test, and the
boot canary and login, stay on both projections.

A module that mixes DOM-state tests with a layout test (`test_network.py`,
`test_presence.py`) marks the DOM-state ones with `@pytest.mark.chromium_only`
instead: the same deselection, applied per test. A test that checks
geometry, touch targets, overflow, phone width or engine-specific behaviour
(the streamed voice recorder in `test_home_assistant.py`) keeps WebKit.

To make a panel's loading state observable, hold its read with
`tests/e2e/_app.py`'s `hold_reads()` and release it once the loading state is
asserted. Don't add a fixed delay: every test would sleep through it, and a
loaded machine can outrun it. To test anything that waits on a poll interval,
drive it with `page.clock` instead of waiting it out, and the same to prove that
nothing happens after an action: install the clock, then `run_for` past the
window. A clock jump covers timers only, so wait for a response in flight with
`expect_response` first. The one fixed wait is the boot canary's in
`test_smoke.py`: it runs on the real clock and covers reads still in flight.

Rendered-geometry design checks (44px effective touch targets, non-overlap,
horizontal overflow, live Chart.js tick/cue config) go through
`tests/e2e/_geometry.py` — vendored **byte-identical** from
`project-scaffolding/tests/e2e/_geometry.py` (like `app/tray/single_instance.py`;
never fork it, upstream changes first). It also ships `assert_unpainted` (a row verb
draws no fill, border or shadow at rest, in both themes), which the row-verb tests call.
`tests/e2e/webapp/test_design_conformance.py` runs
the helper's 320/390/430/772px × light/dark matrix against the home view,
driving the theme through the app's own `home-automation.theme` localStorage <!-- term-app-exempt: this app's fixed identifier -->
boot path with a per-leg check that the theme actually applied.

Leaked browser helpers are reclaimed by `tests/e2e/_browser_sweep.py` — vendored
**byte-identical** from `project-scaffolding/tests/e2e/_browser_sweep.py` (never
fork it, upstream changes first), wired as `pytest_sessionfinish` in
`tests/e2e/conftest.py` with this checkout as the only call-site argument. After
every session it classifies each WebKit helper process and tree-kills only those
that are really running, genuinely orphaned (dead parent, checked against PID
reuse) **and** whose working directory sits under this checkout — the leak that
otherwise pins the directory and makes a later `git worktree remove` fail as an
unexplained "busy". Everything else gets its own verdict instead of a kill: an
already-exited-but-handle-held `zombie` (unkillable, harmless, never a gate
failure), a live-parent session, a sibling checkout, or an unreadable cwd.
Killing by image name alone stays forbidden, so Chromium is deliberately out of
the sweep set. The run prints a one-line `[e2e] browser sweep (scope …): …`
verdict breakdown; it can also be run standalone before removing a worktree:

```powershell
& .\.venv\Scripts\python.exe tests\e2e\_browser_sweep.py ~/.fleet/root/<repo>-wt-1 --dry-run
```

The sweep's `wedged:out-of-scope` count is host-wide and cumulative: it holds
every earlier run's unkillable residue. So the session also snapshots the
wedged helpers at start and prints `[e2e] browser helpers newly wedged during
this run: N` (`UNKNOWN` when the state can't be read). The gate repeats it as
its own `[INFO]`/`[WARN]` line, advisory and never part of the PASS.
That line, the sweep summary and any teardown-watchdog firing
(`teardown watchdog fired: browser.close() [webkit] …`) all land in the
progress log, so a wedge can be diagnosed from the gate log alone. The count
is host-wide, so a concurrent gate in another checkout can add to it.

**Read that `zombie` count as "not inspected", not "harmless".** The
sweep infers "already exited" from `GetExitCodeProcess`, and a helper
force-killed by the teardown watchdog can wedge *inside* termination: the exit
code is set, so `taskkill` answers "no running instance" — but `GetProcessTimes`
reports no exit time, a thread is still alive, and the **cwd handle is still
held**. Such a helper is unkillable *and* still pinning whatever directory it
ran from, which leaves empty, undeletable worktrees. So
the sweep is defence in depth, not the protection:

- **The protection** is that the Playwright driver is started from `%TEMP%`
  (`_neutral_driver_cwd` in `tests/e2e/conftest.py`). Every browser and helper
  inherits the driver's working directory, so none of them ever roots in this
  checkout and a wedged one pins a directory nobody wants to delete.
  `tests/e2e/webapp/test_browser_isolation.py` pins that arrangement.
- **The remedy**, if something pins a directory anyway, is
  `scripts/unpin_directory.py` — no reboot needed. It closes the wedged
  holder's cwd handle, and refuses outright when the holder is alive:

  ```powershell
  & .\.venv\Scripts\python.exe scripts\unpin_directory.py ~/.fleet/root/<repo>-wt-1
  & .\.venv\Scripts\python.exe scripts\unpin_directory.py ~/.fleet/root/<repo>-wt-1 --close
  ```

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
& .\.venv\Scripts\python.exe -m playwright install chromium webkit
& .\.venv\Scripts\python.exe -m pytest tests/e2e                       # both projections
& .\.venv\Scripts\python.exe -m pytest tests/e2e --browser chromium    # faster dev loop
& .\.venv\Scripts\python.exe -m pytest tests/e2e -n 4 --dist loadgroup  # as the gate runs it
```
