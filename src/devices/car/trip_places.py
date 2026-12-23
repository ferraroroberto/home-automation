"""The place name for where the car is parked, worked out on this machine.

A trip's ends are labelled in this order: Home (inside the home radius), one of
the owner's saved places (Settings › Places), the nearest town in the committed
GeoNames list (``assets/geonames``), else "Away". Nothing is asked over the
network, unlike the presence view's reverse geocoder: the car's position never
leaves the app to be named. No coordinate and no place name is ever logged.

The town is the one whose centre is nearest, which is not always the one the
car is in, so beyond :data:`_IN_TOWN_M` the label says "near".

UI-free; the sampler labels parked reads and :mod:`src.devices.car.tesla_history`
stores the label, never the position it came from.
"""

from __future__ import annotations

import gzip
import logging
import zlib
from pathlib import Path
from typing import Optional

from src.devices.car.tesla_client import TeslaPosition
from src.presence.presence_client import distance_m
from src.presence.presence_places import load_presence_places, resolve_place
from src.runtime_files import REPO_ROOT

logger = logging.getLogger(__name__)

HOME_LABEL = "Home"
AWAY_LABEL = "Away"
LOCALITIES_PATH = REPO_ROOT / "assets" / "geonames" / "localities.tsv.gz"

# Within this of a town's centre the car is taken to be in it.
_IN_TOWN_M = 3_000.0
# Beyond this the nearest listed town says nothing useful (sea, or a country
# the list leaves out).
_MAX_TOWN_M = 25_000.0
# One degree of latitude is about 111 km: rows outside the band cannot be near
# enough, and skipping them saves the distance sum for most of the list.
_LAT_BAND_DEG = _MAX_TOWN_M / 110_000.0


def nearest_locality(lat: float, lon: float, path: Optional[Path] = None) -> Optional[str]:
    """The nearest town's name, "near" it when not in it, or ``None`` when none is close.

    The list is read through on each call rather than kept in memory: it is
    needed once per read of a car parked away from home, at most every few minutes.
    """
    best_m, best_name = _MAX_TOWN_M, None
    with gzip.open(path or LOCALITIES_PATH, "rt", encoding="utf-8") as rows:
        for row in rows:
            name, row_lat, row_lon = row.rstrip("\n").split("\t")
            if abs(float(row_lat) - lat) > _LAT_BAND_DEG:
                continue
            away_m = distance_m(lat, lon, float(row_lat), float(row_lon))
            if away_m <= best_m:
                best_m, best_name = away_m, name
    if best_name is None or best_m <= _IN_TOWN_M:
        return best_name
    return f"near {best_name}"


def place_label(position: TeslaPosition) -> Optional[str]:
    """The place name for a position, or ``None`` when it cannot be told from home.

    With no home location set and no name found, "Away" would be a guess.
    """
    if position.at_home:
        return HOME_LABEL
    saved = resolve_place(latitude=position.lat, longitude=position.lon, at_home=False,
                          has_location=True, places=load_presence_places())
    if saved != AWAY_LABEL:
        return saved
    try:
        town = nearest_locality(position.lat, position.lon)
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        logger.warning("⚠️ The town list could not be read: %s", type(exc).__name__)
        town = None
    return town or (AWAY_LABEL if position.at_home is False else None)
