# EV savings

Whether the electric car pays off against the car it replaced, at this household's own prices. **Devices › Car › Savings** shows the money saved so far, the projected break-even month, both cars' cost by category and by month, and every charge with its place, energy, rate and cost. Everything it rests on is an input in **Devices › Car › Savings inputs**, or is measured; no figure is in the code.

It is an estimate from household monitoring, computed on each read from the local stores. It never calls Tesla.

## Compared with the car app

The car app's Charge Stats is the starting model. What Tesla documents about it ([support page](https://www.tesla.com/support/tesla-app/charge-stats)):

| | The car app | This app |
| --- | --- | --- |
| Charging cost | By place: home, Supercharger, other | The same places, for every charge as well as every month |
| Home price | The utility rate plan entered in the app | The household's dated tariff, for each hour of the charge, taxes included |
| Own solar | Not described | Split from the grid energy for each hour and priced at the export rate |
| Supercharger cost | The account's billing data | The same billing data; see [Superchargers](#superchargers) |
| Other places | The region's average price, which the owner can change | A price entered in Savings inputs |
| Savings | Estimated fuel cost of a comparable car, less the charging cost | The same, from the previous car's own consumption and the fuel price |
| Cost of ownership | Not included | Insurance, maintenance and road tax of both cars, the money paid up front and what it would have earned |
| Break-even | Not included | Projected from the average saving so far |

## What a charge costs

