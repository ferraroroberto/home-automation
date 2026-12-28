# HVAC automation and unit names

## Custom unit names

Each HVAC unit has a factory name supplied by MELCloud (e.g. "MSZAP15VGK").
You can override it with a friendlier label — "Living Room", "Master Bedroom" —
that is shown on the unit's rows and in its sheet instead of the API name.

- Open the unit's sheet → **Name** → fill in the **Display name** field → the
  label is saved on blur (or Enter) via `PUT /api/units/{id}/display_name` and
  reflected on the rows without a page reload.
- Overrides are stored in `config/display_names.json` (gitignored — it would
  expose room names in a public repo). A template with the JSON structure is at
  `config/display_names.sample.json`:

  ```json
  {
    "12345": "Living Room",
    "67890": "Master Bedroom"
  }
  ```

  Keys are unit IDs (strings); values are the display names. The file is
  optional — a missing file is silently treated as no overrides.

## HVAC automation

The unit sheet has two optional automation pages. The rule saves as it changes
(a switch on tap, a number on blur); schedules are a dense collection whose Add
and Edit open a staged editor, where Save is the only persistence boundary:

- **Temperature rule** — a dynamic setpoint controller, not an on/off thermostat.
  The unit stays on only if you turned it on; while it is on in Cool/Dry or Heat,
  the webapp steers the unit setpoint every 15 minutes (default) to keep the
  measured room temperature near the configured room target, with a 0.5 °C
  buffer. The loop is asymmetric: while the room is still past the target it
  nudges one step at a time, but the moment the room reaches the target it jumps
  the setpoint to one degree on the satisfied side (Cool: target + 1; Heat:
  target − 1) so the unit idles immediately instead of overshooting deep and
  recovering one step at a time. Auto/Fan modes are not steered. Each target can
  have a second value for Saturday and Sunday, by the home's date; left empty,
  the weekend is the same as the weekdays.
- **Schedules** — multiple home-zone `HH:MM` entries per unit, each on its chosen
  weekdays (an entry with no `days` runs every day) or once on a `date`, after
  which it switches itself off. An entry whose stored time cannot be read is off. An entry can be a simple off event,
  or an on event that applies a full profile (mode, target temperature, fan, and
  vanes) at that time. The server works out each entry's next run (`next_fire`)
  and the summary's `next_time`, both passing over the days an entry excludes.

**Known issue — night idle-jump correlates with musty smell + buzzing.**
One unit intermittently produces a stale/musty (humidity-like) smell and a
buzzing noise at night that only stops once the setpoint is manually touched.
Likely not a control-logic defect: the idle jump above is by design
(specifically to avoid power-cycling the compressor), and the symptoms line up
with mechanical/moisture behavior *during* that idle state — an inverter
compressor/EEV hunting at minimum modulation (buzz, which any setpoint change
resolves by forcing the valve to reposition) and a coil that isn't cold enough
to actively condense/drain while the fan still moves air across it (musty
smell). Recommended next step is a physical inspection of the unit's filter,
coil, and condensate drain, not a software power-cycle override — reversing
that tradeoff wouldn't address a wet coil and risks compressor wear for no
benefit.

Rules and schedules are evaluated server-side by the tray-owned webapp, so they
work while the PWA is closed. Runtime files live in gitignored
`config/hvac_rules.json` and `config/hvac_schedules.json`; committed samples show
the shape. Existing single-schedule config files are loaded as one-entry lists. Optional `.env` knobs:

