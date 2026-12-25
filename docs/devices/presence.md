# Presence

## iCloud Find My presence source

Apple Find My is the presence **read** path: a per-account diagnostic locate for every configured Apple Account, It is display-only and never changes an alarm decision. The **write** path — what actually triggers presence automation — is the iOS Shortcuts webhooks documented in the next section. There is no official Find My API, so this repo reads iCloud's web Find My surface through `pyicloud`.

Config in `.env`:

| Key | Meaning |
|-----|---------|
| `ICLOUD_EMAIL` | Apple Account email. |
| `ICLOUD_PASSWORD` | Apple Account password. |
| `ICLOUD_SESSION_DIR` | Optional session/cookie cache directory. Default: `webapp/icloud_session`. This contains live Apple auth material and is gitignored. |
| `ICLOUD_EMAIL_2` / `ICLOUD_PASSWORD_2` | Optional **second** Apple Account. Both must be set to activate it. |
| `ICLOUD_SESSION_DIR_2` | Optional session/cookie cache for the second account. Default: `webapp/icloud_session_2` (gitignored). |
| `PRESENCE_HOME_RADIUS_M` | Radius around `config/location.json` used to classify located devices as home or away. Default: `200`. Shared by every account. |

Run the smoke command:

```powershell
& .\.venv\Scripts\python.exe -m src.list_presence
```

On a brand-new session (no cached session token at all) Apple may require 2FA during the fetch. If the command reports that, approve the sign-in on a trusted Apple device and rerun with the displayed code — targeting the account, since 2FA is per Apple ID:

```powershell
& .\.venv\Scripts\python.exe -m src.list_presence --account 1 --2fa-code 123456
```

For the routine case — an existing session whose ~30-day **browser trust** has lapsed — use the app's Security → People → **Accounts** sheet or `--renew-trust` instead (see *Renewing iCloud browser trust* below); the two-run `--2fa-code` dance cannot renew trust there.

The CLI prints each visible Find My entity's name, model/class, coordinates, accuracy, last-seen time, battery, and distance from `config/location.json` when the home location is configured. The app also exposes the same read as `GET /api/presence` and renders a **People** group in the Security tab: the home / away counts, one row per person (tap for the person sheet with map, name, role and Hidden), and an **Accounts** row for the iCloud accounts. Do not commit Apple credentials, session cookies, person names, coordinates, or location dumps; this repository is public.

**Two accounts for two phones.** Apple's Family Sharing only ever returns the configured account's own devices plus family members who share their location with *that* account's family group, so a phone on a different Apple ID never appears no matter how the read is normalized. Set the `ICLOUD_EMAIL_2` / `ICLOUD_PASSWORD_2` pair (with an optional `ICLOUD_SESSION_DIR_2`) to authenticate that phone's own Apple ID as a second account; its Find My devices are merged into the same `GET /api/presence` snapshot. 2FA is per Apple ID, so trust each account's session separately by targeting it explicitly — `--account 1` / `--account 2`:

```powershell
& .\.venv\Scripts\python.exe -m src.list_presence --account 2 --renew-trust
```

With no `--account`, the CLI lists every configured account in turn. A single account needing 2FA (or hitting a login error) does not blank the other account's cached entities — the healthy account still populates the snapshot, and the diagnostics report a per-account `accounts[]` breakdown plus a `partial` top-level `reason`.

