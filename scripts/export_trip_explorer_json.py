"""
Export the data for the JavaScript `Trip Explorer` page
(`web/trip_explorer/index.html`), so the page can filter trips in the
browser with no server.

  web/trip_explorer/json/index.json
      {"first_day", "last_day", "missing_days": [...], "rideable_types": [...],
       "stations": [...]}
      missing_days: days in the window with no trips loaded (left out of
      per-day averages).
      One entry per station in `all_stations` that is active or has trips in
      the window:
        key            number for this station in the trip files and their
                       names: CRC-32 of the station_id
        station_id, name, lat, lon, is_retired, region, community
        first_trip_day, last_trip_day (last_trip_day: retired stations only)
        departures     trips in this station's departures file
        arrivals       trips in this station's arrivals file

  web/trip_explorer/json/departures/<key>.bin
  web/trip_explorer/json/arrivals/<key>.bin
      The trips that started (departures) and ended (arrivals) at each
      station. A trip between two stations is in both folders, so the page can
      answer a query from either side: a station, or all the stations of a
      neighborhood or Region. Sorted by `started_at`. Binary, little-endian,
      one column after another:
        uint32      n, the number of trips
        uint32 x n  started_at, in minutes since 1970-01-01 (Chicago time)
        uint32 x n  key of the station at the other end (the arrival station
                    in departures, the departure station in arrivals);
                    0 = no station (dockless)
        uint16 x n  duration_min x 10, capped at 6553.5 minutes
        uint8  x n  rider and bike: bit 0 = member; the other bits = position
                    of rideable_type in "rideable_types"
      That's 11 bytes a trip.

Station keys and times don't depend on the window or on the other stations,
so a trip's bytes are the same in every monthly export, and Git only has to
store the new trips instead of the whole folder again. The file names matter
too: Git finds a file's earlier version by the last characters of its name,
and many station_ids end in the same ones, so files are named by key.

Window: the last DAYS days, ending at the last day with trip starts in
`trips_matched`. Trips are filtered by `started_at` in both folders. Trips
with no station at either end are left out.

Reads the local `divvy_workbench` database. Run after build_app_tables.py.

Usage:
    python scripts\\export_trip_explorer_json.py            (last 365 days)
    python scripts\\export_trip_explorer_json.py --days 730
"""

import argparse
import json
import shutil
import struct
import sys
import time
import zlib
from array import array
from datetime import timedelta
from itertools import groupby
from pathlib import Path

import keyring
import psycopg


DEFAULT_DAYS = 365

# Not "data": .gitignore excludes every folder named data/, and these files
# need to be committed for GitHub Pages.
OUT_DIR = Path(__file__).resolve().parent.parent / "web" / "trip_explorer" / "json"

MAX_DURATION = 65535    # largest uint16: 6553.5 minutes


# Last day with trip starts, same as export_station_map_json.py.
LAST_DAY_SQL = "SELECT MAX(started_at)::date FROM trips_matched;"

LOADED_DAYS_SQL = """
    SELECT DISTINCT started_at::date
    FROM trips_matched
    WHERE started_at >= %(first)s
      AND started_at <  %(last)s::date + 1;
"""

RIDEABLE_TYPES_SQL = """
    SELECT DISTINCT rideable_type
    FROM trips_matched
    WHERE started_at >= %(first)s
      AND started_at <  %(last)s::date + 1
    ORDER BY 1;
"""

STATIONS_SQL = """
    WITH used AS (
        SELECT start_station_id AS station_id
        FROM trips_matched
        WHERE started_at >= %(first)s AND started_at < %(last)s::date + 1
        UNION
        SELECT end_station_id
        FROM trips_matched
        WHERE started_at >= %(first)s AND started_at < %(last)s::date + 1
    ),
    first_trip AS (
        SELECT station_id, MIN(usage_date) AS first_trip_day
        FROM station_daily_usage
        GROUP BY station_id
    )
    SELECT a.station_id, a.name, a.lat::float8, a.lon::float8,
           COALESCE(a.is_retired, FALSE), c.region, c.community,
           f.first_trip_day, a.last_trip_at::date
    FROM all_stations a
    LEFT JOIN used u                      USING (station_id)
    LEFT JOIN first_trip f                USING (station_id)
    LEFT JOIN station_community_areas sca USING (station_id)
    LEFT JOIN community_areas c           USING (area_number)
    WHERE NOT COALESCE(a.is_retired, FALSE) OR u.station_id IS NOT NULL
    ORDER BY a.name, a.station_id;
"""

# `started_at` is a timestamp in Chicago time, so its epoch is too.
# ride_id in the ORDER BY keeps ties in the same order in every export.
TRIPS_SQL = """
    SELECT {here}_station_id,
           FLOOR(EXTRACT(EPOCH FROM started_at) / 60)::bigint,
           {other}_station_id,
           ROUND(duration_min * 10)::bigint,
           member_casual = 'member',
           rideable_type
    FROM trips_matched
    WHERE started_at >= %(first)s
      AND started_at <  %(last)s::date + 1
      AND {here}_station_id IS NOT NULL
    ORDER BY {here}_station_id, started_at, ride_id;
"""

# folder -> which end of the trip its files are grouped by, and the other end.
FOLDERS = {"departures": ("start", "end"), "arrivals": ("end", "start")}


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


