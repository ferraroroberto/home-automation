# Tesla (read-only)

The app reads the household's Tesla through the **Tesla Fleet API directly** and keeps what it reads in a local SQLite store: samples, drives, charging sessions and each drive's route points, for analysing kilometres driven, energy charged and the trips themselves. It is read-only by construction: no command, wake-up or write endpoint exists in the code, and a test fails if one appears. One requested scope, `vehicle_charging_cmds`, would let a token start and stop charging; it is held only because Tesla bundles the charging history with it.

## Route and why

| Route | Verdict |
| --- | --- |
| **Fleet API direct** | **Chosen.** No third party holds the vehicle data. Pay-per-use within the account's monthly discount. Polling needs no inbound path, which fits a tailnet-only app. |
| Teslemetry (hosted proxy) | Fallback only if Tesla refuses the app registration, and only after the owner agrees: it is a subscription and a third party holds the data. |
| Home Assistant Tesla Fleet integration | Not installed in this HA instance (no Tesla entities), and it needs the same developer app plus HA in the data path. |
| TeslaMate | Adds Postgres and Docker, and keeps the data outside this app's own store. |

Streaming (Fleet Telemetry) would cost less per signal, but the car has to reach a public HTTPS endpoint with mutual TLS, and this app is reachable only over Tailscale ([`webapp-access.md`](../platform/webapp-access.md)). The app polls instead.

## Region and endpoints

- Fleet API base (Europe, including Spain): `https://fleet-api.prd.eu.vn.cloud.tesla.com` (`TESLA_FLEET_BASE_URL` overrides it).
- Login: `https://auth.tesla.com/oauth2/v3/authorize`; tokens: `https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token`.
- Scopes: `openid offline_access vehicle_device_data vehicle_location vehicle_charging_cmds`. Location is requested so the sampler can tell home from away and the car card can show the last known position; see [Privacy](#privacy). `vehicle_charging_cmds` is held only because Tesla bundles charging history with it: without it `GET /api/1/dx/charging/history` answers `403 missing scope`. The app sends no charging command; the guard test in `tests/unit/devices/test_tesla_client.py` allows only the Fleet API paths it reads.

## Cost

Tesla's published pricing for the Fleet API is pay-per-use: **Data** requests at 500 per $1, **Commands** at 1,000 per $1, **Wakes** at 50 per $1, and **streaming signals** at 150,000 per $1. Each account gets a **$10 monthly discount**, and every response with a status below 500 is billed. Rate limits per device are 60 data requests per minute, 3 wakes per minute and 30 commands per minute. Source: `developer.tesla.com` and its `docs/fleet-api/billing-and-limits` page. Whether EU VAT applies on top is not stated there; confirm on the first invoice.

The app uses only Data requests (never Wakes or Commands), so a request costs $0.002 and the discount covers 5,000 a month. The default cadence is sized to use about half of that:

| Car is | Each read | Default interval | Requests per month | Cost |
| --- | --- | --- | --- | --- |
| driving (~1 h a day) | 1 `vehicle_data`, no separate state check | 240 s | ~460 | ~$0.90 |
| just parked after a drive (~3 drives a day) | 1 `vehicle_data`, no separate state check | 240 s for 15 min | ~360 | ~$0.70 |
| charging (~8 five-hour charges) | 1 `vehicle_data`, no separate state check | 240 s | ~600 | ~$1.20 |
| asleep or offline (the rest of the month) | 1 state check | 1,800 s | ~1,320 | ~$2.65 |
| **Total** | | | **~2,760** | **~$5.50 of the $10 discount** |

An awake, idle car takes two requests per read (state check, then `vehicle_data`). If it never slept in those remaining hours (Sentry Mode on all month, for example), they would cost ~2,640 requests and ~$5.30, for a total of ~4,060 requests and ~$8.10, still inside the discount; the budget guard (80 % of it by default) would then stretch the intervals.

The price of the slow interval is resolution: the sampler can take up to 30 minutes to notice that a drive or charge has started. A shorter drive still counts, because the odometer moved between two parked reads; a charge that starts and ends between two reads is missed.

After a drive the reads stay at the driving interval for `TESLA_SETTLE_S` (900 s): a stop of a few minutes is then read as parked, which splits an out-and-back trip into two drives, and the end of a drive is read close to the arrival. The guard below paces these reads like any other active read, and a car that falls asleep ends the window at once. A test runs the defaults over a week with three drives a day and checks that the month's projection stays under the budget.

Every read logs `🚗 Tesla <state> (requests today: N, this month: M)` at info level in the webapp log, and Settings › Tesla and charger › Request budget shows the same counts with their cost: ~90 a day matches the estimate, and ~160 every day would use up the discount. If it runs high, raise the parked interval first.

## Supercharger history

`GET /api/1/dx/charging/history` returns what the account was billed for each Supercharger session. It asks Tesla's servers, not the car. The sampler reads the whole history every six hours while collection is on, again as soon as a new login follows a *scope missing*, and not at all while the budget guard is paused; `python -m src.list_tesla history` (and `auth-code`, after storing the tokens) reads it at once. One read is a request per 50 sessions plus at most two, so four a day cost well under a dollar a month.

Bills are kept by Tesla's session id in `supercharger_bills`, so a re-run adds nothing. The last outcome is kept beside them: `ok`, `scope_missing`, `error`, or `never` before the first. Only `ok` says what the account holds, and a failed or refused read leaves the stored bills in place. The [savings view](ev-savings.md#superchargers) shows the outcome.

Pages count from 1 (`pageNo=0` answers `400 Invalid page no`); a refusal's message goes into the error and the log. Tesla publishes no response format for this endpoint. The fields read (`sessionId`, `chargeStartDateTime`, `chargeStopDateTime` and each fee's `feeType`, `uom`, `usageBase`, `usageTier1`–`4`, `totalDue`, `currencyCode`) are the ones community clients use; an answer in another shape is an `error`, never an empty history.

