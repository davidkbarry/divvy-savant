"""
Export the data for the JavaScript `Station Map` page (`web/station_map/`)
as JSON files, so the page can run as a static site with no server.

  web/station_map/json/stations.json
      {"first_day", "last_day", "days", "stations": [...]}
      One entry per station with a location (active stations, plus retired
      stations with trips in the window). Position in the list is the
      station's number `n`, used by the flow files:
        n, station_id, name, lat, lon, is_retired, region,
        departures, arrivals   (totals over the window)

  web/station_map/json/flows/<n>.json
      {"went": [[m, trips], ...], "came_from": [[m, trips], ...]}
      went:      trips that started at station n and ended at station m
      came_from: trips that started at station m and ended at station n
      Sorted by trips, largest first. Round trips (n to n) are included.

Window: the last DAYS days, ending at the last day with trip starts in
`trips_matched`. Departures and arrivals in `stations.json` come from
`station_daily_usage` (departures by `started_at`, arrivals by `ended_at`,
same as the station pages). Flows count each trip once, by `started_at`,
so a trip that starts on the window's first day and ends the day before
can differ by one. Trips with no start or end station (dockless) are left
out of the flows.

Reads the local `divvy_workbench` database. Run after build_app_tables.py.

Usage:
    python scripts\\export_station_map_json.py            (last 365 days)
    python scripts\\export_station_map_json.py --days 90
"""

import argparse
import json
import shutil
from datetime import timedelta
from pathlib import Path

import keyring
import psycopg


DEFAULT_DAYS = 365

# Not "data": .gitignore excludes every folder named data/, and these files
# need to be committed for GitHub Pages.
OUT_DIR = Path(__file__).resolve().parent.parent / "web" / "station_map" / "json"


# Last day with trip starts. Not MAX(usage_date) from station_daily_usage:
# rides that start on the last loaded day and end after midnight count as
# arrivals on the next day, which would add a nearly empty day.
LAST_DAY_SQL = "SELECT MAX(started_at)::date FROM trips_matched;"

STATIONS_SQL = """
    WITH activity AS (
        SELECT station_id,
               SUM(departures)::int AS departures,
               SUM(arrivals)::int   AS arrivals
        FROM station_daily_usage
        WHERE usage_date BETWEEN %(first)s AND %(last)s
        GROUP BY station_id
    )
    SELECT a.station_id,
           a.name,
           a.lat::float8,
           a.lon::float8,
           COALESCE(a.is_retired, FALSE) AS is_retired,
           c.region,
           COALESCE(v.departures, 0)     AS departures,
           COALESCE(v.arrivals, 0)       AS arrivals
    FROM all_stations a
    LEFT JOIN activity v                 USING (station_id)
    LEFT JOIN station_community_areas sca USING (station_id)
    LEFT JOIN community_areas c          USING (area_number)
    WHERE a.lat IS NOT NULL
      AND a.lon IS NOT NULL
      AND (NOT COALESCE(a.is_retired, FALSE) OR v.station_id IS NOT NULL)
    ORDER BY a.name, a.station_id;
"""

FLOWS_SQL = """
    SELECT start_station_id, end_station_id, COUNT(*)::int AS trips
    FROM trips_matched
    WHERE started_at >= %(first)s
      AND started_at <  %(last)s::date + 1
      AND start_station_id IS NOT NULL
      AND end_station_id   IS NOT NULL
    GROUP BY start_station_id, end_station_id;
"""


def connect():
    password = keyring.get_password("DivvyWorkbench", "postgres")
    if password is None:
        raise RuntimeError(
            "PostgreSQL credentials not found in Windows Credential Manager."
        )
    conn = psycopg.connect(
        dbname="divvy_workbench",
        user="postgres",
        password=password,
        host="localhost",
        port=5432,
    )
    # Divvy timestamps are Chicago local time; keep dates in Chicago time.
    conn.execute("SET TIME ZONE 'America/Chicago';")
    return conn


def write_json(path, data):
    """Compact JSON (no spaces), to keep the files small."""
    path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help=f"loaded days to include (default {DEFAULT_DAYS})")
    args = parser.parse_args()

    with connect() as conn, conn.cursor() as cur:
        cur.execute(LAST_DAY_SQL)
        last_day = cur.fetchone()[0]
        if last_day is None:
            raise RuntimeError("trips_matched is empty.")
        first_day = last_day - timedelta(days=args.days - 1)
        window = {"first": first_day, "last": last_day}

        print(f"Window: {first_day} to {last_day} ({args.days} days)")
        print("Reading stations...")
        cur.execute(STATIONS_SQL, window)
        station_rows = cur.fetchall()

        print("Reading flows (station to station trip counts)...")
        cur.execute(FLOWS_SQL, window)
        flow_rows = cur.fetchall()

    # Station number n = position in stations.json.
    stations = []
    number = {}
    for n, (sid, name, lat, lon, retired, region, dep, arr) in enumerate(
            station_rows):
        number[sid] = n
        stations.append({
            "n": n,
            "station_id": sid,
            "name": name,
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "is_retired": retired,
            "region": region,
            "departures": dep,
            "arrivals": arr,
        })

    went = [[] for _ in stations]
    came_from = [[] for _ in stations]
    skipped_trips = 0
    for start_id, end_id, trips in flow_rows:
        s, e = number.get(start_id), number.get(end_id)
        if s is None or e is None:      # station has no location
            skipped_trips += trips
            continue
        went[s].append([e, trips])
        came_from[e].append([s, trips])

    # Start from an empty folder so no old flow files are left behind.
    flows_dir = OUT_DIR / "flows"
    if flows_dir.exists():
        shutil.rmtree(flows_dir)
    flows_dir.mkdir(parents=True)

    write_json(OUT_DIR / "stations.json", {
        "first_day": first_day.isoformat(),
        "last_day": last_day.isoformat(),
        "days": args.days,
        "stations": stations,
    })
    for n in range(len(stations)):
        write_json(flows_dir / f"{n}.json", {
            "went": sorted(went[n], key=lambda p: -p[1]),
            "came_from": sorted(came_from[n], key=lambda p: -p[1]),
        })

    flow_bytes = sum(f.stat().st_size for f in flows_dir.iterdir())
    station_bytes = (OUT_DIR / "stations.json").stat().st_size
    print("\nSTATION MAP JSON EXPORTED")
    print("=" * 55)
    print(f"Folder:         {OUT_DIR}")
    print(f"stations.json:  {len(stations):,} stations "
          f"({station_bytes / 1024:,.0f} kB)")
    print(f"flows/:         {len(stations):,} files, "
          f"{sum(map(len, went)):,} station pairs "
          f"({flow_bytes / 1024**2:,.1f} MB)")
    if skipped_trips:
        print(f"Left out:       {skipped_trips:,} trips at stations "
              f"with no location")


if __name__ == "__main__":
    main()