**Re-authenticating after a login failure.** `GET /api/presence` diagnostics (`reason`) tell you what broke: `2fa_required` (Apple refused the Find My fetch for that account — rerun the 2FA smoke command above; a merely *untrusted* session that still serves devices is reported healthy, see *Health is the fetch* below), `not_configured` (`.env` is missing `ICLOUD_EMAIL`/`ICLOUD_PASSWORD`), `terms_required` (Apple holds the account until its holder accepts updated iCloud terms: sign in as that account at icloud.com or on one of its devices and accept them, and the next background refresh recovers; neither Renew trust nor a password change can clear it, so the account row shows no Renew trust button and the stuck-account alert names this remedy instead — the app never accepts Apple's terms on anyone's behalf), `error` with a detail message, or `partial` (one of two accounts is broken while the other is healthy — see the `accounts[]` breakdown for which). A detail of *"Apple rejected the sign-in"* usually means the Apple ID password changed since the session was trusted — update `ICLOUD_PASSWORD` (or `ICLOUD_PASSWORD_2`) in `.env` and rerun `src.list_presence --account <N>`. If the detail instead says Apple has **locked this account for security** (a real failure mode: the background refresher retries every `PRESENCE_ICLOUD_REFRESH_INTERVAL_S`, so a stale password can trip Apple's own repeated-failed-login lock), that's an Apple-side hold with no code-side fix — unlock/reset the account at [iforgot.apple.com](https://iforgot.apple.com) first, then retry the CLI. `POST /api/presence/refresh` (or the CLI) re-runs the same login once the credentials/account are good again.

**Self-heal, and one alert only when it is stuck.** A broken account (`2fa_required`/`error`) recovers without a manual `tray.bat --restart` — the refresher retries a fresh Apple sign-in on its own, at most once per `PRESENCE_ICLOUD_RETRY_BACKOFF_S` (default 4h) *from the last forced retry, not from the last recovery* — a flapping account stays throttled instead of every recovery resetting the clock — deliberately much slower than the normal `PRESENCE_ICLOUD_REFRESH_INTERVAL_S` poll so this can never degrade into an every-poll re-authentication. **One failed poll is not breakage:** Apple answers the Find My fetch with a transient 409 (*"Authentication required for Account."*) often enough that reacting to a single one would throw away a working, *trusted* session for nothing. Both reactions are gated on a consecutive-failure streak instead — `PRESENCE_ICLOUD_SELF_HEAL_AFTER_FAILURES` (default 2) before the silent handshake, `PRESENCE_ICLOUD_ALERT_AFTER_FAILURES` (default 4) before the household hears anything - at the default poll the 2nd failure lands ~15 min into a break and the 4th ~45 min in, so nothing is said for the first three quarters of an hour. The handshake itself is silent: this process, running with `request_2fa_push=False`, cannot cause an Apple push, so there is no prompt to warn about, and a transient wobble is completely silent. What is left is **one actionable Telegram message per broken episode** (not per poll) once an account is stuck well past the point self-healing could have worked, naming the account (`ICLOUD_LABEL`/`ICLOUD_LABEL_2`, e.g. "Roberto"/"Ana" — falls back to the Apple ID email when unset, never a bare "account 1"/"account 2"), how long it has been failing, Apple's own reason, and the remedy that actually exists (**Presence → Renew trust**, or the `ICLOUD_PASSWORD` in `.env`). Its paired `✅ … connection restored` fires only if that alert actually went out, so a recovery never arrives without the break it closes. Sent via the same notifier as the alarm/UPS alerts (`config/notify_config.json` or `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`). A healthy account is untouched by any of this.

**Health is the fetch, not pyicloud's 2FA flag — and the tray never triggers an Apple push.** A cached session counts as healthy when the Find My fetch succeeds; `2fa_required` means Apple actually *refused* the fetch, not that `pyicloud`'s in-memory `requires_2fa` flag is set. That flag is unreliable on a long-lived session: when the ~30-day browser trust behind the cached session expires, `pyicloud`'s Find My sub-service re-authenticates on its own (Apple answers 450, it falls back to a password login, Apple asks for 2FA) and leaves `requires_2fa` true — while the very same fetch still returns every device. Gating on the flag would mark both accounts broken one poll after every successful sign-in and turn the 4h self-heal above into a 4-hourly "Reconnecting/restored" Telegram pair (plus an Apple sign-in push each time) with locations stale in between. Two consequences worth knowing: (1) the tray refresher runs its fetches with `request_2fa_push=False`, so `pyicloud` never asks Apple to push a 2FA code from the unattended process (nobody there can type it) and signs in with `pause_2fa`, which lets an untrusted session finish its login and keep serving Find My — only the attended CLI (`src.list_presence`) triggers the push, which is where a code is actually entered; (2) an expired browser trust is therefore *not* an outage — locations keep flowing, and the webapp log carries one `WARNING` per session build ("Find My is serving on an untrusted session") until it is re-trusted (next paragraph).

**Renewing iCloud browser trust from the app.** Once the ~30-day browser trust lapses every *fresh* session build (tray restart, the 4h self-heal) costs a full password sign-in Apple refuses at times (HTTP 503, or HTTP 400 with service error `-900007` before the password is even checked; both accounts can be refused in the same second and accepted minutes later, so wait 15 minutes rather than repeating the attempt), so re-trust each account about monthly. Renewal has to happen inside **one live pyicloud session** — the 2FA push and the code entry belong to the same Apple auth session — which is why the tray's own webapp process does it: open Security → People → **Accounts** (the row's value flags an account that needs you) → the sheet lists every configured Apple ID with its trust state (`trusted` / `untrusted — password login on each fresh sign-in` / `broken: <reason>`) → **Renew trust** on the account's row → confirm → Apple pushes a 6-digit code to that account's trusted devices → type it in the dialog → **Verify**. The row flips to `trusted`, `GET /api/presence` reports `diagnostics.accounts[].trusted: true` for it, the untrusted `WARNING` latch clears, and the account's `webapp/icloud_session*/*.session` carries the new `trust_token` — no tray restart, no CLI. Under the hood: `POST /api/presence/icloud/{account}/trust/begin` (→ `code_sent` / `already_trusted` / `terms_required` / `failed` with a plain sentence from `src/presence/icloud_errors.py`; the raw exception goes to the webapp log) then `POST …/trust/complete` `{"code":"123456"}` (→ `trusted` / `invalid_code` — one retry on the same SMS code, then start again / `expired` after 10 min, or at once when a rejected code used up a trusted-device push / `failed`); both share every `/api/*` route's auth, the code is never logged, and the tray's unattended refresher is untouched (still never pushes). CLI fallback, one attended run per account: `& .\.venv\Scripts\python.exe -m src.list_presence --account <N> --renew-trust`.

## GPS watch from Home Assistant (display-only)

A GPS watch that already reports into Home Assistant shows as a person in Security → People, with the same sheet as the others (display name, role, Hidden, map, place, last seen) and the source line **Watch · display only**. The voice locator and ETA answer for it by name or role.

It never arms or disarms the alarm and never drives the HVAC or the blinds: its position is minutes old and comes from a vendor cloud. It is never written to the presence state that automation reads.

Name the entities in the gitignored `config/presence_ha_trackers.json` (copy `config/presence_ha_trackers.sample.json`). The entity ids can hold a person's name, so they stay out of tracked files.

```json
[
  {
    "tracker_entity_id": "device_tracker.example_watch_location",
    "battery_entity_id": "sensor.example_watch_battery"
  }
]
```

`battery_entity_id` is optional. With the file absent or empty the feature is off and Home Assistant is not asked. Home Assistant is read with the existing `HA_URL` / `HA_TOKEN`, state only, every 60 s, where the automation engines run.

The tracker must carry `latitude` and `longitude`; `gps_accuracy` and `position_timestamp` are used when present, and the latter is the **last seen** time. Home or away uses `PRESENCE_HOME_RADIUS_M`. A fix is stale after `PRESENCE_HA_STALE_AFTER_S` (default 1800 s), or as soon as a read fails. A failed read keeps the last fix and never turns the watch Away. `GET /api/presence` says which failure it was in the watch's `source_status`:

| `source_status` | Meaning |
|-----------------|---------|
| `ok` | The last read gave a position. |
| `not_configured` | `HA_URL` or `HA_TOKEN` is missing. |
| `unreachable` | Home Assistant did not answer. |
| `missing` | Home Assistant has no such entity. |
| `unavailable` | The entity is `unavailable` or `unknown`. |
| `no_coordinates` | The entity has no latitude or longitude. |

The last fix is held in memory, so after a restart the watch reads Unknown until the first successful read.

## Presence webhooks, home location, and alarm automation

Presence automation uses iOS Shortcuts webhooks as the write path. Find My/iCloud is only a bounded server-side diagnostic refresh for distance/status enrichment, so opening the Security tab every few seconds does not perform a fresh Apple locate call.

Set a shared webhook secret in `.env`:

| Key | Meaning |
|-----|---------|
| `PRESENCE_WEBHOOK_SECRET` | Secret required by the iOS Shortcuts webhook endpoints. |
| `PRESENCE_ICLOUD_REFRESH_ENABLED` | Optional, default `true`; set `0` to disable the cached Find My diagnostic refresher. |
| `PRESENCE_ICLOUD_REFRESH_INTERVAL_S` | Optional, default `900` (15 min); minimum 60 seconds between Find My diagnostic refreshes. |
| `PRESENCE_ICLOUD_STALE_AFTER_S` | Optional, default `300` (5 min); how old an iCloud/Find My entity's `last_seen` fix can be before `GET /api/presence` reports `stale: true` for it. A missing `last_seen` is always stale. |
| `PRESENCE_ICLOUD_RETRY_BACKOFF_S` | Optional, default `14400` (4h); minimum seconds between self-heal retry attempts for an account stuck in `2fa_required`/`error`. Healthy accounts are unaffected. |
| `PRESENCE_ICLOUD_SELF_HEAL_AFTER_FAILURES` | Optional, default `2`; consecutive failed refreshes before an account earns a forced fresh sign-in, so a single transient Apple 409 never throws away a working session. |
| `PRESENCE_ICLOUD_ALERT_AFTER_FAILURES` | Optional, default `4` (~45 min into a break at the default poll); consecutive failed refreshes before the one actionable Telegram alert per broken episode goes out. Deliberately well past the self-heal threshold — a streak that long is a stuck account, never a hiccup. |
| `ICLOUD_LABEL` / `ICLOUD_LABEL_2` | Optional friendly names (e.g. `Roberto` / `Ana`) used only in the Telegram messages above; unset falls back to that account's Apple ID email. |
| `PRESENCE_AUTOMATION_ENGINE_ENABLED` | Optional, default `true`; the persisted automation config still defaults off. |
| `PRESENCE_AUTOMATION_POLL_INTERVAL_S` | Optional, default `10`; how often the alarm consumer evaluates webhook-backed state. |
| `GOOGLE_MAPS_API_KEY` | Optional; enables the voice "how long to get home?" ETA follow-up — a traffic-aware drive time from a person's live location to `config/location.json` via the Google **Routes API** (the legacy Directions API is deprecated). Needs the **Routes API** enabled + billing on the Google Cloud project; env-only, never committed (the repo is public). Absent → the locator still answers "where's X" and the ETA speaks "Travel-time lookup isn't set up." |

Shortcut endpoints:

```powershell
POST https://<host>:8447/api/presence/webhooks/roberto/home
Authorization: Bearer <PRESENCE_WEBHOOK_SECRET>
```

Use `home` for the Arrive automation and `away` for the Leave automation. Create one stable person id per phone, for example `roberto` and `ana`. Security › People rows can rename those ids and hide non-household Find My entities behind Show hidden; Settings › Home & people edits `config/location.json` and sets the alarm automation thresholds; the **Kids home** and **Don't arm when away** overrides (see below) are on the Security glance card. The automation defaults off and, once enabled, acts on every fresh webhook-backed person — the People group's **Show hidden** toggle only declutters that list's display and never excludes anyone from the arm/disarm decision (hiding a person does not blind the automation to them).

Set up each iPhone with two Personal Automations in Shortcuts:

1. **Arrive**: Shortcuts → Automation → New Automation → Arrive → choose the home geofence → Run Immediately → Get Contents of URL.
2. URL: `https://<host>:8447/api/presence/webhooks/<person_id>/home`; method: `POST`; header key: `Authorization`; header value: `Bearer <PRESENCE_WEBHOOK_SECRET>`. The secret goes in a header only (`Authorization: Bearer` or `X-Presence-Secret`); a `?secret=` or `?token=` URL parameter is refused.
3. **Leave**: duplicate the automation with URL `https://<host>:8447/api/presence/webhooks/<person_id>/away`.
4. Repeat with a different stable `<person_id>` for the other phone, for example `ana`.

To test immediately, run the same **Get Contents of URL** action from a temporary normal Shortcut (or tap the automation's run/play control if iOS shows one). A successful call returns JSON like `{"ok": true, "person_id": "ana", "state": "away"}`; the Security tab's People group then shows that person (the person sheet's Source reads `Shortcut`). Opening the URL in Safari is not a valid test because Safari sends `GET` and the endpoint intentionally accepts only `POST`.

The browser-only **This device** row is diagnostic: it uses the browser Geolocation API and only updates while the dashboard tab/PWA is open. It is useful for setting/checking the home location, but it does not drive alarm automation. Find My/iCloud entries are also diagnostic enrichment; the reliable automation source is the Shortcut webhook state persisted in `config/presence_state.json`.

**The Shortcut is the only source for a person who has one.** The Shortcut webhook path is edge-triggered only (Arrive/Leave geofence crossings, no periodic heartbeat), so a person's last report stays their state however long ago it landed: someone who stays home all weekend is still home. Their Find My read is shown in the Presence list but never confirms, contradicts or blocks that state. `stale_after_s` (Settings › Presence automation › *Stale after minutes*) only puts the **Stale** chip on a person whose last report is older than that; it never stops a decision.

Home location is editable in Settings › Home & people. The **Use this device location** button asks the browser for the current GPS position and writes it to `config/location.json`; the latitude/longitude fields can also be typed manually. Saving the location automatically re-runs the Find My diagnostics so distances recalculate from the new origin (there is no on-demand Refresh button — the background refresher owns the cadence).

Alarm behavior:

- Everyone with a Shortcut reported away for the configured grace period → `control_system("arm")` (full), or `control_system("perimeter")` when the **Kids home** override is on.
- First Shortcut arrival while armed → `control_system("disarm")`.
- **Kids home** override (a switch on the Security glance card): when active, the everyone-away trigger arms perimeter only instead of full — for leaving a child at home without arming the interior. It is transient: the next disarm-on-arrival auto-resets it to off, so the system never silently stays on perimeter when it should default to full. Stored in `config/presence_state.json`, not the persisted automation config.
- **Don't arm when away** override (the switch below Kids home on the Security glance card): one-shot. When active, the first everyone-away arm that would have been sent is skipped instead — no RISCO command, the blinds stay put — and in the same save the arm is recorded as skipped and the override (and Kids home, if it was on) turns off, so the next away-cycle arms normally. An info log line, a `skipped` trigger-log row and a Telegram line record it. It never outlives one away/return cycle: the first arrival home after it was set (a person whose `state_since` is later than the set time) also turns it off, so an override set for one outing cannot quietly carry over to the next. People already home when it was set do not count. It only replaces the everyone-away arm: scheduled and manual arms are unaffected. Every set and every clear writes an info log line. While on, the glance card shows when it was set and that it clears on the next away or return. An unreadable override counts as off, so the house arms; a clear that can't be saved (skip or arrival) leaves it on, retries on the next tick, and is reported as not confirmed (`skip_away_arm_clear` in `GET /api/presence`, and on the card) rather than shown as off. Stored in `config/presence_state.json` (`GET`/`PUT /api/presence/skip_away_arm_override`); not exposed to Home Assistant.
- **A roster member with no record at all blocks every decision.** `config/presence_roster.json` (gitignored; `…sample.json` committed) is the union of every person id the engine has ever seen — added on their first webhook, never removed by automation. If someone in it has no entry in `config/presence_state.json`, the engine refuses to arm *or* disarm and, once that has lasted `arm_block_notify_after_s` (default 900 s), sends one `🚧 Alarm not armed Full` Telegram alert per episode naming who went missing. Without this, a state file that lost one of two people would look exactly like a one-person household, and "everyone away" would arm the house with someone asleep inside. Retiring someone for good (a person id that will never report again) is a hand edit of that file; there is deliberately no delete-person endpoint, the same as for their `presence_state.json` entry.
- An arrival older than `disarm_max_age_s` (default 900 s, `config/presence_automation.json`; `<= 0` disables the bound) never auto-disarms — an arrival the engine never got to act on must not undo an arm made hours later. Deliberately disarm-only: bounding the arm side would leave an empty house unarmed after a long outage.
- Any manual alarm action in the UI suppresses automation until a later presence transition. Note that an arm made **outside** this app (RISCO keypad or their app) is invisible to that suppression — the age bound above is what protects it.
- Each attempted transition appends a JSONL audit row to `logs/presence_triggers.jsonl` (gitignored).

### Family locator — "where's mom/dad"

A voice-queryable locator layered on top of the same presence data above — read-only, no new iCloud locate cost. Two pieces, both configured from Settings › Home & people:

- **Places** (Settings › Home & people → **Places**): named places (e.g. "the gym", "Roberto's work") with a radius, so the locator can say "Roberto is at the gym" instead of just a distance from home. Add one by typing coordinates, tapping **Use my current location**, or **Pick on map…** (an interactive Leaflet map — click/drag the pin, then confirm; the label auto-suggests via reverse-geocoding the picked point).
- **Role** (a person's detail modal → **Role**): an optional household-role alias (e.g. "dad", "mom") alongside their display name, so "where's dad" and "where's Roberto" resolve to the same person. Display name and role are edited together and persisted with an explicit **Save** button, matching every other rename modal in the app.

`GET /api/presence` carries a `current_place` field per entity — the closest configured place within its radius, else "Home"/"Away" (from cached Find My coordinates for iCloud entities, or the webhook `home`/`away` state for Shortcut-backed people, which carry no coordinates). The role a person answers to is set in their person sheet (Security › People); Home shows who is home as one row of its House card ("2 home · 1 away", and who is out) that opens Security › People. Sourced from the same poll as the People group (no extra network cadence).

The voice bridge (`GET /api/presence/locate?who=<text>&lang=<en|es>`, resolved via role → display name → raw name, in that order) is wired as a Tier-1 deterministic Home Assistant command — see [`voice-pe-config/README.md`](../voice-pe-config/README.md#family-locator--wheres-momdad--same-turn-eta) for the installed sentence list and [`voice-control.md`](../voice/voice-control.md) for the architecture.

**Tolerant name matching + Spanish locate.** Resolution folds accents, doubled letters ("Anna" ↔ "Ana"), and common kinship variants ("mum"/"mummy"/"mama"/"mamá" → the mom role; "daddy"/"papa"/"papá" → the dad role) — a deterministic variant table, not fuzzy matching, so Whisper's legitimate alternate spellings of a correctly-heard word resolve instead of failing on an exact string compare. The locator is also on the Spanish "Hey Mycroft" pipeline (`custom_sentences/es/locate.yaml` — "¿dónde está papá?", "localiza a Roberto"), which passes `lang=es` so the endpoint answers in Spanish ("Roberto está en casa"); since the Spanish Whisper hint hears "papá"/"mamá" unambiguously, this also sidesteps the English "dad"→"that" mishearing. Probe either language without speaking: `… -m scripts.ha_config_sync probe --text "donde esta papa" --language es --actuate`.

**Near-real-time locate + fail-loud on a broken source.** `GET /api/presence` only reads the shared background cache (no extra network cadence). `GET /api/presence/locate` is different: a locate query is user-initiated and rare, so when the cache is older than `PRESENCE_LOCATE_STALE_AFTER_S` (default `120`, or was never refreshed), it awaits one bounded on-demand refresh — capped at `PRESENCE_LOCATE_REFRESH_TIMEOUT_S` (default `12`, since a real Find My locate routinely takes longer than 5 s, especially when Apple has to wake a device for a live fix) — before resolving, falling back to whatever is cached on timeout or failure. Every configured iCloud account is fetched concurrently rather than sequentially, so a 2-account setup shares this timeout budget instead of splitting it in half. The background refresh cadence (`PRESENCE_ICLOUD_REFRESH_INTERVAL_S`) is the same either way. If the Find My source itself is down (iCloud diagnostics `reason` is `2fa_required`, `terms_required`, `error`, or `not_configured`; `terms_required` gets its own "an iCloud account must accept Apple's updated terms" wording), a role/name known only through Find My answers with a distinct "location tracking needs re-authentication" speech instead of a generic "away — I don't know exactly where" or a raw error, and Home's who-is-home row carries an attention chip for it. Genuinely "away, unknown exact location" (a real, current Find My read that just lacks coordinates) still gets the generic away message — only a broken *source* gets the re-auth wording.

A located person who just isn't within any configured **Place** does not read as a bare "Away" either: both the People rows and the voice speech reverse-geocode the coordinates (the same OpenStreetMap Nominatim lookup and cache `GET /api/location/reverse` already uses for the People row's address line) into something like "Ana is at Carrer Maria Benlliure, Barcelona." The card resolves this client-side (cached per rounded coordinate, same as the People row); the voice endpoint resolves it server-side against the same cache, bounded by Nominatim's own request timeout, and falls back to the generic "away" wording if the lookup is unavailable.

**"Last seen" recency.** `GET /api/presence/locate`'s spoken answer states how current the location is — "Ana is at the gym, last seen 3 minutes ago" / "last seen unos 15 minutos" in Spanish — under a minute reads as "just now" rather than a misleadingly precise "1 minute ago". The JSON payload carries the same information as a `last_seen` ISO timestamp (`null` when unknown) so callers can derive their own age without re-deriving the wording. For an iCloud/Find My entity this is its coordinate fix (`PresenceEntity.last_seen`); for a webhook-backed person (no coordinate fix) it's their `PersonPresence.updated_at` heartbeat instead. The phrasing reuses the same hour/minute conventions as the ETA speech (`_duration_phrase`) rather than a separate scale.

### Web Push setup

Web Push is browser-native push for the installed PWA. The app stores a browser subscription locally and uses VAPID keys to send a notification from the server when a presence transition fires. There is no third-party notification account, but iOS requires the dashboard to be opened as an installed PWA from the home screen before push subscriptions work.

Generate local VAPID keys:

```powershell
& .\.venv\Scripts\python.exe scripts\gen_web_push_keys.py mailto:you@example.com
```

Restart the webapp, open the installed PWA over HTTPS, open Settings › Presence automation, and tap **Enable notifications**. The private key and subscriptions live in gitignored `config/push_config.json` and `config/push_subscriptions.json`; the private key is stored as the base64url-encoded raw VAPID scalar (not a PEM string — a PEM-armored key fails ASN.1 parsing in `pywebpush`/`py_vapid`), and an unreadable key logs a single `Web Push private key unreadable — pushes disabled` warning at startup instead of a per-send error. Push delivery is best-effort; a failed notification never blocks arm/disarm. Re-running `gen_web_push_keys.py` rotates the keypair, so any existing browser subscriptions will need to re-subscribe (tap **Enable notifications** again) to pick up the new public key.
