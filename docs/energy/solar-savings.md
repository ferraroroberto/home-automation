# Solar savings

Whether the solar panels and the heat pump pay off. They were installed as one package, so they are one investment. The card is in Energy › History › Money, under **Solar savings**, with its inputs under **Savings inputs**.

It is the shared savings card the car uses ([`ev-savings.md`](ev-savings.md)): the same view, inputs panel, opportunity cost and break-even (`src/savings_model.py`). Only the domain part is here, in `src/energy/solar/savings.py`.

## What is compared

Month by month, from `installed_on` in `config/pv_system.json`:

| Category | With solar | Without |
|---|---|---|
| Electricity | The month's bill as metered | The same month with every consumed kWh bought from the grid |
| Heating | Nothing | The yearly gas bills you entered, spread evenly over the days |

Electricity is `window_summary()` of each calendar month (`src/energy/billing/billing.py`), so the difference is that month's total solar benefit, with surplus credited as billed and capped at the month's energy line.

Two limits to read the figures with:

- **Heating is gross.** The heat pump's electricity is inside the electricity bills, on both sides of that comparison, and is not taken off the gas avoided. The total overstates the saving by what that electricity costs.
- **Gas is spread evenly.** A yearly figure over the days overstates summer and understates winter; over a whole year it evens out.

## What the money paid up front is

The solar installation and the heat pump, plus the building-works tax and any permit fee, less the tax breaks counted. Both main costs must be known. An unknown tax or fee adds nothing and is named on the card.

Each tax break (the income-tax deduction, the property-tax bonus as a yearly amount over its years, the works-tax refund) has a status:

| Status | Confirmed | Expected |
|---|---|---|
| Granted or received | counted | counted |
| Requested | listed, not counted | counted |
| Not claimed | left out | left out |
| Unknown | named as unknown | named as unknown |

A break counted before the money arrives, the later years of a property-tax bonus included, lowers the money paid up front straight away.

## Unknown is not zero

- A month with no monitored hour makes the totals unknown. Single missing hours are not priced, and the card says how many.
- With no tariff in `config/tariff.json` there is no electricity figure.
- Hourly history is kept for `ENERGY_HOURLY_RETENTION_DAYS` (1100 days by default). Once that is shorter than the time since `installed_on`, raise it, or the pruned months read unknown.

## Settings and API

- Inputs: gitignored `config/solar_savings.json` (`solar_savings.sample.json` is committed), edited in the app.
- Start date and panel count: `installed_on` and `panels` in `config/pv_system.json`, both set by hand.
- `GET /api/energy/solar-savings[?expected=true]`, `GET`/`PUT /api/settings/solar-savings`.
