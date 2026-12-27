"""The arithmetic every savings card shares: what a switch cost and what it saves.

A card compares two sides, ``after`` the switch and ``before`` it, month by
month and by category, against the extra money paid up front. The card's own
module says what a category is and where its numbers come from; the totals, the
opportunity cost and the break-even are worked out here. Everything is pure.

The contract: each month is ``{"month", "after": {category: eur}, "before":
{category: eur}, …}`` and :func:`summarize` returns the totals with them. A
category counts only when both sides are known, and the card names what is
unknown in ``missing``, so an unknown never passes for zero.
"""

from __future__ import annotations

from datetime import date, timedelta
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence

DAYS_PER_YEAR = 365.25
#: A break-even further away than this is not a forecast anyone can use.
_MAX_BREAK_EVEN_DAYS = 100 * 365

#: The category of the return the money paid up front would have earned instead.
OPPORTUNITY = "opportunity"
#: Lowest and highest accepted yearly return, in percent; they only catch typing slips.
OPPORTUNITY_LIMITS = (0.0, 30.0)
#: Median calendar-year return of the MSCI World Index, net total return in EUR,
#: over 2006-2025 and 2016-2025; the yearly series is in ``docs/energy/ev-savings.md``.
MEDIAN_20Y_PCT = 10.58
MEDIAN_10Y_PCT = 9.12
#: What a card uses while its owner has chosen no rate.
DEFAULT_OPPORTUNITY_PCT = MEDIAN_20Y_PCT
OPPORTUNITY_HELP = (
    "What the extra money paid up front would have earned if invested instead, compounded from the purchase "
    "date. 0 leaves it out. The medians are of the calendar-year returns of the MSCI World Index, net total "
    f"return in EUR: {MEDIAN_20Y_PCT:g}% over 2006–2025 and {MEDIAN_10Y_PCT:g}% over 2016–2025. Source: MSCI "
    "index factsheets (msci.com) of 30 Nov 2026 (2012–2025), 30 Sep 2025 (2011) and 31 Jan 2014 (2006–2010), "
    "read 27 Dec 2026. Past returns are no promise."
)


class BreakEvenState(str, Enum):
    """What can be said about the break-even date."""

    REACHED = "reached"
    PROJECTED = "projected"
    NOT_AT_THIS_RATE = "not_at_this_rate"
    UNKNOWN = "unknown"


def opportunity_settings() -> Dict[str, Any]:
    """What an inputs panel needs to offer the rate."""
    return {
        "default_pct": DEFAULT_OPPORTUNITY_PCT,
        "presets": [
            {"label": "20-year median", "pct": MEDIAN_20Y_PCT},
            {"label": "10-year median", "pct": MEDIAN_10Y_PCT},
        ],
        "help": OPPORTUNITY_HELP,
    }


def add(a: Optional[float], b: Optional[float]) -> Optional[float]:
    """A sum that stays unknown once one part is."""
    return None if a is None or b is None else a + b


def month_of(day: date) -> str:
    return day.strftime("%Y-%m")


def days_by_month(first: date, last: date) -> Dict[str, List[date]]:
    months: Dict[str, List[date]] = {}
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        months.setdefault(month_of(day), []).append(day)
    return months


def yearly_cost(per_year: Optional[float], days: Sequence[date]) -> Optional[float]:
    """A yearly cost over ``days``; ``None`` when never entered."""
    return None if per_year is None else per_year / DAYS_PER_YEAR * len(days)


def forgone_return(amount: float, rate_pct: float, days: int) -> float:
    """What ``amount`` would have earned in ``days`` at a yearly return, compounded.

    Money that was never paid earns nothing to forgo.
    """
    return max(amount, 0.0) * ((1 + rate_pct / 100) ** (days / DAYS_PER_YEAR) - 1)


