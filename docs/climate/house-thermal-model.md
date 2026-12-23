# House heat model: where each room loses heat, and what a change would save

`src/energy/house_thermal/` joins the [house model](house-model.md)'s rooms, walls and windows with what the app already records, and works out how each room gains and loses heat. It writes one HTML page that ranks the rooms by heat loss, shows the paths the heat takes, and has a what-if section: change the windows, the insulation, the air leaks or the AC schedule and see the electricity and the temperatures change.

## Private data

The inputs and the results describe a real home. They live in `_local/house_model/`, which git ignores, and the command refuses to write anywhere else inside the repo.

## Run it

```powershell
& .\.venv\Scripts\python.exe -m src.energy.house_thermal
```

It reads three things from `_local/house_model/` (`--folder` names another one): `house_geometry.json`, `thermal.json` and, when it exists, `weather.json`. It writes `house_thermal.html`, `house_thermal.json` and the updated `weather.json`. The exit code is 0 when the page was written and 2 when an input could not be used.

`thermal.json` is typed in by hand:

| Field | Meaning |
| --- | --- |
| `schema_version` | `1` |
| `fit_from` | First day to use, `YYYY-MM-DD`, at least eight weeks back |
| `units` | One entry per indoor AC unit: `unit_id`, `room` (a room id in the geometry), `circuit` (the metered circuit that feeds it, `<meter>:<channel>`) and `max_w`, the most it draws on average over an hour |
| `assumptions` | Building values that replace the defaults, by key |

## What it uses

- **Room temperature:** the hourly mean of each AC unit's own sensor. Only rooms with a unit have one.
- **AC electricity:** the unit's metered circuit, less that circuit's median while its units are off. Units sharing a circuit split it by running time and by how far each room is below target. An hour above `max_w` holds another appliance and gets the circuit's usual AC draw.
- **Weather:** hourly temperature, sun and soil temperature from Open-Meteo. It keeps 92 days, so each run adds to `weather.json` and later runs can reach further back.

## The model

Each room is a few points that store heat: its air and furniture, the first centimetres of its walls, the depth behind them and, on the ground floor, a metre of earth. Heat flows between points in proportion to their temperature difference. The conductances come from the geometry's areas times the values in `assumptions.py`, which describe a Spanish house built under the 1979 thermal code. Open an entry there to see its reason.

The fit then moves a set of multipliers away from 1: for each room with a sensor, its loss, heat storage, sun, AC heat and sensor error; for the whole house, the links between rooms, to the earth and next door, and everything in the rooms without a sensor. Each multiplier is held back by how certain its assumed value is.

## How far to trust it

- One week in four, the newest included, is kept out of the fit. The page gives each room's error on those weeks beside the error of repeating the day before.
- A room without a sensor is calculated, never checked. The page marks it `no sensor`.
- The recordings show a room's total loss, not its split. Windows against walls, roof and air leaks comes from the areas and the assumed values.
- AC heat is not measured, only its electricity. If the real efficiency is lower than assumed, every loss is lower too. The ranking holds better than the watts.
- Opened windows, shutters and visitors are not recorded, so they end up in the error.
- The what-if repeats one daily schedule. Its difference between two cases means more than either figure.

## The what-if

The page runs the same hourly step as `simulate.py`, in `assets/house_model/thermal_engine.js`, over the newest four weeks of weather, and counts the last three. A test runs both on one house and compares them. Moving a U-value scales the fitted conductance by the same ratio, so a room that loses more than assumed keeps doing so.