| Key | Default | Meaning |
|-----|---------|---------|
| `HVAC_AUTOMATION_ENABLED` | `true` | Master switch. Set `false`/`0` to disable the evaluator. |
| `HVAC_POLL_INTERVAL_S` | `60` | How often the evaluator checks configured rules/schedules. With no config it does not hit MELCloud. |
| `HVAC_ADJUST_INTERVAL_S` | `900` | Minimum time between dynamic setpoint nudges per unit. |
| `HVAC_BUFFER_C` | `0.5` | Room-temperature hold band around the rule target. |
| `HVAC_BOOST_SURPLUS_ON_W` | `1500` | PV surplus (watts) that starts a solar boost on eligible units. |
| `HVAC_BOOST_SURPLUS_OFF_W` | `500` | PV surplus (watts) below which a boost is eligible to end — the lower half of the hysteresis band. |
| `HVAC_BOOST_MIN_DURATION_S` | `1800` | Minimum time a boost holds once started, regardless of surplus, to avoid thrashing. |
| `HVAC_BOOST_READMIT_DWELL_S` | `1800` | Minimum time after a unit leaves boost before it can be admitted again. A unit whose own draw tips the house into import would otherwise be admitted, deficit-shed and re-admitted every few minutes; a held re-admission logs `Solar boost re-admission held for '<unit>'` once per episode. |
| `HVAC_VERIFY_ENABLED` | `true` | Verify each schedule fire against the unit's readback (see below). |
| `HVAC_VERIFY_READS_S` | `180,300,480` | Seconds after a write at which the unit is read back. |
| `HVAC_VERIFY_RETRIES` | `2` | Retries after a window in which the unit did not follow. |
| `HVAC_VERIFY_BACKOFF_S` | `60,120` | Wait before each retry (the last value repeats). |
| `HVAC_VERIFY_CYCLE_PAUSE_S` | `10` | Off-to-on gap of a power-on retry's power cycle. |
| `HVAC_VERIFY_RESUME_MAX_S` | `3600` | How long after a fire a check cut by a restart is still resumed. |
| `HVAC_IDLE_ENABLED` | `true` | Watch for a unit that reads on but is not running (see "Idle detection"). |
| `HVAC_IDLE_WINDOW_S` | `1200` | How long the fan must stay off, with the room not closing in, before a unit is flagged. |
| `HVAC_IDLE_MIN_GAP_C` | `1.0` | Minimum shortfall from the setpoint for a stopped fan to count; closer, the unit may be resting on purpose. |
| `HVAC_IDLE_MIN_PROGRESS_C` | `0.5` | Room movement toward the setpoint that counts as the unit working and restarts the window. |
| `HVAC_IDLE_COOLDOWN_S` | `3600` | Minimum gap between two idle power cycles on the same unit. |

Solar-surplus boost: a per-unit opt-in (`boost_enabled` + `boost_offset_c`, in the unit sheet's Temperature rule page) that shifts the rule's own steered target further toward comfort while PV surplus is high, then lets it relax back via the same gradual steering law once surplus drops — pre-cooling/heating to bank thermal inertia ahead of a PV drop. Inert unless the unit's temperature rule is also enabled (boost shifts that rule's target). Start/stop transitions are logged to the Activity log (`domain=hvac`, `boost_start`/`boost_stop`); a unit currently boosted shows an accent chip on its row with the signed offset actually applied — e.g. `Boost -2` while cooling, `Boost +2` while heating.

