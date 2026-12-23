# Town list

`localities.tsv.gz` holds the name and centre of every populated place over about 500 people in western Europe, one `name<TAB>latitude<TAB>longitude` per line. The car's trip labels are read from it on this machine ([tesla.md](../../docs/energy/tesla.md#trip-places)), so no map service is asked where the car was.

Source: [GeoNames](https://www.geonames.org/) `cities500`, licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), reduced to three columns and fifteen countries by `scripts/build_localities.py`, which also refreshes it.
