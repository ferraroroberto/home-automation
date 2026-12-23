# Seasonal solar ceiling — the model

The Energy tab's **Seasonal ceiling** card answers two questions the weather-based forecast cannot:

- On a perfectly clear day today, what is the most the array could make, and what share is that of a summer-solstice day?
- How close did each measured day come to what was possible on that date?

In winter the array's output is a small share of nameplate however good the day, so comparing a winter day with nameplate (or with a June day) says nothing about whether it was a good day. Set against its own date's clear-sky ceiling, a sunny winter day reads as "92% of what was possible today".

The model is `src/energy/solar/solar_ceiling.py`, served by `GET /api/energy/ceiling` (`app/webapp/routers/energy/solar_ceiling.py`). It is weather-free and deterministic: the same date and configuration always give the same ceiling, so results are cached per configuration and date.

## Method

For each local day, the model samples the sun every 5 minutes from local midnight to the next midnight (a midpoint integral) and sums the clear-sky AC power of every sub-array:

1. **Sun position.** Azimuth and elevation come from `src/energy/solar/sun_position.py` (NOAA). Steps with the sun at or below the horizon contribute nothing; the steps above it make up the day's daylight seconds.
2. **Clear-sky beam.** Direct-normal irradiance follows Laue's clear-sky form, `DNI = 1353 · E0 · 0.7^(AM^0.678)`. `AM` is the Kasten–Young relative air mass and `E0` the Earth–Sun distance correction.
3. **Diffuse and reflected light.** Sky-diffuse on a horizontal surface is taken as 10% of the horizontal beam. On a tilted panel it is scaled by the isotropic sky-view factor `(1 + cos tilt) / 2`, and ground reflection uses albedo 0.2 with `(1 − cos tilt) / 2`.
4. **Plane of array.** The beam is projected onto each sub-array using its tilt and azimuth. The config's azimuth is south-relative (Open-Meteo convention) and the sun's is from north; the model converts between them.
5. **Horizon.** When `horizon_profile_enabled` is on, a step whose sun sits at or below the profile's obstruction elevation for its azimuth loses its beam and keeps its diffuse share. With the switch off, the profile is ignored, exactly as in the forecast.
6. **Losses.** Power is `kWp · POA / 1000 · system-loss ratio · panel-temperature derate`.
   - The **panel-temperature derate** is the forecast's NOCT model (`src/energy/solar/pv_forecast.py`: γ = −0.35%/°C, NOCT 45 °C). It runs at a fixed seasonal air temperature: an annual sinusoid from 8 °C on the coldest day (20 January in the north, half a year later in the south) to 30 °C, standing for a clear day's afternoon. Moving either end by 3 °C moves a day's ceiling by about 1%.
   - The **system-loss ratio** reuses the config's existing panel-temperature setting rather than adding another. With `thermal_model_enabled` on, `performance_ratio` is already system-loss-only and is used as is. With it off, `performance_ratio` is the combined derate with a constant ~6% thermal allowance folded in, and the model divides that allowance back out (`system_loss_ratio()` in `src/energy/solar/pv_system_config.py`) so heat is never counted twice.
7. **Normalisation.** Today's ceiling is reported as a share of the hemisphere's summer-solstice day of the same year: 21 June in the north, 21 December in the south.

The temperature term is what keeps the measured best days near 100% all year. A single fixed derate overstates summer, when hot panels lose more, and understates winter, when cold panels gain. Without it, the best clear days read about 85% in summer and over 105% in winter.

Because of that seasonal temperature curve, the yearly maximum and minimum can fall a few days off the solstices. The summer solstice is within 2% of the yearly maximum, and the yearly minimum is within a week of the winter solstice and within 1% of it. The tests pin both.

## Inputs

| input | source |
| --- | --- |
| sub-arrays (kWp, tilt, azimuth) | `config/pv_system.json` `arrays` |
| `performance_ratio`, `thermal_model_enabled` | `config/pv_system.json` (see [`pv-forecast.md`](pv-forecast.md)) |
| `horizon_profile`, `horizon_profile_enabled` | `config/pv_system.json` |
| `installed_on` | `config/pv_system.json`, optional `YYYY-MM-DD`, hand-set |
| coordinates | `config/location.json` |
| measured days | daily buckets from `src/energy/meters/energy_history.py` |

The config is read on every request and the cache is keyed on every input the model reads, so an edit in the PV system card changes the card on its next read (it re-reads after a save).

## Measured days and outliers

A measured day is set against its own date's ceiling as `share = measured kWh / ceiling kWh`. These rules decide which days count, in this order:

| rule | effect | why |
| --- | --- | --- |
| before `installed_on` | not compared, not drawn, not counted | an older array's output is not a share of this one's ceiling |
| today | drawn nowhere, no share | the day is still in progress |
| no PV reading at all (`pv_missing`) | absent | nothing was measured |
| **incomplete**: `partial`, or the PV feed covered less than 80% of the day's daylight seconds | left out and counted | the total is under-measured, not low |
| **near-zero**: under 2% of the ceiling with full coverage | left out and counted | heavy overcast still leaves several percent from the diffuse sky, so this is an inverter or meter fault |
| **implausible**: over 130% of the ceiling | left out and counted | a meter glitch; the best clear days land near 100% |

A real low-sun day is kept: a heavily overcast day at 10% of its ceiling, with full feed coverage, is a true reading. Every left-out day is counted by reason in the line under the chart, so no day is dropped silently.

## What it ignores

- **Weather.** Clouds, haze, dust and local air temperature are left out on purpose. The forecast card models the weather; this card models the sky's best case.
- **Local climate.** The air-temperature curve is fixed rather than measured, and atmospheric transmittance is a single clear-sky constant: very dry or high-altitude air can beat it.
- **Inverter clipping.** A clear-sky peak above the inverter's AC rating is not cut off.
- **Snow, soiling, degradation** and **atmospheric refraction** (which matters only within about half a degree of the horizon).

## The card

- A headline gives the most a perfect day could yield today, with a meter for its share of the summer-solstice day.
- Three figures follow: the peak kW reachable today against the configured kWp, yesterday's share of its ceiling, and the mean share over the last 30 counted days.
- The year chart (kWh/day, January to December) draws the ceiling as a dashed line over the measured days as bars, with today marked. Tapping a day shows its ceiling, its measured kWh and its share.
- A line under the chart names the best recent day and counts the left-out days by reason.