**Boost is sequenced across units, one at a time.** With several eligible units, one shared surplus reading and one shared threshold is an oscillator, not a controller: every unit would enter boost in the same tick, their combined draw can exceed the surplus and push the house into import, and — because they all started together — they would become sheddable together, shed together, and repeat. The engine therefore admits **at most one unit per settle interval**, then re-reads the *measured* surplus (which now contains that unit's real draw, so no per-unit power model is needed) before considering the next. As surplus declines, units leave one per interval in **reverse admission order** (last admitted, first shed); a unit still inside its `HVAC_BOOST_MIN_DURATION_S` is skipped rather than jumped ahead of. Sustained **import** past the fast-shed threshold is the one exception: it drops every boosted unit at once and overrides the min-duration debounce, because otherwise a herd-induced deficit would persist for the full 30 minutes. It sheds all rather than one-per-tick deliberately — there is no per-unit power model to size a partial shed with, and the solar feed runs several minutes behind, so shedding one per tick would re-decide repeatedly against the same stale reading while the house keeps importing. A unit that has just left boost, for any reason, waits out `HVAC_BOOST_READMIT_DWELL_S` before it is a candidate again, while other candidates are still admitted. On a shed the unit takes the rule's satisfied-side setpoint (target minus the idle offset when the room is already at target), the same value the steady-state rule would write on its next nudge, so the unit's display can briefly read below the target. That is the idle setpoint and is not a fault.

On admission (and symmetrically on shed) the unit's **actual setpoint is commanded in that same tick**, computed straight from the boosted target rather than the usual single 0.5 °C step — otherwise a 2 °C boost would express as ~0.5 °C per 15 minutes and take about an hour to arrive, so a sequencer measuring 5 minutes later would see no added draw and admit the whole fleet before any of it materialised. That immediate write is scoped to the transition only: a unit that is already boosted goes straight back to the normal one-step-per-`HVAC_ADJUST_INTERVAL_S` steering law. It is a **setpoint write only**; the coordinator's one power write is the switch-on of an early start (see "Solar turn on"), so it never cycles the compressor. Every decision leaves a breadcrumb in the Activity log with a distinct reason: `admitted` on `boost_start`, `shed_sequential` / `shed_deficit` on `boost_stop`, and `boost_hold` / `held_margin` when a candidate is waiting for headroom (logged once per hold episode, not once per poll).

The coordinator knobs are **fleet-wide** and edited from **Settings › Energy › Solar boost** — persisted to gitignored `config/hvac_boost.json` (committed `…sample.json` shows the shape) and re-read every tick, so a change is live with **no tray restart**. The per-unit `boost_enabled` / `boost_offset_c` stay per unit in the unit sheet; rooms are deliberately opted in one by one and that never becomes a global policy. The `HVAC_BOOST_*` hysteresis knobs above are `.env`-only (they are read once at start-up).

| Key (`config/hvac_boost.json`) | Default | Meaning |
|-----|---------|---------|
| `settle_interval_s` | `300` | Minimum seconds between two changes to the boosted set. **Floor 300**, ceiling 3600 — FusionSolar publishes on a 5-minute grid, so a shorter interval re-reads the same value and admits again before the last admission has shown up in it. The interval also has to cover the compressor's own ramp-up. |
| `admission_margin_w` | `0` | Extra watts of measured surplus, on top of `HVAC_BOOST_SURPLUS_ON_W`, required to admit the *next* unit. `0` still means "the full entry threshold is measurably spare", which is a real test because the reading already contains what the boosted units draw. |
| `hard_deficit_w` | `1000` | Sustained import (positive watts) at which every boosted unit is shed at once. |

API: `GET`/`PUT /api/hvac/boost-coordinator`.

### Solar turn on

**Solar turn on** (`early_start_enabled` on the unit's rule, next to Solar boost in the unit sheet) starts a unit ahead of its schedule when there is surplus to use. It adds no compressor cycle, because the unit was going to start later that day anyway. The rule is in `src/devices/hvac/hvac_early_start.py`. A unit is a candidate when all of these hold:

- its temperature rule and its Solar turn on are both on, and it is off and reachable;
- it is not overridden: a unit switched off against its schedule (one whose entries only ever switch it on counts too) stays off;
- its very next schedule entry switches it on, later today and within 2 hours. An off entry before that one refuses the start, since the unit would then go off and on again;
- the surplus averaged over the last 15 minutes is at least `HVAC_BOOST_SURPLUS_ON_W`. A gap of more than 5 minutes in the readings, or a webapp restart, starts the 15 minutes over;
- it has not started early yet today (home time; kept in `logs/hvac_early_start_last_fire.json`, so a restart does not forget it).

Candidates queue in the boost coordinator with the units that want boost, so one unit starts or enters boost per settle interval, and the surplus measured at that moment must also cover the entry threshold. The unit switches on with the mode, temperature, fan and vanes of the entry it pre-empts, and enters boost when its Solar boost is on.

**Falling surplus never switches it off.** The boost ends as for any other unit, and a hard deficit removes only the boost. The unit then runs at its normal target until its scheduled entry fires as usual. The start is not followed by the schedule check, which could power-cycle the unit; the scheduled entry is checked at its own time.

Each early start writes one log line, `Solar turn on: '<unit>' started early (surplus averaged <n>W), ahead of its <HH:MM> schedule`, and one Activity log row (`domain=hvac`, `early_start`) with the unit, the averaged surplus and the scheduled entry.

A rule or preset stored without the switch reads it as its own Solar boost setting, and the next save writes it out. A new rule starts with it off.

### Presets

A preset is a named copy of every AC setting: each unit's rule, solar boost and Solar turn on, its schedules (switched-off ones included) and the boost coordinator. **AC › Presets** saves the settings in use, loads, renames, overwrites, downloads, imports and deletes them. To change what a preset holds, load it, edit the units as usual and choose *Replace with the settings in use*. They live in gitignored `config/hvac_presets.json` (`src/devices/hvac/hvac_presets.py`; committed `…sample.json` shows the shape).

- **A load is all or nothing.** The presets file and the three stores are written to copies first and then put in place together; a refused write leaves the old settings in use. The engine is held between two ticks meanwhile, and any check or power cycle still running for the old plan is stopped, so nothing runs half of each plan.
- **A load can be undone.** It first keeps the outgoing settings as *Before the last load*; loading that copy swaps them back.
- **Units move at once.** An entry whose time has passed does not fire, so a load puts each unit in the state of its most recent past entry: on, off, or another mode (a one-off counts for a day). A unit already on in the right mode keeps its setpoint until its rule or its next entry moves it. The confirm page lists those units first, and each write is verified like a schedule fire. If the units cannot be read nothing is loaded; a unit that refuses its command is named, and the new plan is in use all the same. With the engine off, no unit is switched.
- **A description** says in plain words what a preset is for, why it was made and what it covers or leaves out. It is optional text of up to 1000 characters, edited in a box on the preset page, listed with the preset, and carried by export and import. Overwriting a preset with the settings in use keeps it, and it stays out of the settings hash, so editing it never marks a preset *Edited*. The automatic copy has none. Descriptions are household data: they live only in the gitignored presets file.
- **Loaded or Edited.** The preset loaded last is *Loaded* while the settings in use match it, and *Edited* after any change. One-off entries do not count, since they switch themselves off.
- **Every change is recorded** in the Activity log (`domain=hvac`): `preset_load` with the preset, the previous one and what switched, and `settings_edit` for a rule, schedule or coordinator edited on its own. Both carry the settings put in use and a short hash before and after, so a later comparison knows which plan was running when.

API: `GET`/`POST /api/hvac/presets` (a `POST` with `settings` imports an export), `GET`/`PUT`/`DELETE /api/hvac/presets/{id}` (the `GET` is the export), `GET /api/hvac/presets/{id}/switches` and `POST /api/hvac/presets/{id}/load`. An import is strict: a 400 names the field and nothing is written.

### Day plan

**AC › Day plan** draws one day of a preset, room by room, on a shared 24-hour axis and temperature scale. Viewing it changes no setting and contacts no unit. The loaded preset is chosen first; a second one can be overlaid to compare them, and the day is a weekday, a weekend day or any date from 92 days back to a week ahead.

- **Each room's plan** comes from `src/devices/hvac/hvac_day_plan.py`. The day starts where a load would find the unit, from the entry that ran last before midnight. While a rule is active for the mode, the line is the rule's target for that day (the weekend target on Saturday and Sunday), since the engine then steers the setpoint toward it; otherwise it is the set temperature the schedule applied. Where solar boost is on, a band shows the target the unit moves to while there is surplus. The on stretches are a strip under the line, and every switch is also written out under the row.
- **The expected room temperature** is, until a thermal model exists, what the room recorded on a comparable past day: the same day kind, within 92 days, with the closest daily mean outdoor temperature, read from the hourly rollups of the AC samples. The page names that day; it is a recording, not a prediction for the preset.
- **The outdoor temperature** is Open-Meteo's hourly figure for the home (`src/energy/solar/outdoor_temperature.py`), one keyless request covering the past 92 days and the coming week, kept for an hour. Without it the plan still draws, and the expected line falls back to the newest recorded day of the same kind.

- **Editing by dragging.** Edit starts a draft of the chosen preset, kept in the page only. The draft is drawn solid over the saved preset, dashed, and each schedule entry that runs that day has a handle: sideways moves the entry's time in 5-minute steps (on every day the entry runs), up or down its aim in 0.5 °C steps. The aim a drag edits is the one the line shows: the rule's target for the mode and day kind while a rule steers, else the entry's set temperature. Arrow keys move a focused handle. On release the server plans the draft with the same computation as a saved preset. **Save as preset** writes the draft as a new preset through the presets store; the original is untouched. **Load…** opens the Presets sheet's load step for it, the one path by which a preset reaches the live rules, schedules and units.

API: `GET /api/hvac/day-plan?date=YYYY-MM-DD&preset=<id>&compare=<id>`; with no `preset` it uses the loaded one. Each plan carries `units` (the stretches) and `points` (the entries that run that day, with the field that sets each one's aim). `POST /api/hvac/day-plan/draft` with `{date, settings}` (the export form) returns the same `units` and `points` for a draft; it writes nothing, and a bad draft is a 400 naming the field.

### Manual override

A unit that a person set differently from what the schedule wants now is overridden: the engine leaves its setpoint alone, and starts no solar boost or early start on it, until the unit's next schedule entry fires or someone presses **Resume**. There is no fixed duration. It works the same for every unit that a rule or an enabled schedule drives; any other unit has nothing to override. The unit's row and its sheet show a line, *Overridden · until 22:00 · Resume* (*until next schedule* when no entry is ahead), and its icon carries an accent dot.

- **What counts.** Mode and setpoint, against what the engine last wrote. Power, against the last entry that ran (or the engine's own later switch, such as an early start). Fan speed and vanes, only while a schedule entry sets them. A unit driven by a temperature rule alone has no scheduled power, so switching it on or off overrides nothing. A unit the schedule has off, that is off, is never overridden, whatever else it holds.
- **From the app** (`POST /api/units/{id}`, so Home Assistant too, the voice `ac` action and the AC-off scene): a power switch, any setpoint, or a mode, fan speed or vane the unit is not already in. The override is in force before the write goes out, so a tick already running cannot undo it. Switching the power back to where the schedule has it ends a power override.
- **From outside** (the unit's remote, the vendor app): found on the engine's minute read. A read counts only two minutes after the last write, and never while a schedule check or an idle recovery may be power-cycling the unit. A command the unit did not take, or rounded to its own step, is not an outside change. A unit first read with no record, already on or off against its schedule, counts as changed outside.
- **While it holds**, a stuck unit is still power-cycled, but with the person's own settings, and one the person switched off is not switched on. Changing it again by hand keeps the same end.
- **The end** is worked out from the current entries, so editing the schedule moves it. An entry that came due while the app was down ends it too.
- **Resume** (`POST /api/units/{id}/resume`) writes the last entry that ran (power, and for an on entry its mode, setpoint, fan and vanes), and the rule steers from there on the next tick. A refused write keeps the override. With no entry to go by it writes nothing and the rule steers again.

`GET /api/units` carries `override` per unit: `null`, or `source` (`app` / `remote`), `since` and `until`. The record lives in `logs/hvac_overrides.json`, so a restart keeps it. Each start and end is an Activity log row (`domain=hvac`, `override_start` / `override_end` with the reason).

### Schedule verification

MELCloud's `Power` readback echoes the cloud-side request, so a unit that never received a scheduled power-on still reads as on. The unit's own `ActualFanSpeed` does not echo: it reads `Off` on a stopped unit and can differ from the requested `SetFanSpeed` on a running one. After every schedule fire a background task (the tick never waits on it) reads the unit at each `HVAC_VERIFY_READS_S` offset and judges that field:

- **confirmed** — asked on and the fan turns, or asked off and the fan has stopped. Nothing else happens.
- **superseded** — power or mode no longer match the request: someone changed it since, so the check stops rather than undo it. The unit is also read once more before every retry for the same reason.
- **unconfirmed** — asked on, the fan is stopped, but the room is already at the setpoint (heat ≥, cool/dry ≤, auto within 1 °C), where idling is normal. Logged to the Activity log only.
- **not running / still running** — the unit disobeyed for the whole window. A power-on retries as a power cycle (off, `HVAC_VERIFY_CYCLE_PAUSE_S`, then the schedule's full profile), because a plain re-send leaves a unit already marked on untouched; a power-off retries as a plain re-send. The owner hears about it twice over Telegram, naming the unit as the app shows it: once when the first retry starts (*power-cycling it now*, with what was read), and once when the check ends — *running now* after a cycle that worked, or, after `HVAC_VERIFY_RETRIES` retries, an alert with the schedule time, what was asked and what was read. A cycle that fixes the unit silently would leave the owner looking at a cold room with no word from the app until it starts.
- **read failed** — no usable readback (MELCloud error, unit missing). Nothing is re-sent on an unknown state; if it lasts to the cap the alert says *could not verify*, never that the unit is stuck.

The fan stops for a few minutes after a heat start and during defrost, so the window spans eight minutes and the first decisive read ends it. Every read is an info log line and every step an Activity-log event (`domain=hvac`, `schedule_verify`, outcome `confirmed` / `superseded` / `unconfirmed` / `retry` / `failed` / `unverified`). The daily fire latch is unchanged: verification never re-fires the schedule.

A check runs for up to ~27 minutes, and a tray restart (every merge does one) inside that span would otherwise drop it with no retry and no alert. Each open check is therefore recorded in `logs/hvac_verify_pending.json` when its schedule fires and removed when it concludes; on engine start, any check whose fire is under `HVAC_VERIFY_RESUME_MAX_S` old is resumed with a fresh read window, and an older one is dropped with a warning log line.

### Idle detection

A unit can also stick with no schedule involved: it reads on, its own `ActualFanSpeed` reads `Off`, and the room stays put while the temperature rule keeps raising a setpoint the unit ignores. On every tick the engine checks each unit in Heat or Cool: a fan that stays off for `HVAC_IDLE_WINDOW_S` while the room is at least `HVAC_IDLE_MIN_GAP_C` short of the setpoint and gains less than `HVAC_IDLE_MIN_PROGRESS_C` on it flags the unit. Dry, Auto and Fan are never judged (they idle or move air on purpose), nor is an offline unit or one whose schedule check is still running — that check owns the unit until it concludes.

A flagged unit gets one power cycle in the background through the schedule retry's path (off, `HVAC_VERIFY_CYCLE_PAUSE_S`, then on with the unit's own reported mode and setpoint) and one `HVAC_VERIFY_READS_S` read window. The owner gets a Telegram message when the cycle starts, then one with the outcome: *running now* if the fan turns or the room reaches the setpoint, otherwise an alert naming the unit and what was read (or *could not confirm* when MELCloud gave no readback). The flag holds until a read shows the unit running, satisfied, off or in another mode, so a unit that never recovers is cycled and reported once, never in a loop; `HVAC_IDLE_COOLDOWN_S` also spaces cycles on a unit that keeps relapsing. While flagged, the temperature rule leaves the unit's setpoint alone and any solar boost on it is shed, and the AC row shows an `Idle` chip (the unit sheet reads *idle* instead of *heating*/*cooling*). Every step is an Activity-log event (`domain=hvac`, `idle_check`, outcome `cycle` / `recovered` / `superseded` / `failed` / `unverified`). Like the rest of the engine, detection only runs while at least one rule or schedule is enabled.
