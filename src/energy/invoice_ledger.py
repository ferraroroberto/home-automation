"""Local ledger of electricity invoices, and the rate entry each one sets.

UI-free. One entry per invoice in ``config/invoices.json`` (gitignored — real
invoice figures never enter the public repo; ``config/invoices.sample.json``
shows the shape with synthetic numbers). Recording an invoice also writes the
rates it states into ``config/tariff.json``'s ``rate_history``, effective from
the invoice's first billed day, so the estimate prices that period, and every later
one until the next invoice, at what was actually charged.

An invoice::

    {
      "id": "2026-04-19_2026-05-19",        optional, defaults to start_end
      "period_start": "2026-04-19",         the first meter-reading date it prints
      "period_end": "2026-05-19",           the second; the days between are billed
      "issued": "2026-05-25",               optional; the age is counted from it
      "billed_kwh": 446.084,
      "surplus_kwh": 0.0,                   optional
      "total_eur": 63.21,
      "one_off_eur": 0.0,                   optional; charges outside the electricity tax
      "rates": {... a rate_history entry's fields, plus export_eur_kwh ...},
      "lines": [{"label": ..., "amount_eur": ...}],   optional, kept as-is
      "taxes": {"electricity_tax_eur": ..., "vat_eur": ...}  optional
    }

Command line: ``python -m src.energy.invoice_ledger add <invoice.json>`` (or
``-`` for stdin) records one invoice; ``list`` prints the ledger's dates and
totals. ``python -m src.energy.list_bills`` compares each with its estimate.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src._schedule_store import read_json, save_json
from src.energy.billing import tariff as tariff_store
from src.energy.billing.rate_history import upsert_entry
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

DEFAULT_PATH = CONFIG_DIR / "invoices.json"

# Prices older than this no longer track the market closely enough to trust
# without a newer invoice; monthly billing plus a few days' issue lag stays under it.
STALE_AFTER_DAYS = 45

_INVOICE_KEYS = frozenset({
    "id", "period_start", "period_end", "issued", "billed_kwh", "surplus_kwh",
    "total_eur", "one_off_eur", "rates", "lines", "taxes",
})


def _date(value: Any, field_name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be YYYY-MM-DD") from exc


def _non_negative(value: Any, field_name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a number") from exc
    if number < 0:
        raise ValueError(f"{field_name} must not be negative")
    return number


def normalize_invoice(raw: Any) -> Dict[str, Any]:
    """Validate one invoice and return it with its id and dates filled in."""
    if not isinstance(raw, dict):
        raise ValueError("an invoice must be a JSON object")
    unknown = set(raw) - _INVOICE_KEYS
    if unknown:
        raise ValueError(f"unknown invoice field(s): {', '.join(sorted(unknown))}")
    start = _date(raw.get("period_start"), "period_start")
    end = _date(raw.get("period_end"), "period_end")
    if end <= start:
        raise ValueError("period_end must be after period_start")
    invoice: Dict[str, Any] = {
        "id": str(raw.get("id") or f"{start.isoformat()}_{end.isoformat()}"),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "billed_kwh": _non_negative(raw.get("billed_kwh"), "billed_kwh"),
        "surplus_kwh": _non_negative(raw.get("surplus_kwh", 0.0) or 0.0, "surplus_kwh"),
        "total_eur": _non_negative(raw.get("total_eur"), "total_eur"),
        "one_off_eur": _non_negative(raw.get("one_off_eur", 0.0) or 0.0, "one_off_eur"),
    }
    if raw.get("issued") is not None:
        invoice["issued"] = _date(raw["issued"], "issued").isoformat()
    rates = raw.get("rates")
    if not isinstance(rates, dict) or not rates:
        raise ValueError("rates must be an object with the invoice's prices")
    invoice["rates"] = dict(rates)
    for optional in ("lines", "taxes"):
        if raw.get(optional) is not None:
            invoice[optional] = raw[optional]
    return invoice


def billed_days(invoice: Dict[str, Any]) -> Tuple[date, date]:
    """The first billed day and the day after the last.

    ``period_start``/``period_end`` are the meter-reading dates the invoice
    prints: billing starts the day after the first reading and ends with the
    day of the second, so the days between the two dates are its length.
    """
    one_day = timedelta(days=1)
    return (date.fromisoformat(invoice["period_start"]) + one_day,
            date.fromisoformat(invoice["period_end"]) + one_day)


def load_invoices(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every recorded invoice, oldest first; an unreadable entry is skipped and logged."""
    target = Path(path) if path is not None else DEFAULT_PATH
    raw = read_json(target, {"invoices": []})
    items = raw.get("invoices") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        logger.warning("⚠️ %s has no invoices list; treating the ledger as empty", target)
        return []
    invoices = []
    for index, item in enumerate(items):
        try:
            invoices.append(normalize_invoice(item))
        except ValueError as exc:
            logger.warning("⚠️ Skipping invoice %d in %s: %s", index, target, exc)
    return sorted(invoices, key=lambda inv: inv["period_start"])


