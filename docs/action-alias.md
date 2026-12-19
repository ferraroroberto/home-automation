# Generalized action alias (Stream Deck etc.)

## Generalized action alias (Stream Deck etc.)

`POST /api/actions/{action_id}` is a single stable surface over
the existing per-device-family endpoints, for an external trigger (a physical
Stream Deck button, or
anything else later) that just wants "run this named thing" without knowing
each domain's own path/id shape (`device_id`s, per-domain request bodies).
It carries the same bearer-token requirement as every other API route
(loopback exempt, remote needs `Authorization: Bearer <token>` or `?token=`).

```powershell
curl -X POST https://<host>:8447/api/actions/alarm_disarm -H "Authorization: Bearer <token>"
```

Registered actions:

| `action_id` | Effect |
|-------------|--------|
| `alarm_arm` / `alarm_disarm` / `alarm_partial` / `alarm_perimeter` | Same as `POST /api/security/{action}` — wraps `control_system()` with the same manual-action side effects (presence-engine `note_manual_alarm_action`, `alarm.jsonl` activity entry). |
| `plug_on` / `plug_off` | Toggles the Tuya plug bound in `config/quick_actions.json` (`plug_device_id`, gitignored — see `config/quick_actions.sample.json`) via `set_switch()`; there is no UI for re-pointing it, edit that file directly if the bound device changes. |
| `ac_on` / `ac_off` | Turns one room's MELCloud unit on/off via Home Assistant's own `climate.<room>` entity, using `climate.set_hvac_mode` (`hvac_mode: "cool"` / `"off"`) — `climate.turn_on`/`climate.turn_off` return HTTP 500 on this integration, see note below. |
| `ac` | Sets air-conditioning units through MELCloud (`set_device_state`) by arguments in the JSON body: `target` (required: `all`, or one unit by its room name — the display-name override, else the unit's own name; case and spacing ignored), `power` (`on` / `off`), `mode` (one of the unit's modes, case ignored) and `temperature` (°C). `power`, `mode` and `temperature` are optional but at least one is needed; a left-out one is not touched, except that a `mode` or `temperature` with `power` left out also switches an off unit on (an explicit `off` stays off). An unknown or shared room, an unsupported mode, a temperature outside the unit's range for the mode (the mode asked for, else its current one) or off its step, a bad type, an extra argument or a missing `target` is a 422 that lists the valid choices, and with `all` one unit that cannot take the setting stops the whole group before any write (`src/devices/ac_targets.py`). The response carries `target`, the names written, and `changed` / `failed` counts; every unit failing is a 502. Unlike `ac_on` / `ac_off`, it needs no Home Assistant. |
| `blinds` | Raises, lowers or stops blinds by two arguments in the JSON body: a required `action` (`up`, `down` or `stop`, mapped to `open`, `close` or `stop`; there is no default, so a call that names no direction moves nothing) and a `target`: `all` (every blind), `kitchen` (the ids bound in `config/quick_actions.json` as `kitchen_blind_device_ids`, a list; gitignored), or one blind by its name (the display-name override, else the device's own name; case and spacing ignored). It runs `move_blinds(<mapped action>, ids)`, then the same retry-in-background settle and Tuya snapshot invalidation as a tap on the Blinds card. An unknown or shared name, a missing `target`, a missing or unknown `action` (the 422 lists `up, down, stop`) or any other argument is a 422 that lists the valid values and moves nothing (`src/devices/blind_targets.py`). The response carries the mapped `action`, `target` and `moved` / `failed` counts; every blind failing its first attempt is a 502, since a spoken "done" would be wrong. `kitchen` with its key unset is a 503 naming it. |

Each call also records one `domain="action"` telemetry event (`GET /api/activity?domain=action`) tagged with the caller's `X-Automation-Source` header (any short token — this endpoint accepts values beyond the security router's fixed `ha`/`voice-pe` set, since it's meant for arbitrary future external triggers; an absent header records as `external`). This is what makes an action-endpoint call distinguishable from the same device being driven through its own webapp-UI endpoint, which never writes this domain.

`config/quick_actions.json` is read once at webapp start, so editing it needs a `tray.bat --restart`. If the file is absent or a key is unset, the webapp logs a warning at boot naming each missing key (never the values), and the affected actions return a 503 until it is fixed.

An action takes its arguments as a JSON object body (`{}` when none is sent); a body that is not a JSON object is a 422. Unknown `action_id` → 404. Adding a new action is "add one registry entry" in `app/webapp/actions_registry.py` — a handler that wraps one already-existing device call — not a new endpoint. The entry also needs its one-line voice wording in `DESCRIPTIONS`, beside it; a test fails without it.

## Voice capability manifest

`GET /api/capabilities` publishes every registered action to app-launcher's voice connector, under the fleet contract recorded in project-scaffolding's architecture decisions ("Apps publish a capability manifest"): `{"contract": 1, "domain": "home", "capabilities": [...]}`. Each action is one `write` capability, a `POST` to `/api/actions/{action_id}`, described by its `DESCRIPTIONS` line. Its `args` is a JSON Schema: no properties for most actions, and for an action listed in `ARG_SCHEMAS` a schema built on each read, so `blinds` and `ac` each declare a required `target` string whose description names the valid targets as of now (`blinds` also declares a required `action` enum) (`ac` also lists the modes and the temperature range per mode, read through the shared units snapshot; when the units cannot be read the schema publishes without those lists). The connector validates the arguments against it and sends them as the JSON body, so a new parameter needs no connector change. Parameterised actions share one shape: a single `target` string naming what the action acts on. The `[capabilities]` table in `.fleet.toml` is how the connector finds this app. It exposes the actions as `home_list_actions` and `home_run_action`, keeps every write behind its armed window and spoken read-back, and sends `X-Automation-Source: voice`, so the activity log records voice as the actor. A new action reaches voice with no connector change.

> **`ac_on` / `ac_off`.** These two predate the `ac` action and stay for callers that use them: they switch one fixed unit through Home Assistant, which already exposes one `climate.*` entity per room via its own independent MELCloud integration (separate from this repo's), reachable via `HomeAssistantClient.call_service()`. `climate.turn_on`/`climate.turn_off` (the generic HA services one would reach for first) return HTTP 500 on this integration (verified against the real device), so `ac_on`/`ac_off` use `climate.set_hvac_mode` instead — a fixed target mode per direction (`cool` for on, `off` for off; see `_AC_ON_MODE` in `app/webapp/actions_registry.py`), not a "restore the last mode" — good enough for a single fixed Stream Deck button, not a full climate control surface. Only one room's unit is wired; the other five rooms — each with their own `climate.<room>` entity — are reachable the same way if a future action needs them — add a registry entry, no new integration required.
