# Contracted power and the meter trip warning

A Spanish household supply up to 15 kW is limited to its contracted power by a power-control switch (*interruptor de control de potencia*, ICP). On a smart (telemanaged) meter that switch is built into the meter itself. When import stays above the contracted power for too long, the meter opens the supply. The house goes dark as if it were a power cut, and the meter display shows its power-control state. This app reads the live grid import, so it can warn before that happens. This page records how the trip works, the curve the warning uses, and why.

## How the meter decides to trip

**It is a time-current curve, not a fixed tolerance.** The meter allows a small overload for a long time and a large one only briefly. The sources agree on the shape. They do not agree on exact numbers for the meter itself.

1. **The regulation puts the switch in the meter.** The *Reglamento unificado de puntos de medida* (Real Decreto 1110/2007) requires type-5 metering points (households) to be able to control demanded power, either with a separate power-control element or in the meter. The meter may do this with a *simplified algorithm that follows the trip curve*, adjusting its maximum-current reference to the contract ([BOE-A-2007-16478, consolidated text](https://www.boe.es/buscar/act.php?id=BOE-A-2007-16478)). Power-control switches need a type approval and a conformity test against **UNE 20317** ("or the standard that replaces it").
2. **The curve is the ICP-M curve of UNE 20317 / UNESA RU 6101B.** Its thermal (overload) trip acts between **1.13 and 1.45 × the rated current**, and its magnetic (short-circuit) trip between about 3.9 and 8.9 × In. For general use it is close to a type C miniature circuit breaker ([University of Córdoba lecture notes, "Curva UNESA (ICP)"](https://www.uco.es/~el1bumad/docencia/minas/ie06t4.pdf); [Spanish Wikipedia, "Interruptor de control de potencia"](https://es.wikipedia.org/wiki/Interruptor_de_control_de_potencia)). The standard's text is paywalled. The conventional times in the lecture notes' table did not survive text extraction cleanly. What reads clearly is the band: no trip at 1.13 × for a long time (an hour or more), and a trip within the conventional time at 1.45 ×.
3. **The meter's own algorithm is more tolerant than the old separate switch.** Wikipedia says the smart meter takes over the ICP function "with a greater trip tolerance". A published bench comparison of a telemanaged meter against a separate ICP on the same supply measured that tolerance ([Domoelectra, "¿Qué salta antes, el ICP o el contador digital?"](https://www.domoelectra.com/que-salta-antes-el-icp-o-el-contador-digital/)):
   - about 1.2 × contracted: no trip after more than 15 min;
   - about 2 ×: the meter tripped after about 3 min;
   - about 2.2 ×: the meter tripped after 23 s.
4. **The distributors publish no timings.** Their customer pages say only that the meter cuts the supply when demand exceeds the contracted power, and that the power control reconnects automatically or from the distributor's online service once the load is reduced ([i-DE, smart meters](https://www.i-de.es/en/distribucion-electrica/contadores-inteligentes) and [FAQ](https://www.i-de.es/en/accesos-gestiones-online/preguntas-frecuentes); [e-distribución, remote ICP reconnection guide](https://www.edistribucion.com/content/dam/edistribucion/servicios/descargables/manual-acceso-online-contador-reconexion-ICP-ES.pdf)).

**Where the sources stay unclear.** Several things are unknown: the exact meter algorithm, how much "memory" of a recent overload it keeps, and whether it measures current or active power. This app measures active power at the inverter's grid meter. With a power factor below 1, the meter sees more current than the active power suggests. Each of these is a reason to read the curve conservatively, so the app does.

## The curve this app uses

`src/energy/meters/contracted_power.py` `TRIP_CURVE`. The ratio is grid import ÷ contracted power. Each band takes the **shortest** time its sources support:

| Import ÷ contracted | Assumed trip time | Basis |
|---|---|---|
| over 1.00, up to 1.13 | 1 h | UNE 20317 non-trip current 1.13 × In: no trip for an hour or more |
| up to 1.45 | 10 min | the thermal band, where a trip is allowed; bench 1.2 × held for more than 15 min |
| up to 2.0 | 2 min | bench 2 × tripped in about 3 min |
| above 2.0 | 20 s | bench 2.2 × tripped in 23 s |

The tracker counts from the contracted power itself (ratio above 1.0), not from 1.13: the cheapest error is a warning that comes a little early.

## How the warning works

- **Accumulation.** Every reading, about every 10 s from the shared energy snapshot, adds `elapsed ÷ trip time at this overload` to the share of the allowance used. A mix of mild and heavy overload is charged at each one's own rate. A gap between readings counts for at most 60 s, so a stalled read cannot fire a false warning.
- **One warning per episode,** when the used share reaches the warning point (Settings › Energy › Contracted power, default 50 %). At 1.3 × that is after about 5 min; above 2 × it is after about 10 s.
- **Reset** when import drops back to the contracted power or below. The real meter may keep some thermal memory of a recent overload. Resetting is the simpler model, and the conservative times above cover it.
- **Two channels, both immediate and independent.** A Telegram message ("Power X kW is over the contracted Y kW for N min. The meter trips in about M min. Reduce load now.") and a short Spanish announcement on every online voice satellite. A failure on one never blocks the other.
- **The app log** (`power` activity, mirrored into telemetry) records each episode: `contracted_power_over` when it starts, `contracted_power_warning` at the warning point, one `contracted_power_alert` per channel with its outcome, and `contracted_power_back_under` with the peak when it ends. If the meter does trip, the episode shows no `back_under` before the supply comes back.

## Settings and storage

- **Contracted power (kW)** is `fixed.contracted_power_kw` in `config/tariff.json`, the same value the cost model uses. The Settings sheet edits it in place, and it needs a configured tariff (`docs/energy/tariff-model.md`).
- **Alert settings** (on/off, warning point, Telegram, voice) are in gitignored `config/contracted_power_alert.json`, with the committed `config/contracted_power_alert.sample.json`.
- **The monitor** (`app/webapp/contracted_power_monitor.py`) is an automation engine. It runs only in the process that owns the write-side loops, and `CONTRACTED_POWER_MONITOR_ENABLED=0` turns it off. `CONTRACTED_POWER_POLL_INTERVAL_S` (default 10, minimum 5) sets the cadence.
- **Tests never send for real.** The suite runs with the actuation guard on, and both channels are injected fakes.