## Settings and the budget guard

Settings › Tesla and charger (`static/devices/tesla-settings.js`, `GET`/`PUT /api/settings/tesla`) holds what the owner changes. Values are saved in the gitignored `config/tesla_settings.json` (`src/devices/car/tesla_settings.py`) and win over their `.env` key; a value never saved there still follows `.env`, then the default. The sampler reads them on every 30-second tick, so a change needs no restart.

| Setting | Default | `.env` fallback |
| --- | --- | --- |
| Collect car data | off | `TESLA_SAMPLER_ENABLED` |
| Interval while driving or charging | 240 s | `TESLA_ACTIVE_INTERVAL_S` |
| Interval while parked or asleep | 1,800 s | `TESLA_IDLE_INTERVAL_S` |
| Usable battery | 60 kWh | `TESLA_USABLE_KWH` |
| Home radius | 150 m | `TESLA_HOME_RADIUS_M` |
| Monthly budget | 80 % of the discount (4,000 requests, $8.00) | none |

Secrets stay in `.env` and the token file. The page and the API say only whether the client id, the client secret and the owner login are set.

Every request is counted before it is sent (`request_counts` in the store, one row per Europe/Madrid day), so the count survives a restart, and a request that cannot be counted is not sent. The count covers this app only, `list_tesla probe` included. When it began after the month did, the sheet says since when.

Before each read the guard (`src/devices/car/tesla_budget.py`) projects the month: requests so far plus the last seven days' daily rate over the days left.

- **Clear**: the projection is under the budget, or the configured intervals are already slow enough. They apply as set.
- **Slowed**: the projection reached the budget. The intervals stretch so that the requests left are spread evenly over the rest of the month. The settings row says *Slowed* and the sheet shows the intervals in use.
- **Paused**: fewer requests are left than one read can use. The car is not read until the next month.

A count or a settings file that cannot be read means no read, and the sheet says Unknown. The guard only lengthens intervals: it never wakes the car.

## Never waking the car

