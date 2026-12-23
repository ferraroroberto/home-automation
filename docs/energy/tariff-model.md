# Electricity tariff model

How the Energy tab's **History › Money** view turns monitored energy into an estimate of the real electricity bill, discounts and taxes included, and how it stays correct as prices change. The code lives in `src/energy/` — `rate_history.py` (which rates applied on a day), `bill.py` (the bill arithmetic), `billing.py` (windows and billing periods from the history), `invoice_ledger.py` (the local invoice store) and `tariff.py` (periods, calendar, export rates). The rates live in `config/tariff.json` and the invoices in `config/invoices.json`, both gitignored; `config/tariff.sample.json` and `config/invoices.sample.json` show the shapes with synthetic figures.

This is an estimate from household monitoring, not a meter read: the monitored grid import runs a few percent under the utility meter, and PVPC energy is priced hour by hour while the estimate uses each invoice's average. `python -m src.energy.list_bills` prints each recorded invoice beside its estimate, so the gap can be checked locally.

## What it computes

For any window (Day, Week, Month, Year, All, or a billing period) the model:

1. Nets each hour's import against its export, as the meter does: an hour bills only the energy it drew beyond what it fed back.
2. Splits the window at every rate change, so each stretch is priced at the rates in force then.
3. Prices each stretch line by line, in invoice order (below), rounding every line to the cent.
4. Counts the hours with no monitoring at all. A missing hour is reported, never priced as zero use.

**Savings are differences of bills.** Self-consumption savings are the bill with every consumed kWh bought from the grid minus the bill with solar but no export credit; export income is that bill minus the real one. The discount cap and the percentage taxes therefore count the way the invoice counts them.

The per-period rows under the headline price each hour at its period's marginal all-in rate (price, electricity tax and VAT, no discount) for comparing periods; the headline and the All figures sheet show the bill.

## The bill, in invoice order

| # | Line | Arithmetic |
|---|------|------------|
| 1 | Power | contracted kW × each power term (P1, P3, marketing margin) €/kW·day × days, three lines rounded separately |
| 2 | Energy | net imported kWh × each period's pre-tax price |
| 3 | Discount | `pct` of (power + other daily charges), plus `pct` of the energy line × min(1, cap kWh ÷ imported kWh) |
| 4 | Surplus compensation | net exported kWh × the hour's export rate, capped at the energy line |
| 5 | Other daily charges | e.g. the social-discount financing, € per day |
| 6 | Electricity tax | `electricity_tax_pct` of (1 + 2 − 3 − 4 + 5), never below `electricity_tax_eur_kwh` × imported kWh; with no percentage, the per-kWh figure is the whole tax |
| 7 | Meter rental | € per day |
| 8 | One-off charges | e.g. a distributor's meter visit; outside the electricity tax, inside VAT; only a recorded invoice knows them |
| 9 | VAT | `vat_pct` of everything above |

The **discount cap** is the annual kWh cap prorated by the period's days. A billing period that uses less than its cap passes the rest on to the next one; the chain restarts wherever the ledger has a gap.

A synthetic two-day example (`tests/unit/energy/test_bill.py`) with 85 kWh imported, 150 kWh exported, a 42.5 % discount capped at 365 kWh a year, a 5.11 % electricity tax and 21 % VAT works out to power €0.79, energy €12.10, discount €0.47, compensation €9.00, other €0.03, electricity tax €0.18, meter €0.05, VAT €0.77: €4.45.

## Dated rates

`config/tariff.json`'s top-level fields are the rates in force from the start; its `rate_history` list overlays them, each entry effective from a local date and carrying only the fields that changed. A day resolves to the latest entry on or before it, so recording a newer invoice never changes the estimate for an earlier period. The fields an entry may set:

| Field | Meaning |
|-------|---------|
| `periods.P1.price_eur_kwh` … | pre-tax, pre-discount energy €/kWh: the period's tolls and charges plus the invoice's average energy cost |
| `vat_pct` | VAT % |
| `electricity_tax_pct` | electricity tax as a % of the discounted subtotal |
| `electricity_tax_eur_kwh` | per-kWh electricity tax, or its floor when a % is set |
| `fixed.power_term_p1_eur_kw_year` / `_eur_kw_day`, `fixed.power_term_p3_…`, `fixed.marketing_margin_…` | power terms, per kW per year or per day; an entry that sets a term in one unit replaces the other unit inherited from earlier entries |
| `fixed.meter_rental_eur_day` | meter rental per day |
| `other_daily_eur` | other per-day charges |
| `discount.pct`, `discount.annual_cap_kwh` | the discount and its yearly kWh cap (0 = no cap) |

