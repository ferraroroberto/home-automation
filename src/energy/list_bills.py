r"""
Compare each recorded invoice with its estimate (CLI)
=====================================================
Prices every billing period in the local invoice ledger from the monitored
energy history and prints it beside the invoice's real total, so a change to
the bill arithmetic or the rates can be checked against real bills locally.
Nothing it prints is stored.

Run from the project root with the venv interpreter::

    & .\.venv\Scripts\python.exe -m src.energy.list_bills           # Windows
    ./.venv/bin/python -m src.energy.list_bills                     # POSIX

``--last N`` compares the newest N invoices (default 3). Record an invoice
first with ``python -m src.energy.invoice_ledger add <invoice.json>``.
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from src.energy.billing.billing import billing_periods
from src.energy.billing.tariff import load_tariff
from src.energy.invoice_ledger import load_invoices
from src.energy.meters.energy_history import hourly_between


def main(argv: Optional[List[str]] = None) -> int:
    """Print the running period and each billed one beside its estimate."""
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python -m src.energy.list_bills")
    parser.add_argument("--last", type=int, default=3, help="how many invoices to compare")
    args = parser.parse_args(argv)

    invoices = load_invoices()
    if not invoices:
        print("No invoices recorded. Add one with: python -m src.energy.invoice_ledger add <file>")
        return 1
    out = billing_periods(load_tariff(), invoices, hourly_between, compare=args.last)
    source = out["prices_from"]
    print(f"Prices from {source['id']} ({source['age_days']} days old"
          + (", STALE)" if source["stale"] else ")"))
    for bill in out["billed"]:
        diff = f"{bill['diff_pct']:+.1f} %" if bill["diff_pct"] is not None else "n/a"
        print(f"  {bill['period_start']} → {bill['period_end']}  billed {bill['billed_total']:8.2f} €"
              f"  estimate {bill['estimate_filled']:8.2f} € ({diff})"
              f"  kWh {bill['estimate_kwh']:.1f}/{bill['billed_kwh']:.1f}"
              f"  missing {bill['missing_hours']}/{bill['expected_hours']} h")
    current = out["current"]
    if current:
        print(f"  {current['period_start']} → {current['period_end']}  running: so far "
              f"{current['so_far']:.2f} €, projected {current['projected']:.2f} €"
              f"  missing {current['missing_hours']}/{current['expected_hours']} h")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