- Every idle read first asks for the vehicle's state, which Tesla answers without contacting the car. Only an `online` car gets a `vehicle_data` read.
- While the car is driving or charging, the sampler reads `vehicle_data` directly. A car that has fallen asleep since answers with HTTP 408 and is not woken; the app records it as asleep.
- Data reads reset the car's sleep timer. The 30-minute idle interval is long enough for the car to fall asleep between two reads. If the parked interval is set below `TESLA_QUIET_S` (1,200 s), a quiet window takes over: after `TESLA_IDLE_BEFORE_QUIET_S` (900 s) idle, the sampler makes only state checks for `TESLA_QUIET_S`.
- `asleep` and `offline` are states, not errors. They log at info level and store nothing but the status row.

## Store

`tesla_history.sqlite3` in the fleet runtime-data folder (`TESLA_HISTORY_DB_PATH` overrides it), through `src/_sqlite.py`. **The data is permanent**: nothing in the store is pruned and there is no retention setting, because the [savings view](ev-savings.md) needs the whole history.

- `samples` — battery %, range (km), charging state, charger power (kW), energy added (kWh), odometer (km), gear, speed (km/h), `at_home`, and `place`, the [name of the place](#trip-places) for a parked read, and `supercharger`, whether the car said it was on a Tesla fast charger.
- `drives` — start/end, km from the odometer, battery % at each end, and energy estimated as the %-drop times the usable battery setting (60 kWh, a Model Y RWD). Built from consecutive parked reads, so a short trip the poll missed still counts when the odometer moved. `start_place` and `end_place` name the two ends, each with an “about” flag, and `anchor_ts` is the parked read the drive started from, where its route window opens.
- `charging_sessions` — start/end, kWh added (the car's own per-session counter, final value from the closing read), peak kW, battery % at each end, home/away/unknown, and `source`: `car`, or `charger` for the rows the [home charger](charger.md#charging-sessions) writes. Where both saw the same home charge, the history uses the charger's figure.
- `charger_readings` — the home charger's session counter and power, once a minute while it charges, so a charge can be priced for each hour it ran.
- `supercharger_bills` — one row per billed [Supercharger session](#supercharger-history): times, kWh, cost and currency; no site name and no VIN. `supercharger_import` holds the last import's outcome.
- `status` — the last connectivity state and when it was checked.
- `position` — one row: the last known position and when it was read, overwritten by each read that has a position.
- `trail_points` — located points, one per device and second: the car's own (device `car`, from every read with a position, with its speed and gear) and the household's phones' (OwnTracks, with speed and accuracy). A drive's route, stops and speeds are read from them: [`car-trail.md`](car-trail.md).
- `request_counts` — billed requests per local day, for the budget guard.

Weekly and monthly figures (km, drive kWh, charged kWh, home-charged kWh, kWh per 100 km) are grouped from drives and sessions on read, in Europe/Madrid calendar weeks and months.

### Trip places

Each drive names where it started and ended. The sampler names the place of a **parked** read as it stores it (`src/devices/car/trip_places.py`), from the first of these that applies:

1. **Home**, inside the home radius.
2. A **saved place** (Settings › Places) whose radius holds the car.
3. The nearest town in the committed [GeoNames list](../../assets/geonames/README.md): its name within 3 km of its centre, “near” it up to 25 km.
4. **Away**, when no listed town is that close.

The lookup reads a file on this machine; no map service is asked. A read while driving stores no place name (its position goes to `trail_points`). A drive takes the names of the parked reads on either side of it:

- **The start** is the place of the last parked read that had one, as long as the odometer has not moved since. Whatever the car did after that read is part of this drive, so the start is never "about".
- **about**: the read that closed the drive came more than 15 minutes after the last read while driving, so the car could have stopped elsewhere first. The settle window after a drive makes this rare.
- **unknown**: no position was read at that end. Drives stored before places were recorded read unknown at both ends.

A name is fixed when the read is stored: a place saved later names later trips only.

`python -m src.list_tesla stored` prints the latest sample, the recent drives and charging sessions, and the monthly totals straight from the store, with no Tesla call.

## Read API, the car card and the history sheet

`GET /api/tesla` (`app/webapp/routers/energy/tesla.py`) serves the store and never calls Tesla, so reading it costs no Fleet API request. It returns `configured` (the app identity and an owner login are present), `sampler_enabled`, `usable_kwh`, the latest stored `sample`, the last connectivity `state` with its `checked_at`, and `location` (`ts`, `lat`, `lon` and `place`, or null before a position was read). `place` is "At home", a saved place's name, "Away", or null with no home location to compare against; no geocoding service is asked. The client's error text is not passed on. Until the car is configured the store is not opened and the route answers `configured: false`. `GET /api/tesla/history?period=day&date=YYYY-MM-DD` (today without a date) returns one Europe/Madrid day: its figures as at most one bucket, plus its own `drives` and `charging`, oldest first, each counted on the day it started. `period=week|month` returns the per-period `buckets` (oldest first, each with `km`, `drive_kwh`, `drives`, `charged_kwh`, `charged_home_kwh`, `charging_sessions` and `kwh_per_100km`) plus `sampler_enabled`; `GET /api/tesla/sessions?limit=` (1–100, default 10) returns the latest `drives` and `charging` sessions, newest first, with a home/away/unknown `location` for a charge, `start_place`, `end_place`, `start_about` and `end_about` for a drive, and no coordinates. Every drive in either answer carries `route`: `has_route`, the number of `stops`, `top_kmh`, `avg_kmh` and `recorded_by` (the labels of the phones in the car, or "Car"), still without coordinates. Both answer `configured: false` with empty lists until the car is set up. `GET /api/tesla/drives/{start_ts}/route` is the one route that serves coordinates of a drive: each device's `trails` (its points as `[ts, lat, lon, speed_kmh]`, whether it was `aboard` and whether it is `shown`), the `stops` with their place, `top_kmh` and `avg_kmh`; 404 when no drive starts then. A test fails if a non-GET route is added under `/api/tesla`; the phones post their points to `/api/trail/owntracks` instead ([`car-trail.md`](car-trail.md)).

The Devices tab's **Car** card (`static/devices/tesla.js`, `styles/tesla.css`) polls `GET /api/tesla` every minute while Devices is open. It shows battery % with a level meter, range, the charging state (with power and energy added while charging), the last known location (the place and its age; a tap opens it in Apple Maps, the Android maps chooser or Google Maps, and nothing is fetched before the tap), and last seen: the state word and the age of the latest reading, with the avatar's alive badge only while the car answered online. The card stays hidden while the car is not configured. Once it is configured but has no stored reading, it shows an empty state that says whether collection is off. When a refresh fails after a good read, the figures stay on screen and the header says when they were last updated. The card has no controls; it opens the maps app from the location row and the history sheet from History.

The **Car history** sheet (`static/devices/tesla-history.js`, markup in `views/devices-dialogs.html`) reads `/api/tesla/history` and `/api/tesla/sessions` each time it opens and when the Day/Week/Month toggle or the day changes, never on a timer. **Day** shows one day's distance, charged energy and efficiency with that day's charging and drives; the arrows step a day back or forward, up to today, and a day with nothing says so. **Week** and **Month** show the current period's distance, charged energy and efficiency (kWh per 100 km), a bar chart of km and a stacked bar chart of charged kWh split home and away for the last 12 weeks or months (a period with no activity is an empty bar), and the latest five charging sessions and drives. A drive row gives its start and end place, times, distance, energy and battery, and, where a route was recorded, its stops, top and average speed and who recorded it. Such a row opens the **Drive route** sheet (`static/devices/tesla-route.js`): Top speed, Average and Stops, the route drawn on the device from its points (no map tiles), one line per phone that was in the car with its own colour and dash, or the car's own coarse line when none was, the phones that sent points without being in the car, and the stops with their place and minutes. Drive energy is the battery drop times the usable battery setting, so efficiency is an estimate; home-charging kWh is the home charger's, or the car's own counter for a charge the charger has no record of. With no stored drive or session it shows an empty state that says whether collection is off.

## Privacy

The repo is public. The client secret is in `.env`; the OAuth tokens are in the gitignored `config/tesla_tokens.json`; neither is ever logged. The VIN is never stored or logged (`TESLA_VIN` is only needed for an account with more than one car). Samples store an `at_home` flag, compared against the home location in `config/location.json`, and a place name for a parked read; drives keep the names of their two ends. Those names stay in the local store, are never logged, and are served only to a signed-in client. Coordinates are kept in the local store only: the last known position in the single `position` row, and each drive's route in `trail_points`, the household's own data. They are never logged. The position is served only by `GET /api/tesla`, a route's points only by `GET /api/tesla/drives/{start_ts}/route`, both to a signed-in client, and the position leaves the app only when the owner taps it. The home radius is a setting (150 m).

## Public key

The key pair is EC prime256v1. The private key is `tesla/private-key.pem` in the fleet runtime-data folder, beside `tesla_history.sqlite3` (see [Store](#store)): outside the repo, never committed, logged or printed. No app code reads it, because the app sends no signed command.

The public key is hosted on a Cloudflare Pages project made by direct upload (no Git repository), with the app's domain attached as its custom domain. The deployment holds one file, `.well-known/appspecific/com.tesla.3p.public-key.pem`.

To rotate the key, in Git Bash:

1. Move the old private key aside, then generate the new pair: `openssl ecparam -name prime256v1 -genkey -noout -out <private-key.pem>`.
2. In an empty folder outside the repo, create `.well-known/appspecific/` and write the public key into it: `openssl ec -in <private-key.pem> -pubout -out .well-known/appspecific/com.tesla.3p.public-key.pem`.
3. Zip the `.well-known` folder and upload the zip with **Create deployment** on the Pages project.
4. Check that `curl -s https://<domain>/.well-known/appspecific/com.tesla.3p.public-key.pem` returns the new public key.
5. Register the domain again (`python -m src.list_tesla register`) so Tesla reads the new key.

## Owner steps

Steps 1–4 are done: the app is approved, the key is served, the login is stored, and the sampler is on. They stay here for a new account or a fresh install. A login stored before the charging scope was requested has to be repeated once (step 3); until then the savings view says *scope missing*.

1. **Developer account and app** (done). Sign in at `developer.tesla.com` with the Tesla account that owns the car and create an application. Choose vehicle information, vehicle location and vehicle charging management (for the charging history only; leave vehicle commands off), set an allowed redirect URI, and copy the client id and secret into `.env` (`TESLA_CLIENT_ID`, `TESLA_CLIENT_SECRET`, `TESLA_REDIRECT_URI`). Tesla approves an individual developer's app.
2. **Public-key domain** (done). The public key is served at `https://<domain>/.well-known/appspecific/com.tesla.3p.public-key.pem`, on the app's domain (`TESLA_DOMAIN` in `.env`); see [Public key](#public-key). Register the domain for the EU region once: `python -m src.list_tesla register`. Read-only access needs no virtual key on the car.
3. **Login** (done). `python -m src.list_tesla auth-url`, open the printed URL, log in and approve; copy the `code` parameter from the redirect and run `python -m src.list_tesla auth-code <code>`. The tokens land in `config/tesla_tokens.json` and refresh themselves.
4. **Probe, then enable** (done). `python -m src.list_tesla probe` prints the state and, if the car is awake, the sample it would store. Then switch on **Collect car data** in Settings › Tesla and charger; no restart is needed.
5. **Identify the home charger** (done). It is a V2C Trydan, recorded as `home_charger` in the settings, and read and controlled over its local HTTP API: [`charger.md`](charger.md). Set `V2C_CHARGER_MAC` in `.env`. Home-charging kWh then comes from the charger (`source = 'charger'`), with the car's own `charge_energy_added` as the fallback.