def station_key(station_id):
    return zlib.crc32(station_id.encode("utf-8"))


def little_endian(typecode, values):
    column = array(typecode, values)
    if sys.byteorder == "big":
        column.byteswap()
    return column.tobytes()


def write_trips(path, rows, type_code):
    """Write one station's trips; returns the number of trips."""
    started, other, duration, flags = [], [], [], []
    for _sid, minute, other_id, tenths, is_member, rideable_type in rows:
        started.append(minute)
        other.append(0 if other_id is None else station_key(other_id))
        duration.append(min(max(tenths or 0, 0), MAX_DURATION))
        flags.append(int(is_member) | type_code[rideable_type] << 1)
    path.write_bytes(
        struct.pack("<I", len(started))
        + little_endian("I", started)
        + little_endian("I", other)
        + little_endian("H", duration)
        + bytes(flags)
    )
    return len(started)


def export_folder(conn, folder, window, type_code):
    """Write every station's file in one folder; returns {station_id: trips}."""
    print(f"Writing {folder}...", end=" ", flush=True)
    start = time.time()
    # Start from an empty folder so no old trip files are left behind.
    out = OUT_DIR / folder
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    here, other = FOLDERS[folder]
    counts = {}
    # A named cursor streams the trips instead of loading them all.
    with conn.cursor(name=folder) as cur:
        cur.itersize = 50_000
        cur.execute(TRIPS_SQL.format(here=here, other=other), window)
        for sid, rows in groupby(cur, key=lambda row: row[0]):
            counts[sid] = write_trips(out / f"{station_key(sid)}.bin", rows, type_code)
    print(f"{sum(counts.values()):,} trips ({time.time() - start:.0f}s)")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help=f"days to include (default {DEFAULT_DAYS})")
    args = parser.parse_args()

    # Keep in step with the uint32 ("I") and uint16 ("H") columns above.
    assert array("I").itemsize == 4 and array("H").itemsize == 2

    with connect() as conn:
        with conn.cursor() as cur:
            last_day = cur.execute(LAST_DAY_SQL).fetchone()[0]
            if last_day is None:
                raise RuntimeError("trips_matched is empty.")
            first_day = last_day - timedelta(days=args.days - 1)
            window = {"first": first_day, "last": last_day}
            print(f"Window: {first_day} to {last_day} ({args.days} days)")

            print("Reading stations...")
            loaded = {r[0] for r in cur.execute(LOADED_DAYS_SQL, window)}
            rideable_types = [r[0] for r in cur.execute(RIDEABLE_TYPES_SQL, window)]
            station_rows = cur.execute(STATIONS_SQL, window).fetchall()

        # Two stations with the same key would be mixed up.
        keys = {0: "(no station)"}
        for sid, *_ in station_rows:
            if station_key(sid) in keys:
                raise RuntimeError(f"Key clash: {sid} and {keys[station_key(sid)]}")
            keys[station_key(sid)] = sid

        type_code = {t: i for i, t in enumerate(rideable_types)}
        departures = export_folder(conn, "departures", window, type_code)
        arrivals = export_folder(conn, "arrivals", window, type_code)

    # The departures folder was called trips/ until 2026-12-16.
    if (OUT_DIR / "trips").exists():
        shutil.rmtree(OUT_DIR / "trips")

    stations = []
    for (sid, name, lat, lon, retired, region, community, first_trip_day,
         last_trip_day) in station_rows:
        stations.append({
            "key": station_key(sid),
            "station_id": sid,
            "name": name,
            "lat": None if lat is None else round(lat, 6),
            "lon": None if lon is None else round(lon, 6),
            "is_retired": retired,
            "region": region,
            # Same names as export_station_pages_json.py.
            "community": community.title().replace("Mck", "McK") if community else None,
            "first_trip_day": first_trip_day.isoformat() if first_trip_day else None,
            "last_trip_day": last_trip_day.isoformat() if retired and last_trip_day else None,
            "departures": departures.get(sid, 0),
            "arrivals": arrivals.get(sid, 0),
        })

    window_days = (first_day + timedelta(days=i) for i in range(args.days))
    (OUT_DIR / "index.json").write_text(json.dumps({
        "first_day": first_day.isoformat(),
        "last_day": last_day.isoformat(),
        "missing_days": [d.isoformat() for d in window_days if d not in loaded],
        "rideable_types": rideable_types,
        "stations": stations,
    }, separators=(",", ":")), encoding="utf-8")

    print("\nTRIP EXPLORER DATA EXPORTED")
    print("=" * 55)
    print(f"Folder:      {OUT_DIR}")
    print(f"index.json:  {len(stations):,} stations "
          f"({(OUT_DIR / 'index.json').stat().st_size / 1024:,.0f} kB)")
    for folder in FOLDERS:
        sizes = [f.stat().st_size for f in (OUT_DIR / folder).iterdir()]
        print(f"{folder + '/:':<13}{len(sizes):,} files, "
              f"{sum(sizes) / 1024**2:,.1f} MB "
              f"(largest {max(sizes, default=0) / 1024:,.0f} kB)")
    unknown = (set(departures) | set(arrivals)) - {s["station_id"] for s in stations}
    if unknown:
        print(f"WARNING: {len(unknown)} stations with trips aren't in "
              f"all_stations: {', '.join(sorted(unknown)[:5])}")


if __name__ == "__main__":
    main()
