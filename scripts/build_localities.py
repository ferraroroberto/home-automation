"""Rebuild the offline town list the car's trip labels are read from.

Downloads GeoNames' ``cities500`` export (every populated place over 500
people, plus administrative seats), keeps western Europe, and writes
``assets/geonames/localities.tsv.gz``: ``name<TAB>lat<TAB>lon`` per line,
sorted, with no build date so an unchanged source gives identical bytes.

The request names no position: the same public file is fetched whatever the car
did. Run by hand, only when the list needs refreshing:
``python -m scripts.build_localities``. GeoNames data is CC BY 4.0, credited in
``assets/geonames/README.md``.
"""

from __future__ import annotations

import gzip
import io
import logging
import sys
import zipfile

from src.devices.car.trip_places import LOCALITIES_PATH
from src.pooled_http import pooled_request

logger = logging.getLogger(__name__)

SOURCE_URL = "https://download.geonames.org/export/dump/cities500.zip"
COUNTRIES = frozenset("AD AT BE CH DE ES FR GB GI IE IT LU MC NL PT".split())
# Column numbers in GeoNames' tab-separated "geoname" table.
_NAME, _LAT, _LON, _COUNTRY = 1, 4, 5, 8


def build(export: str) -> bytes:
    """The gzipped town list from the text of a GeoNames export (pure)."""
    rows = set()
    for line in export.splitlines():
        cols = line.split("\t")
        if len(cols) > _COUNTRY and cols[_COUNTRY] in COUNTRIES:
            rows.add(f"{cols[_NAME]}\t{float(cols[_LAT]):.4f}\t{float(cols[_LON]):.4f}")
    return gzip.compress("\n".join(sorted(rows)).encode("utf-8"), 9, mtime=0)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    response = pooled_request("GET", SOURCE_URL, timeout=120)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        # security-exempt: the public place list the person who runs this script downloads
        data = build(archive.read("cities500.txt").decode("utf-8"))
    # runtime-write-exempt: a developer tool regenerating a committed asset, never run by the app
    LOCALITIES_PATH.write_bytes(data)
    logger.info("✅ %s: %d bytes", LOCALITIES_PATH.name, len(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
