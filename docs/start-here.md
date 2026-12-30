# Start here: install and run the app

This page takes the app from a fresh clone to a running app, one step at a time. Each step has a command, a check that it worked, and what to do if it did not. How the app works once it runs: [quick-reference.md](quick-reference.md).

Steps 1 to 6 give a working app on this PC. Steps 7 to 10 add sign-in, phone access and start at login. Every step from 11 on is optional: do only those for the equipment you have.

Run every command in PowerShell from the repository folder.

## 1. Check the prerequisites

You need Windows 10 or 11, `git`, Python 3.14 and a [MELCloud Home](quick-reference.md#integrations) account with at least one unit. Node.js speeds up page loads and the gate requires it; `ffmpeg` is needed for cameras only.

```powershell
git --version
py -3.14 --version
```

- **Check:** both print a version, and Python is 3.14.
- **If it fails:** install the missing tool (git-scm.com, python.org), open a new terminal and run the check again.

## 2. Clone the repository

Replace `<repository-url>` with the address the repository page's **Code** button shows.

```powershell
git clone <repository-url> home
cd home
```

- **Check:** `Test-Path .\tray.bat` prints `True`.
- **If it fails:** check the network connection; if the folder already exists, `cd` into it and continue.

## 3. Create the virtual environment

```powershell
py -3.14 -m venv .venv
```

- **Check:** `& .\.venv\Scripts\python.exe --version` prints Python 3.14.
- **If it fails:** repeat step 1; `py` must list a 3.14 installation (`py -0`).

## 4. Install the dependencies

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

- **Check:** `& .\.venv\Scripts\python.exe -m pip check` prints `No broken requirements found.`
- **If it fails:** read the first error in the pip output; it names the package. Fix the network or toolchain problem and run the command again.

On macOS or Linux the interpreter is `./.venv/bin/python`. The tray (steps 6 and 10) is Windows-only.

## 5. Add the MELCloud Home login (human)

Create `.env` from the sample, keeping any `.env` that is already there:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

Set `MELCLOUD_EMAIL` and `MELCLOUD_PASSWORD` to your MELCloud Home login. The sample ships placeholder values for other integrations, so empty the values of every integration you do not use; a step below fills each one you do.

- **Check:** `& .\.venv\Scripts\python.exe -m src.list_devices` prints `Found N unit(s):`.
- **If it fails:** `Missing credentials` means one of the two keys is empty. A login error means the values are not those of a MELCloud Home account (classic MELCloud is a different service).

## 6. Start the app

```powershell
.\tray.bat
```

A tray icon appears and runs the webapp on port 8447. This is the live instance, so its automations act on the real devices once you configure them.

- **Check:** `curl.exe http://127.0.0.1:8447/healthz` prints JSON containing `"ok":true`, and `curl.exe http://127.0.0.1:8447/api/version` reports a `git_sha` equal to `git rev-parse --short HEAD`. Open `http://localhost:8447`: one row appears per unit.
- **If it fails:** wait a minute on a cold start, then read `webapp\watchdog.log` (tray) and `webapp\webapp.log` (webapp). A port already in use means another process holds 8447.

## 7. Set a token and a password (human)

Do this before any other device can reach the app. The token command prints a secret: do not paste its output anywhere.

```powershell
& .\.venv\Scripts\python.exe scripts\gen_token.py
& .\.venv\Scripts\python.exe -m src.password set
```

Then choose **Restart webapp** in the tray menu.

- **Check:** `& .\.venv\Scripts\python.exe -m src.password status` exits 0, and `Select-String -Path webapp\webapp.log -Pattern 'auth gate' | Select-Object -Last 1` shows `auth gate ON`.
- **If it fails:** run the two commands again; `gen_token.py` leaves an existing token alone unless given `--force`. Details: [webapp-access.md](platform/webapp-access.md#auth-token--password).

## 8. Turn on HTTPS (human)

You need Tailscale running and signed in on this PC, and HTTPS certificates enabled once for your tailnet in the Tailscale admin console (DNS, then HTTPS Certificates).

```powershell
& .\.venv\Scripts\python.exe scripts\gen_tailscale_cert.py
```

Then choose **Restart webapp** in the tray menu.

- **Check:** the command prints `[OK] cert.pem`, and `curl.exe -k https://127.0.0.1:8447/healthz` answers as in step 6.
- **If it fails:** `tailscale cert failed` means HTTPS certificates are not enabled in the admin console; `tailscale status failed` means Tailscale is not running. Details: [webapp-access.md](platform/webapp-access.md#https-tailscale-cert).

## 9. Install the app on your phone (human)

Print this PC's tailnet name:

```powershell
(tailscale status --json | ConvertFrom-Json).Self.DNSName.TrimEnd('.')
```

On a phone signed in to the same tailnet, open `https://<that name>:8447`, sign in with the password from step 7, then choose **Share → Add to Home Screen**.

- **Check:** the icon opens the app full screen, with no certificate warning.
- **If it fails:** check that the phone is connected to Tailscale and that step 8's check passes.

## 10. Start at login

```powershell
$link = (New-Object -ComObject WScript.Shell).CreateShortcut("$([Environment]::GetFolderPath('Startup'))\home-tray.lnk")
$link.TargetPath = "$PWD\tray.bat"; $link.WorkingDirectory = "$PWD"; $link.Save()
```

- **Check:** `Test-Path "$([Environment]::GetFolderPath('Startup'))\home-tray.lnk"` prints `True`.
- **If it fails:** open the folder with `explorer shell:startup` and create a shortcut to `tray.bat` by hand.

## Optional integrations

Each integration is independent. Add its keys with `notepad .env` (the comments in [`.env.example`](../.env.example) explain every key), run its check, then choose **Restart webapp** in the tray menu.

## 11. Solar inverter and grid meter (human, optional)

Set the `FUSIONSOLAR_*` keys (cloud). For local reads, enable Modbus TCP on the inverter dongle and set the `HUAWEI_MODBUS_*` keys.

```powershell
& .\.venv\Scripts\python.exe -m src.list_energy
```

- **Check:** it prints `Live energy flow:` with grid, PV and house figures.
- **If it fails:** `No FusionSolar data available` points at the `FUSIONSOLAR_*` values. The dongle serves one client at a time, so nothing else may read it. Details: [huawei-energy.md](energy/huawei-energy.md).

## 12. RISCO alarm (human, optional)

Set `RISCO_USERNAME`, `RISCO_PASSWORD` and `RISCO_PIN`, preferably for a dedicated sub-account.

```powershell
& .\.venv\Scripts\python.exe -m src.list_security
```

- **Check:** it prints `System state:` and the list of zones.
- **If it fails:** `Config error` means a key is missing; `RISCO Cloud error` means the login was refused or the service is unavailable. Details: [security-alarm.md](devices/security-alarm.md).

## 13. Tuya / Smart Life plugs and blinds (human, optional)

Create a Tuya cloud project and set the `TUYA_*` keys as [tuya.md](devices/tuya.md) describes, then capture the device keys:

```powershell
& .\.venv\Scripts\python.exe -m tinytuya wizard
```

- **Check:** `Test-Path .\devices.json` prints `True`, and the Devices tab lists your plugs.
- **If it fails:** check the cloud project's region and that the Smart Life account is linked to it. `devices.json` holds secrets and stays on this PC.

## 14. Per-circuit meters (human, optional)

Join each Athom meter to your Wi-Fi ([circuits.md](energy/circuits.md)); it needs no key.

```powershell
& .\.venv\Scripts\python.exe -m src.list_circuits
```

- **Check:** it prints `N/M meter(s) reachable`.
- **If it fails:** check the meter is on the same network as this PC; where mDNS is blocked, set `ATHOM_METER_HOSTS`.

## 15. Elgato lights (optional)

```powershell
& .\.venv\Scripts\python.exe -m src.list_elgato_lights
```

- **Check:** it prints one block per light.
- **If it fails:** `No Elgato lights found` means discovery saw none: set `ELGATO_LIGHT_HOSTS`. Details: [elgato-lights.md](devices/elgato-lights.md).

## 16. Router and access point (human, optional)

Set the `NETWORK_*` keys. The supported hardware is listed in [network.md](devices/network.md).

```powershell
& .\.venv\Scripts\python.exe -m src.list_network
```

- **Check:** the access point and router sections show no `unreachable` line, and `Attached devices` lists your devices.
- **If it fails:** check the host addresses and the web-admin logins.

## 17. Cameras (human, optional)

Enable ONVIF and RTSP on each camera, install `ffmpeg` on `PATH`, then describe the cameras:

```powershell
if (-not (Test-Path config\cameras.json)) { Copy-Item config\cameras.sample.json config\cameras.json }
notepad config\cameras.json
& .\.venv\Scripts\python.exe -m src.list_cameras
```

- **Check:** each camera prints its model and firmware.
- **If it fails:** `Unavailable:` names the cause (address, credentials or a disabled protocol). Details: [cameras.md](devices/cameras.md).

## 18. Presence and family locator (human, optional)

Set the `ICLOUD_*` keys, and `PRESENCE_WEBHOOK_SECRET` for the iPhone Shortcuts that report arrivals and departures.

```powershell
& .\.venv\Scripts\python.exe -m src.list_presence
```

- **Check:** it prints `Found N Find My entit(y/ies)`.
- **If it fails:** if it asks for two-factor authentication, approve on a trusted Apple device and follow [presence.md](devices/presence.md#icloud-find-my-presence-source). The Shortcuts are set up on each phone as the same page describes.

## 19. Home location (optional)

Weather, the solar forecast and home/away distance use your coordinates.

```powershell
if (-not (Test-Path config\location.json)) { Copy-Item config\location.sample.json config\location.json }
notepad config\location.json
```

- **Check:** `(Get-Content config\location.json -Raw | ConvertFrom-Json).label` prints your label, and the app shows your local weather.
- **If it fails:** the command's error names the JSON mistake. Details: [weather-solar-forecast.md](energy/weather-solar-forecast.md).

## 20. Telegram alerts (human, optional)

Put your bot token and chat id in the file:

```powershell
if (-not (Test-Path config\notify_config.json)) { Copy-Item config\notify_config.sample.json config\notify_config.json }
notepad config\notify_config.json
```

- **Check:** `(Get-Content config\notify_config.json -Raw | ConvertFrom-Json).chat_id.Length -gt 0` prints `True`.
- **If it fails:** the command's error names the JSON mistake. A missing or empty value turns alerts off without an error.

## 21. Phone push notifications (human, optional)

Needs steps 8 and 9. Run this once: running it again replaces the keys and every phone must subscribe again.

```powershell
& .\.venv\Scripts\python.exe scripts\gen_web_push_keys.py mailto:you@example.com
```

Restart the webapp, then in the installed phone app open **Settings › Presence automation** and tap **Enable notifications**.

- **Check:** `Test-Path config\push_config.json` prints `True`, and the phone accepts the notification permission.
- **If it fails:** iOS offers push only to the app installed on the home screen. Details: [presence.md](devices/presence.md#web-push-setup).

## 22. Google Calendar voice events (human, optional)

Put the Google OAuth client file where [the calendar setup](voice/timers-reminders-calendar.md#calendar) says, then give consent in the browser that opens:

```powershell
& .\.venv\Scripts\python.exe -m src.google_oauth --token config\google_calendar_token.json --scope calendar.events
```

- **Check:** `Test-Path config\google_calendar_token.json` prints `True`, and the **Google Calendar** row in Settings reads `Connected`.
- **If it fails:** the command names what is missing, usually the client file.

## 23. Home Assistant and voice (human, optional)

Do the one-time SSH bootstrap, create the long-lived access token and set the `HA_*` keys as [voice-pe-config/README.md](../assets/home_assistant/voice-pe-config/README.md#one-time-bootstrap-ha-vm--enable-ssh-to-config) describes.

```powershell
& .\.venv\Scripts\python.exe -m scripts.ha_config_sync preflight
```

- **Check:** every line passes and the command exits 0.
- **If it fails:** the failing line names the problem (VM down, SSH port closed, key refused, missing secret name or token). To add the native entities, continue with [home-assistant-integration/](home-assistant-integration/README.md).

## 24. Start and stop the Home Assistant VM from the app (human, optional)

For a Home Assistant VM in Hyper-V on this PC: set `HA_VM_NAME`, and add the account that runs the tray to the local **Hyper-V Administrators** group from an elevated terminal ([home-assistant-vm.md](platform/home-assistant-vm.md#hyper-v-vm-status--control)). Sign out and in again.

```powershell
Get-VM
```

- **Check:** the list includes the VM named in `HA_VM_NAME`.
- **If it fails:** a permission error means the group membership is not active yet.

## 25. Tesla, read-only (human, optional)

Register the developer app, publish the public key and log in once, following [tesla.md](energy/tesla.md#owner-steps).

```powershell
& .\.venv\Scripts\python.exe -m src.list_tesla probe
```

- **Check:** it prints `state:` with the car's state and no `error:` line.
- **If it fails:** `state: unconfigured` means the `TESLA_*` keys are not set; an `error:` line names a failed login. Reads are billed by Tesla; the sampler stays off until **Collect car data** is on in Settings › Tesla and charger.

## Next

- How the app works behind the screens: [quick-reference.md](quick-reference.md).
- Access, certificates and auth in depth: [webapp-access.md](platform/webapp-access.md). What each file does: [architecture.md](architecture.md).
- Other features: [voice control](voice/voice-control.md), [search engine](voice/search-engine.md), [tariff](energy/tariff-model.md), [home scenes](platform/home-scenes.md), [action alias](voice/action-alias.md).

## For an agent

Work the steps in order and run each check before the next step: 1, 2, 3, 4, 5, 6, then 7, 8, 9, 10, then only the optional steps (11 to 25) the owner asks for. Stop and ask the owner at every step marked **human**:

- **Credentials and tokens:** 5 (MELCloud Home), 7 (token and password), 11 (inverter and FusionSolar), 12 (alarm login and PIN), 13 (Tuya project), 16 (router and access point), 17 (camera logins), 18 (Apple account, two-factor code, webhook secret), 20 (Telegram), 21 (push keys), 22 (Google consent), 23 (Home Assistant SSH key and token), 25 (Tesla).
- **Certificate and network setup:** 8 (Tailscale HTTPS), 14 (joining meters to Wi-Fi), 24 (elevated group change).
- **On the owner's phone:** 9, 18 (Shortcuts), 21 (notification permission).

Never invent a secret, never write a value into `.env` or `config/` the owner has not given, never print the contents of `.env`, and never delete a file to get past a failed step. Starting the tray (step 6) starts the live instance, whose automations act on real devices: say so before you run it.