def record_invoice(
    raw: Any,
    path: Optional[Path] = None,
    tariff_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Add (or replace, by id) one invoice and write the rate entry it sets.

    Everything is validated before anything is written. Raises ``ValueError``
    when the invoice or its rates are malformed, or no tariff is configured.
    """
    invoice = normalize_invoice(raw)
    ledger_target = Path(path) if path is not None else DEFAULT_PATH
    tariff_target = Path(tariff_path) if tariff_path is not None else tariff_store.DEFAULT_PATH

    tariff_raw = read_json(tariff_target, None)
    if not isinstance(tariff_raw, dict):
        raise ValueError("tariff is not configured; copy config/tariff.sample.json first")
    rates = dict(invoice["rates"])
    export_eur_kwh = rates.pop("export_eur_kwh", None)
    effective_from = billed_days(invoice)[0].isoformat()
    entry = {"effective_from": effective_from, "source": invoice["id"], **rates}
    upsert_entry(tariff_raw, entry)  # raises before any write if the rates are malformed

    ledger = [inv for inv in load_invoices(ledger_target) if inv["id"] != invoice["id"]]
    ledger.append(invoice)
    ledger.sort(key=lambda inv: inv["period_start"])
    save_json(ledger_target, {"invoices": ledger})
    save_json(tariff_target, tariff_raw)
    if export_eur_kwh is not None:
        tariff_store.save_export_rate(effective_from, export_eur_kwh, tariff_target)
    logger.info("🧾 Recorded invoice %s (%s to %s)", invoice["id"],
                invoice["period_start"], invoice["period_end"])
    return invoice


def invoice_age(invoice: Dict[str, Any], today: Optional[date] = None) -> Dict[str, Any]:
    """How old an invoice's prices are, and whether that counts as stale."""
    reference = date.fromisoformat(invoice.get("issued") or invoice["period_end"])
    age_days = ((today or date.today()) - reference).days
    return {"age_days": age_days, "stale": age_days > STALE_AFTER_DAYS}


def main(argv: Optional[List[str]] = None) -> int:
    """Record or list invoices from the command line."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python -m src.energy.invoice_ledger")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="record one invoice from a JSON file, or - for stdin")
    add.add_argument("file")
    sub.add_parser("list", help="print every recorded invoice's dates and total")
    args = parser.parse_args(argv)

    if args.command == "add":
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        try:
            invoice = record_invoice(json.loads(text))
        except (ValueError, json.JSONDecodeError) as exc:
            logger.error("❌ %s", exc)
            return 1
        logger.info("✅ %s recorded", invoice["id"])
        return 0
    for invoice in load_invoices():
        logger.info("%s  %s → %s  %8.3f kWh  %8.2f €", invoice["id"], invoice["period_start"],
                    invoice["period_end"], invoice["billed_kwh"], invoice["total_eur"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
