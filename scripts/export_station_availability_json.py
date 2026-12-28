"""
Export the average bike and dock availability by hour for the
"Bike & Dock Dashboard" card on the JavaScript `Station Savant` page
(`web/station/index.html?station=<station_id>`).

  web/station/json/availability/<file key>.json
      One file per station in `station_status`:
        first_day, last_day:        first and last day averaged
        weekday_days, weekend_days: days averaged, of each kind
        weekday, weekend:           one entry per hour (0-23),
                                    [classic bikes, e-bikes, open docks],
                                    or null if that hour has no snapshots
      <file key>: same as in export_station_pages_json.py.

The card's "Now" line doesn't come from here: the page reads it straight
from Divvy's live station status feed.

Reads `station_status` and `station_status_collections` on Neon, not the
local `divvy_workbench` database, whose snapshots stop on 2026-12-10.

Definitions:
  - classic bikes = num_bikes_available - num_ebikes_available (the feed's
    num_bikes_available counts both kinds, but not scooters)
  - e-bikes = num_ebikes_available; open docks = num_docks_available
  - Hours and days are Chicago time. Weekends are Sat-Sun; holidays count
    as weekdays, as on the rest of the page.
  - Snapshots are averaged within each hour of each day first, then across
    days, so every day counts the same even if some of its snapshots are
    missing.
  - Today is left out, because it isn't over yet.
  - Snapshots with is_installed = FALSE are left out.

Uses every snapshot collected so far, so it takes longer as
`station_status` grows.

Usage:
    python scripts\\export_station_availability_json.py
"""

import shutil
from collections import defaultdict

import keyring
import psycopg

from export_station_pages_json import OUT_DIR, file_key, run, write_json


AVAILABILITY_DIR = OUT_DIR / "availability"


# One row per station, weekday/weekend and hour, plus one row per station
# and weekday/weekend with hour NULL, for the number of days.
AVAILABILITY_SQL = """
    WITH collections AS (
        SELECT collection_id,
               collected_at AT TIME ZONE 'America/Chicago' AS at
        FROM station_status_collections
    ),
    day_hours AS (
        SELECT s.station_id,
               c.at::date                   AS day,
               EXTRACT(HOUR FROM c.at)::int AS hour,
               AVG(s.num_bikes_available
                   - COALESCE(s.num_ebikes_available, 0)) AS classic_bikes,
               AVG(COALESCE(s.num_ebikes_available, 0))   AS ebikes,
               AVG(s.num_docks_available)                 AS open_docks
        FROM station_status s
        JOIN collections c USING (collection_id)
        WHERE c.at < date_trunc('day', now() AT TIME ZONE 'America/Chicago')
          AND s.is_installed IS NOT FALSE
          AND s.num_bikes_available IS NOT NULL
          AND s.num_docks_available IS NOT NULL
        GROUP BY 1, 2, 3
    )
    SELECT station_id,
           EXTRACT(ISODOW FROM day) >= 6 AS is_weekend,
           hour,
           COUNT(DISTINCT day)::int      AS days,
           MIN(day)                      AS first_day,
           MAX(day)                      AS last_day,
           AVG(classic_bikes)::float8    AS classic_bikes,
           AVG(ebikes)::float8           AS ebikes,
           AVG(open_docks)::float8       AS open_docks
    FROM day_hours
    GROUP BY GROUPING SETS (
        (station_id, EXTRACT(ISODOW FROM day) >= 6, hour),
        (station_id, EXTRACT(ISODOW FROM day) >= 6)
    );
"""


def connect_neon():
    url = keyring.get_password("DivvyWorkbench", "neon_url")
    if url is None:
        raise RuntimeError(
            "Neon connection string not found in Windows Credential Manager "
            "(DivvyWorkbench / neon_url)."
        )
    return psycopg.connect(url)


def main():
    with connect_neon() as conn, conn.cursor() as cur:
        rows = run(cur, "station_status averages (Neon)", AVAILABILITY_SQL)
    if not rows:
        raise RuntimeError("No station status snapshots found on Neon.")

    by_station = defaultdict(lambda: {
        "first_day": None, "last_day": None,
        "weekday_days": 0, "weekend_days": 0,
        "weekday": [None] * 24, "weekend": [None] * 24,
    })
    for (sid, is_weekend, hour, days, first_day, last_day,
         classic_bikes, ebikes, open_docks) in rows:
        s = by_station[sid]
        kind = "weekend" if is_weekend else "weekday"
        if hour is None:
            s[f"{kind}_days"] = days
            s["first_day"] = min(filter(None, (s["first_day"], first_day)))
            s["last_day"] = max(filter(None, (s["last_day"], last_day)))
        else:
            s[kind][hour] = [round(v, 2) for v in (classic_bikes, ebikes, open_docks)]

    # Start from an empty folder so no old station files are left behind.
    if AVAILABILITY_DIR.exists():
        shutil.rmtree(AVAILABILITY_DIR)
    AVAILABILITY_DIR.mkdir(parents=True)

    for sid, s in by_station.items():
        s["first_day"] = s["first_day"].isoformat()
        s["last_day"] = s["last_day"].isoformat()
        write_json(AVAILABILITY_DIR / f"{file_key(sid)}.json", s)

    total_bytes = sum(f.stat().st_size for f in AVAILABILITY_DIR.iterdir())
    print("\nSTATION AVAILABILITY JSON EXPORTED")
    print("=" * 55)
    print(f"Folder: {AVAILABILITY_DIR}")
    print(f"Files:  {len(by_station):,} stations, {total_bytes / 1024**2:,.1f} MB")
    print(f"Days:   {min(s['first_day'] for s in by_station.values())} to "
          f"{max(s['last_day'] for s in by_station.values())}")


if __name__ == "__main__":
    main()