def _with_opportunity(months: Sequence[Mapping[str, Any]], up_front: Optional[float], rate_pct: float,
                      since: date, today: date) -> List[Dict[str, Any]]:
    """``months`` with the forgone return as a cost after the switch, ``None`` while the money is unknown."""
    elapsed = 0
    out = []
    for month, days in zip(months, days_by_month(since, today).values()):
        cost = (None if up_front is None else
                forgone_return(up_front, rate_pct, elapsed + len(days)) - forgone_return(up_front, rate_pct, elapsed))
        elapsed += len(days)
        out.append({**month, "after": {**month["after"], OPPORTUNITY: cost},
                    "before": {**month["before"], OPPORTUNITY: None if cost is None else 0.0}})
    return out


def _totals(months: Sequence[Mapping[str, Any]], categories: Sequence[str], required: str) -> Dict[str, Any]:
    """Each category over the whole window, and the total of the ones known for both sides."""
    totals = {}
    for name in categories:
        # No month at all is an unknown window, not a free one.
        after = before = 0.0 if months else None
        for month in months:
            after, before = add(after, month["after"][name]), add(before, month["before"][name])
        totals[name] = {"after": after, "before": before,
                        "saved": before - after if after is not None and before is not None else None}
    counted = [name for name in categories if totals[name]["saved"] is not None]
    known = required in counted
    return {
        "categories": totals,
        "counted": counted,
        "saved_eur": sum(totals[n]["saved"] for n in counted) if known else None,
        "after_eur": sum(totals[n]["after"] for n in counted) if known else None,
        "before_eur": sum(totals[n]["before"] for n in counted) if known else None,
    }


def _break_even(up_front: Optional[float], saved: Optional[float], days: int, today: date,
                rate_pct: float) -> Dict[str, Any]:
    """When the savings, at their average so far, cover the extra money up front.

    ``saved`` is before the forgone return. With a rate, the money to cover
    grows as it compounds: the date is the first day the savings reach
    ``up_front`` plus what it would have earned by then.
    """
    def result(state: BreakEvenState, day: Optional[date] = None) -> Dict[str, Any]:
        return {"state": state.value, "date": day.isoformat() if day else None}

    if up_front is None or saved is None or days < 1:
        return result(BreakEvenState.UNKNOWN)
    if saved >= up_front + forgone_return(up_front, rate_pct, days):
        return result(BreakEvenState.REACHED)
    if saved <= 0:
        return result(BreakEvenState.NOT_AT_THIS_RATE)
    per_day = saved / days
    if not rate_pct:
        left = (up_front - saved) / per_day
        if left > _MAX_BREAK_EVEN_DAYS:
            return result(BreakEvenState.NOT_AT_THIS_RATE)
        return result(BreakEvenState.PROJECTED, today + timedelta(days=round(left)))
    for left in range(1, _MAX_BREAK_EVEN_DAYS + 1):
        if saved + per_day * left >= up_front + forgone_return(up_front, rate_pct, days + left):
            return result(BreakEvenState.PROJECTED, today + timedelta(days=left))
    return result(BreakEvenState.NOT_AT_THIS_RATE)


def summarize(months: Sequence[Mapping[str, Any]], categories: Sequence[str], required: str,
              up_front: Optional[float], rate_pct: float, since: Optional[date], today: date) -> Dict[str, Any]:
    """The part of a savings view every card shares.

    ``months`` run from ``since`` to ``today``; ``required`` is the category
    without which there is no total. A ``rate_pct`` of 0 adds no category.
    """
    if rate_pct and since:
        months = _with_opportunity(months, up_front, rate_pct, since, today)
        categories = (*categories, OPPORTUNITY)
    totals = _totals(months, categories, required)
    days = (today - since).days + 1 if since else 0
    saved = totals["saved_eur"]
    if saved is not None and OPPORTUNITY in totals["counted"]:
        saved -= totals["categories"][OPPORTUNITY]["saved"]
    return {
        "up_front_eur": up_front,
        **totals,
        "break_even": _break_even(up_front, saved, days, today, rate_pct),
        "months": list(months),
    }


def rounded(value: Any) -> Any:
    """Floats to four places, through dicts and lists: the wire needs no more."""
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, dict):
        return {k: rounded(v) for k, v in value.items()}
    return [rounded(v) for v in value] if isinstance(value, list) else value