- **Home.** The charge's energy is laid over the clock hours it ran in, from the charger's counter readings, or the car's when the charger has none. In each hour the grid supplied it up to the hour's net import, the way the bill nets the meter ([tariff model](tariff-model.md)); the rest is own solar that would otherwise have been exported. Grid energy costs the hour's tariff period price with electricity tax and VAT, before any discount. Own solar costs the export rate, the money given up by not selling it.
- **Supercharger.** What the account was billed; see [Superchargers](#superchargers).
- **Other places.** The energy times the price entered in Savings inputs.
- **Place unknown.** The estimated price below, marked estimated.

A home hour with no meter reading is priced as grid energy, and the charge is marked estimated. A charge with no energy figure takes it from the battery % at each end, also marked estimated.

The home rate leaves out the bill's discount, because its yearly cap is shared by the whole house and no single load owns it.

### Superchargers

A Supercharger charge is priced only from the account's charging history ([`tesla.md`](tesla.md#supercharger-history)), never from an entered rate or an estimate.

- Each stored bill is one charge, from the purchase day on. Its cost is the total of every fee on it, parking and idle fees included. It takes the place of whatever the car recorded for the same stop (up to 30 minutes apart, the delay with which a poll can notice a charge).
- The energy is the billed kWh. A session billed by the minute takes the car's figure when the car saw it, and otherwise has none: its money still counts.
- A charge the car recorded as a Supercharger's with no bill stored has no cost until the bill is imported: it is an [unpriced charge](#unpriced-charges).
- A bill in another currency than the tariff's is not converted, and is unpriced too.

The sheet says where the import stands: the number of bills and when they were checked, *scope missing*, *not imported yet*, or that the last import failed.

## Before recording began

Only Supercharger bills reach back before recording began. The distance between the odometer on the purchase day and the first stored read is known, so the rest of its charging is estimated: distance × efficiency, less the energy billed in that stretch, spread evenly over the days and priced at the average price of the recorded home charges, or at **Price of estimated charges** when one is entered. These rows read *Before recording* and *estimated*.

**Charging before recording** prices that stretch on its own. Empty leaves the estimate above. A price above 0 replaces the rate, and the rows stay *estimated* because their energy is. At 0 the charging was free: there are no *Before recording* rows, the stretch adds nothing to the energy cost whether or not the efficiency is known, and its kilometres stay in the comparison. Charges at an unknown place keep the estimated price, and Supercharger bills from that stretch still count.

Efficiency is the recorded drives' energy over their distance, once they cover 50 km, unless one is entered. It comes from the battery drop, so it leaves out charging losses.

## Savings and break-even

Four categories are compared for each day since the purchase: energy, insurance, maintenance and road tax, plus the [opportunity cost](#opportunity-cost) of the money paid up front. The previous car's energy is the same distance at its consumption and the fuel price entered. Yearly costs count by the day.

**Unknown is never zero.** A category counts only when both cars' figures are known. Otherwise it is left out for both, and the sheet names the missing input. Without energy there is no total. To say that a cost is nil, enter 0.

- **Extra paid up front**: the electric car's price less the tax incentives, plus the home charger, less the previous car's sale price and the repair it needed to stay on the road. An incentive, charger or repair not entered adds nothing, and the sheet names it. The previous car's own purchase price is kept for the record only: it was spent either way.
- **Break-even**: the day the savings reach that amount, grown by the opportunity cost up to that day, if they go on at their average so far. It moves a lot in the first months, and says *Not at this rate* when it is more than a century away.

## Unpriced charges

A charge with an energy figure but no price (and a Supercharger stop with no usable bill) reads **No price** in the list, and the sheet counts them beside the input that would price each. An input that exists in Savings inputs is a link to its field; the home tariff and the Supercharger bill have none.

While some charges are priced and others are not, the energy figures are bounds, the money ones labelled *partial*: the electric cost is **≥** the priced sum, the saving **≤**, and the break-even **not before** the projected month (never *Reached*). The monthly chart draws no electric energy bar for a month that leaves a charge out. With no charge priced at all, energy and the totals read *Unknown*.

## Opportunity cost

The extra money paid up front could have been invested instead. From the purchase date it is compounded at a yearly return, `amount × ((1 + rate)^(days / 365.25) − 1)`, and the result is a cost of the electric car: its own row in the table, its own part of the monthly bars, and part of the totals. It moves the break-even later, and can push it to *Not at this rate*. Nothing paid up front (or less) forgoes nothing. While a price is unknown the row reads *Unknown* and is left out.

**Return if invested** in Savings inputs offers the 20-year median (the default), the 10-year median, an own rate, or *Off*. At 0 the sheet has no opportunity row at all.

The medians are of the calendar-year returns of the **MSCI World Index, net total return, in EUR**, in percent:

| Years | Returns, oldest first |
| --- | --- |
| 2006–2015 | 7.40, −1.66, −37.64, 25.94, 19.53, −2.38, 14.05, 21.20, 19.50, 10.42 |
| 2016–2025 | 10.73, 7.51, −4.11, 30.02, 6.33, 31.07, −12.78, 19.60, 26.60, 6.77 |

The 20-year median (2006–2025) is **10.58%** and the 10-year median (2016–2025) **9.12%**. Read on 27 Dec 2026 from MSCI's [MSCI World Index (EUR) factsheet](https://www.msci.com/documents/10199/255599/msci-world-index-eur-net.pdf) of 30 Nov 2026 (2012–2025); the [September 2025 issue](https://web.archive.org/web/20251005050627/https://www.msci.com/documents/10199/255599/msci-world-index-eur-net.pdf) of the same factsheet (2011); and its [January 2014 issue](https://web.archive.org/web/20140211151836/http://www.msci.com/resources/factsheets/index_fact_sheet/msci-world-index-eur-net.pdf) (2006–2010). A median is not the compound return: the same 30 Nov 2026 factsheet gives 12.14% annualised over the last 10 years.

## The shared card

Every savings card is one design. `src/savings_model.py` holds the arithmetic (categories, monthly rows, totals, opportunity cost, break-even), `static/widgets/savings-view.js` the sheet and `static/widgets/savings-inputs.js` the inputs panel. A card adds only what is its own: its categories, where their figures come from, and its labels. The wire contract calls the two sides `after` the switch and `before` it. The solar card is the other user: [`solar-savings.md`](solar-savings.md).

## Inputs

`config/ev_savings.json` (gitignored; `config/ev_savings.sample.json` shows the shape with synthetic values) through `GET`/`PUT /api/settings/ev-savings`. Each input is one value, applied to the whole period since the purchase; `null` means unknown. The previous car's sale price is `old_value_eur`. A file that still holds a list of `{"from", "value"}` records for an input reads as the record in force today, and the next save writes that one number.

`GET /api/tesla/savings` serves the view. Code: `src/devices/car/ev_savings.py` (the car's costs), `charge_costs.py` (one charge's price), `ev_savings_settings.py` (the inputs).

## Limits

- The own-solar split needs the hour's meter reading, which the energy history keeps for about three years by default ([`energy-history.md`](energy-history.md)). An older charge is priced as grid energy and marked estimated.
- The value of either car today is not counted.
- The opportunity cost is on the money paid up front only: the savings are not reinvested.
- A price that changed since the purchase counts at the one value entered, for every day.
