# Data structure

**Settings › Data structure** shows how the app's own SQLite databases are built: one row per database with its table count, opening a sheet with the tables as a list or a tappable diagram, one table with its neighbours, columns, links and indexes, and **Copy Mermaid**. It is read live from each file, so it cannot go stale.

## The databases

`src/data_structure/__init__.py` lists them, each path read from the module that writes the file, so every env override applies to the viewer too.

| Row | File | Written by |
| --- | --- | --- |
| Energy history | `energy_history.sqlite3` | `src/energy/meters/energy_history.py` |
| Activity and readings | `telemetry.sqlite3` | `src/telemetry.py` |
| Network history | `network_history.sqlite3` | `src/network/network_history.py` |
| Wi-Fi survey | `network_survey.sqlite3` | `src/network/network_survey.py` |
| Tesla history | `tesla_history.sqlite3` | `src/devices/car/tesla_history.py` |
| Usage log | `usage.sqlite3` | `src/usage_log.py` |

A new database gets a row here and in `databases()` in the same change.

## Read-only

The reader (`src/data_structure/schema_routes.py`, vendored from `project-scaffolding`) opens each file read-only, selects no row, sends no path, default, view or index SQL, and creates no file beside a database. A file that is missing, busy or unreadable reads **Unknown** with the reason, never as a database with no tables: a feature that has never run (Tesla sampling off, no Wi-Fi survey taken) shows this way.

`GET /api/schema` sits behind the same bearer middleware as every `/api` route and is asked only when Settings opens, never polled.

## Copy over plain HTTP

Without HTTPS the browser has no clipboard API, so `app/webapp/static/settings/data-structure.js` copies from a selected textarea placed inside the open sheet. The page behind a modal dialog is inert, so a textarea outside the sheet copies nothing.