The contracted power (`fixed.contracted_power_kw`) belongs to the supply, not to a rate: it is read from the top level for every date, a `rate_history` entry (or a recorded invoice's `rates`) that sets it is refused, and it is also the limit the meter-trip warning watches ([`contracted-power.md`](contracted-power.md)).

Surplus compensation stays in the dated `export_rates` list, which the Export compensation editor in Settings edits (the Money view's Export rate row opens it); each entry may carry 24 hourly overrides. Files with one legacy `export_eur_kwh` scalar still load.

## Recording an invoice

**Which invoices fit.** The ledger expresses an invoice issued under today's contracted power and under the tariff file's one calendar (`2.0TD`, or flat). Invoices older than the monitored history can break either: a different contracted power, or the two-period peak/off-peak hours in force before 2.0TD (June 2021). No estimate reads them, so they stay out of the ledger rather than being recorded with prices that would be applied to the wrong power or hours.

```powershell
& .\.venv\Scripts\python.exe -m src.energy.invoice_ledger add invoice.json   # or - for stdin
```

`POST /api/energy/invoices` takes the same JSON body, for the step that files a bill.

An invoice names its two meter-reading dates (`period_start`, `period_end`: billing runs from the day after the first through the day of the second), `issued`, `billed_kwh`, `surplus_kwh`, `total_eur`, an optional `one_off_eur`, and `rates` — a `rate_history` entry's fields plus `export_eur_kwh`. Recording it validates everything first, then appends the invoice to the ledger and writes its rates as a `rate_history` entry (and an `export_rates` entry) effective from its first billed day. Re-recording the same id replaces it. The prices to enter:

- `periods.Pn.price_eur_kwh` = the period's toll-and-charge price + the invoice's energy cost ÷ its billed kWh;
- `export_eur_kwh` = the compensation amount ÷ the compensated kWh.

## Billing periods

`GET /api/energy/bill` answers with:

- `prices_from` — the newest invoice, its age in days, and `stale` once it is more than 45 days old;
- `billed` — the last three billed periods, each estimated from monitored energy beside the invoice's real total (`diff_pct` compares the estimate filled for missing hours);
- `current` — the running period, starting where the newest invoice ends and as long as it was: the bill so far, a projection with each stretch's energy scaled to its whole span, and the discount cap use. It is always an estimate.

The Money view shows the running bill, the last bill beside its invoice, and the invoice its prices come from, flagged **Stale** after 45 days. Its headline is the window's discounted bill, with how much of the window's discount cap the import used.

## The 2.0TD time-of-use calendar

Peninsular Spain, local time. Weekends and configured holidays are entirely valle (P3).

| Period | When (Mon–Fri) | Weekend / holidays |
|--------|----------------|--------------------|
| **P1 punta** (Peak) | 10:00–14:00 and 18:00–22:00 | — |
| **P2 llano** (Standard) | 08:00–10:00, 14:00–18:00, 22:00–24:00 | — |
| **P3 valle** (Off-peak) | 00:00–08:00 | all hours |

Set `"calendar": "2.0TD"` to use this. Any other value (e.g. `"flat"`) treats the first configured period as a single round-the-clock rate. With no `config/tariff.json` the view falls back to a flat €0.10/kWh estimate and says so.

## Limitations

- Each invoice's energy cost is spread as one average over its periods; the market actually charges more in P1 hours and less in P3.
- An unbilled period is priced at the newest invoice's rates until the next invoice is recorded.
- Holidays must be listed in `config/tariff.json` (`holidays: ["YYYY-MM-DD", …]`); an unlisted holiday is priced as its weekday periods.
- The discount carry-over follows the invoices seen so far (unused cap passes to the next period); a yearly reset of that carry is not modelled.
- Long windows (Year, All) only fill as the history database accrues data — see [energy-history.md](energy-history.md).
