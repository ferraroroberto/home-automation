# Car trip trail (phones and the car's own reads)

A drive in Car history shows its route, its stops, its top and average speed and which phone recorded it. The points come from two places, both free:

- **The car.** Every read the sampler makes anyway keeps its position, speed and gear as a point of device `car` ([`tesla.md`](tesla.md#store)). It costs no extra Fleet API request, so every drive has a coarse route, one point per read.
- **The household's phones.** Each phone runs [OwnTracks](https://owntracks.org) in HTTP mode and posts its location to this app over the tailnet. While the phone is connected to the car's Bluetooth it reports often (move mode); otherwise it reports only significant changes, which costs little battery.

Nothing here leaves the tailnet, uses a paid service or reaches Tesla.

## How a point arrives

`POST /api/trail/owntracks` (`app/webapp/routers/car/trail.py`) takes OwnTracks HTTP-mode JSON. It checks, in order:

1. **The tailnet.** The caller must be a Tailscale address (`100.64.0.0/10` or `fd7a:115c:a1e0::/48`), with no header a proxy or tunnel adds (`X-Forwarded-For`, Tailscale Funnel's and others). A caller from the internet, the LAN, this PC's own loopback or through a tunnel gets 403, so the route stays closed even if the app were ever put behind one, and a page open in this PC's browser cannot post to it.
2. **The phone.** OwnTracks signs in with HTTP Basic auth: the user name is the phone's device id from `config/car_trail.json`, the password its secret from `.env`. An undeclared device gets 403 and a warning in the webapp log; a wrong or unset secret gets 401.
3. **The point.** A `_type: location` message with `lat`, `lon` and `tst` (at most 30 days old, at most 10 minutes ahead) is stored in `trail_points` under the device id, with `vel` (km/h) and `acc` (metres). Any other message OwnTracks sends is accepted and dropped. A point resent after a lost connection is stored once.

The route answers `[]`, the empty list OwnTracks expects.

## How points become a route

`src/devices/car/drive_route.py` reads the points of a drive's window, from the parked read the drive started from to the read that closed it:

- **A phone was in the car** when its points follow the car's own: each phone point read within 150 s of a car point lies within the distance the car could have covered in that time. With fewer than three such points, a phone that covered roughly the drive's distance counts instead.
- **The route shown** is each phone that was in the car (both, when both were), or the car's own line when none was. A phone that sent points elsewhere is kept and named under the map, not drawn.
- **A stop** is a run of points within 150 m of each other for at least three minutes, away from the two ends. It is named the way a parked read is ([trip places](tesla.md#trip-places)).
- **Top speed** is the highest speed a shown point reported; **average** is the mean of the speeds reported while moving.
- A point with an accuracy worse than 250 m is left out. A point inside no drive is kept but never drawn.

The route sheet draws the points as an SVG on the device. No map tiles are fetched and no map service is asked.

## Owner setup on this PC

1. Pick a device id per phone: lowercase letters, digits and `-`, at most 32 characters, not `car`. It is a name for the phone, not a person's name: `phone-a`, `phone-b`.
2. Copy `config/car_trail.sample.json` to `config/car_trail.json` (gitignored) and set each phone's `label`, the name the history shows for it.
3. Make one secret per phone and put it in `.env`: the key is the device id in capitals with `-` as `_`, so `phone-a` takes `CAR_TRAIL_SECRET_PHONE_A`. One way to make a secret: `.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(24))"`.
4. The app reads both files on each request, so nothing needs a restart.

## Per-phone setup

Each phone must be signed in to the tailnet (the Tailscale app, connected) before its points can arrive.

### iPhone

1. Install **OwnTracks** from the App Store and allow location **Always**, with Precise Location on.
2. In OwnTracks › Settings, set **Mode** to **HTTP** and the **URL** to `https://<this PC's tailnet name>:8447/api/trail/owntracks`, the same `.ts.net` address the app opens on.
3. Turn **Authentication** on, with **UserID** the phone's device id and **Password** its secret.
4. Set the monitoring mode to **Significant** (the bottom-left toggle in the map view). That is the resting mode.
5. In the **Shortcuts** app, add two personal automations, each with *Run Immediately* on:
   - **When** the iPhone connects to the car's Bluetooth: **Open URL** `owntracks:///config?inline=eyJfdHlwZSI6ImNvbmZpZ3VyYXRpb24iLCJtb25pdG9yaW5nIjoyfQ==`, which sets move mode.
   - **When** it disconnects: **Open URL** `owntracks:///config?inline=eyJfdHlwZSI6ImNvbmZpZ3VyYXRpb24iLCJtb25pdG9yaW5nIjoxfQ==`, which sets significant-changes mode.
   Each URL is a base64 OwnTracks configuration holding only `monitoring` (`2` move, `1` significant), so it changes nothing else. iOS brings OwnTracks to the front for a moment when it runs. Where the installed OwnTracks offers a Shortcuts action that sets the monitoring mode, that action does the same without opening the app.
6. Drive once and open Car history: the drive row says *by* the phone's label.

### Android

1. Install **OwnTracks** from Google Play or F-Droid, allow location **all the time**, and exclude it from battery optimisation.
2. In OwnTracks › Preferences › Connection, set **Mode** to **HTTP**, the **Host** to `https://<this PC's tailnet name>:8447/api/trail/owntracks`, and under Identification and Credentials the **Username** to the device id and the **Password** to its secret.
3. Set the monitoring mode to **Significant changes**.
4. In an automation app (MacroDroid, Tasker or Automate), add two rules that send a broadcast intent to OwnTracks:
   - **Trigger** Bluetooth connected to the car: action `org.owntracks.android.CHANGE_MONITORING`, package `org.owntracks.android`, integer extra `monitoring` = `2` (move).
   - **Trigger** Bluetooth disconnected from the car: the same intent with `monitoring` = `1` (significant changes).
   These are the intent names OwnTracks documents in its booklet; check them against the booklet for the installed version.
5. Drive once and open Car history to see the drive row name the phone.

## What only the owner can decide

- Whether the second phone is an iPhone or an Android, which decides which of the two setups above applies.
- Whether it is on the tailnet yet. If not, it joins first (Tailscale app, signed in to the same tailnet).
- Whether each phone pairs with the car's Bluetooth under its own profile, so each automation fires only on the phone that is in the car. Without it, a phone left in the house is still told apart: its points do not follow the car, so it is not drawn.
- How long to keep a point that falls inside no drive. Today every point is kept; a retention for those can be added once that is decided.

## Privacy

The repo is public. Device ids, labels and secrets live only in the gitignored `config/car_trail.json` and `.env`. Coordinates live only in the local store's `trail_points` and are never logged: a log line names the device and the count, never a position. The route's points are served only by `GET /api/tesla/drives/{start_ts}/route`, to a signed-in client; the drive lists carry only the summary (stops, speeds, who recorded it).
