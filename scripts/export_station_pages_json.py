"""
Export the data for the JavaScript `Station Savant` page
(`web/station/index.html?station=<station_id>`) as JSON, so the page can
run as a static site with no server.

  web/station/json/meta.json
      {"data_start", "data_end", "daily_first_day", "months": {"2026-11":
       [days, weekday_days, weekend_days], ...}, "percentile_period",
       "min_ranked_days", "rush_hour_label"}
      Loaded days per month (days with any trips, up to data_end), for
      per-day averages.

  web/station/json/stations/<file key>.json
      One file per station in `all_stations` (active and retired):
        station_id, name, is_retired, lat, lon, capacity, region, community,
        first_trip_day, last_trip_day (retired stations only),
        years:   [[year, arrivals, departures, rush_share, days], ...]
        months:  [["2026-11", departures, arrivals, member_share,
                   ebike_share, median_min], ...]
        total:   {departures, arrivals, member_share, ebike_share, median_min}
        hourly:  {"weekday": [[departures, arrivals] x 24], "weekend": [...]}
        daily:   [["2026-11-30", departures, arrivals], ...]  (last
                 DAILY_DAYS days, one row per loaded day, zero-trip days
                 included)
        trip_ends: for the trip map, over the last TRIP_MAP_DAYS days:
                 {"went": [[lat, lng, station name or null, trips], ...],
                  "came_from": [...],
                  "round_trips": {"went": n, "came_from": n}}
                 went = where trips that started here (by `started_at`)
                 ended; came_from = where trips that ended here (by
                 `ended_at`) started. A trip end at a station uses the
                 station's location; a dockless end (no station; name null)
                 uses the trip's own coordinates rounded to 3 decimals
                 (a ~100 m grid), so nearby dockless ends share one dot.
                 Dockless ends outside CHICAGO_BOUNDS are left out (bad
                 coordinates). Round trips (back to this station) are only
                 counted. Sorted by trips, largest first.
        percentiles: the station's `station_percentiles` row, or null
      <file key>: the station_id with every character other than A-Z, a-z,
      0-9 and "-" written as "_" + its UTF-8 bytes in hex. fileKey() in
      web/station/index.html does the same.

Same definitions as the Streamlit queries in app/queries.py: departures by
`started_at`, arrivals by `ended_at`, weekends Sat-Sun, rush hour = weekday
hours RUSH_HOURS (keep in step with RUSH_HOURS in build_app_tables.py).
One difference: data ends at the last day with trip starts
(MAX(started_at)::date), so arrivals after midnight on that day (e.g. a
nearly empty Dec 1) are left out.

The page's search reads web/station_map/json/stations.json (from
export_station_map_json.py).

Reads the local `divvy_workbench` database. Run after build_app_tables.py.
Each query reads all of `trips_matched` once, so expect a few minutes.

Usage:
    python scripts\\export_station_pages_json.py
"""

import json
import shutil
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import keyring
import psycopg


DAILY_DAYS = 100

# Trip map: days covered, and the box (lat, lng) dockless trip ends must
# fall in. Same box as CHICAGO_BOUNDS in station_savant.py.
TRIP_MAP_DAYS = 30
CHICAGO_BOUNDS = ((41.5, 42.3), (-88.2, -87.4))

# Keep in step with RUSH_HOURS in build_app_tables.py and RUSH_HOUR_LABEL in
# station_savant.py.
RUSH_HOURS = (7, 8, 16, 17)
RUSH_HOUR_LABEL = "7–9am or 4–6pm"

# Keep in step with PERCENTILE_START / PERCENTILE_END and MIN_RANKED_DAYS in
# build_app_tables.py.
PERCENTILE_PERIOD = "2026"
MIN_RANKED_DAYS = 30

# Not "data": .gitignore excludes every folder named data/, and these files
# need to be committed for GitHub Pages.
OUT_DIR = Path(__file__).resolve().parent.parent / "web" / "station" / "json"


BOUNDS_SQL = """
    SELECT MIN(started_at)::date, MAX(started_at)::date FROM trips_matched;
"""

LOADED_DATES_SQL = """
    SELECT DISTINCT usage_date
    FROM station_daily_usage
    WHERE usage_date <= %(end)s
    ORDER BY 1;
"""

STATIONS_SQL = """
    SELECT a.station_id, a.name, COALESCE(a.is_retired, FALSE),
           a.lat::float8, a.lon::float8, a.capacity, a.last_trip_at,
           c.region, c.community
    FROM all_stations a
    LEFT JOIN station_community_areas sca USING (station_id)
    LEFT JOIN community_areas c          USING (area_number)
    ORDER BY a.station_id;
"""

FIRST_TRIP_SQL = """
    SELECT station_id, MIN(usage_date)
    FROM station_daily_usage
    GROUP BY station_id;
"""

# Every trip counts once at each end: a departure at its start station
# (by `started_at`) and an arrival at its end station (by `ended_at`).
ENDPOINTS = """
    WITH endpoints AS (
        SELECT start_station_id AS station_id,
               started_at       AS at,
               TRUE             AS is_departure,
               rideable_type, member_casual, duration_min
        FROM trips_matched
        WHERE start_station_id IS NOT NULL

        UNION ALL

        SELECT end_station_id, ended_at, FALSE,
               rideable_type, member_casual, duration_min
        FROM trips_matched
        WHERE end_station_id IS NOT NULL
          AND ended_at < %(end)s::date + 1
    )
"""

MONTHLY_SQL = ENDPOINTS + """
    SELECT station_id,
           to_char(date_trunc('month', at), 'YYYY-MM')       AS month,
           GROUPING(to_char(date_trunc('month', at), 'YYYY-MM')) = 1
                                                              AS is_total,
           COUNT(*) FILTER (WHERE is_departure)::int          AS departures,
           COUNT(*) FILTER (WHERE NOT is_departure)::int      AS arrivals,
           AVG((member_casual = 'member')::int)::float8       AS member_share,
           AVG((rideable_type = 'electric_bike')::int)::float8 AS ebike_share,
           (percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_min)
                FILTER (WHERE is_departure))::float8          AS median_min
    FROM endpoints
    GROUP BY GROUPING SETS (
        (station_id, to_char(date_trunc('month', at), 'YYYY-MM')),
        (station_id)
    );
"""

HOURLY_SQL = ENDPOINTS + """
    SELECT station_id,
           EXTRACT(ISODOW FROM at) >= 6                   AS is_weekend,
           EXTRACT(HOUR FROM at)::int                     AS hour,
           COUNT(*) FILTER (WHERE is_departure)::int      AS departures,
           COUNT(*) FILTER (WHERE NOT is_departure)::int  AS arrivals
    FROM endpoints
    GROUP BY 1, 2, 3;
"""

YEARLY_SQL = ENDPOINTS + f"""
    SELECT station_id,
           EXTRACT(YEAR FROM at)::int                     AS year,
           COUNT(*) FILTER (WHERE NOT is_departure)::int  AS arrivals,
           COUNT(*) FILTER (WHERE is_departure)::int      AS departures,
           AVG((EXTRACT(ISODOW FROM at) < 6
                AND EXTRACT(HOUR FROM at) IN {RUSH_HOURS})::int)::float8
                                                          AS rush_share
    FROM endpoints
    GROUP BY 1, 2;
"""

DAILY_SQL = """
    SELECT station_id, usage_date,
           SUM(departures)::int, SUM(arrivals)::int
    FROM station_daily_usage
    WHERE usage_date BETWEEN %(start)s AND %(end)s
    GROUP BY 1, 2;
"""

(LAT_LO, LAT_HI), (LNG_LO, LNG_HI) = CHICAGO_BOUNDS


def trip_ends_sql(here, here_at, other):
    """
    Trip ends for the trip map, for every station at once. here = "start"
    (went: grouped by where trips that started here ended) or "end"
    (came_from). The other end is a station_id, or (dockless) the trip's own
    coordinates rounded to 3 decimals.
    """
    return f"""
        SELECT m.{here}_station_id,
               m.{other}_station_id,
               CASE WHEN m.{other}_station_id IS NULL
                    THEN ROUND(t.{other}_lat::numeric, 3)::float8 END,
               CASE WHEN m.{other}_station_id IS NULL
                    THEN ROUND(t.{other}_lng::numeric, 3)::float8 END,
               COUNT(*)::int
        FROM trips_matched m
        JOIN trips t USING (ride_id)
        WHERE m.{here}_station_id IS NOT NULL
          AND m.{here_at} >= %(start)s
          AND m.{here_at} <  %(end)s::date + 1
          AND (m.{other}_station_id IS NOT NULL
               OR (t.{other}_lat BETWEEN {LAT_LO} AND {LAT_HI}
                   AND t.{other}_lng BETWEEN {LNG_LO} AND {LNG_HI}))
        GROUP BY 1, 2, 3, 4;
    """


WENT_SQL = trip_ends_sql("start", "started_at", "end")
CAME_FROM_SQL = trip_ends_sql("end", "ended_at", "start")

PERCENTILES_SQL = "SELECT * FROM station_percentiles;"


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


def file_key(station_id):
    """Safe file name for a station_id (same as fileKey() in the page)."""
    out = []
    for ch in station_id:
        if ch.isascii() and (ch.isalnum() or ch == "-"):
            out.append(ch)
        else:
            out.extend(f"_{b:02x}" for b in ch.encode("utf-8"))
    return "".join(out)


def clean(value):
    """A database value as plain JSON: dates as ISO text, floats rounded."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        return round(value, 4)
    return value


def write_json(path, data):
    """Compact JSON (no spaces), to keep the files small."""
    path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")


def run(cur, label, sql, params=None):
    print(f"Reading {label}...", end=" ", flush=True)
    start = time.time()
    cur.execute(sql, params)
    rows = cur.fetchall()
    print(f"{len(rows):,} rows ({time.time() - start:.0f}s)")
    return rows


def main():
    with connect() as conn, conn.cursor() as cur:
        cur.execute(BOUNDS_SQL)
        data_start, data_end = cur.fetchone()
        if data_end is None:
            raise RuntimeError("trips_matched is empty.")
        window = {"end": data_end}
        daily_start = data_end - timedelta(days=DAILY_DAYS - 1)
        trip_start = data_end - timedelta(days=TRIP_MAP_DAYS - 1)
        trip_window = {"start": trip_start, "end": data_end}
        print(f"Loaded data: {data_start} to {data_end}")

        loaded = [r[0] for r in run(cur, "loaded dates", LOADED_DATES_SQL, window)]
        stations = run(cur, "stations", STATIONS_SQL)
        first_trip = dict(run(cur, "first trip days", FIRST_TRIP_SQL))
        monthly = run(cur, "monthly stats", MONTHLY_SQL, window)
        hourly = run(cur, "hourly counts", HOURLY_SQL, window)
        yearly = run(cur, "yearly stats", YEARLY_SQL, window)
        daily = run(cur, "daily counts", DAILY_SQL,
                    {"start": daily_start, "end": data_end})
        went = run(cur, "trip map (went)", WENT_SQL, trip_window)
        came_from = run(cur, "trip map (came from)", CAME_FROM_SQL, trip_window)
        cur.execute(PERCENTILES_SQL)
        pct_columns = [c.name for c in cur.description]
        percentiles = {
            row[0]: {col: clean(v) for col, v in zip(pct_columns, row)
                     if col != "station_id"}
            for row in cur.fetchall()
        }

    # Loaded days per month, for per-day averages.
    months_meta = defaultdict(lambda: [0, 0, 0])
    for d in loaded:
        m = months_meta[d.strftime("%Y-%m")]
        m[0] += 1
        m[1 if d.isoweekday() < 6 else 2] += 1

    # Group each query's rows by station.
    by_station = defaultdict(lambda: {
        "months": [], "total": None, "years": [],
        "hourly": {"weekday": [[0, 0] for _ in range(24)],
                   "weekend": [[0, 0] for _ in range(24)]},
        "daily": {},
    })
    for sid, month, is_total, dep, arr, member, ebike, median in monthly:
        values = [dep, arr, clean(member), clean(ebike), clean(median)]
        if is_total:
            by_station[sid]["total"] = dict(zip(
                ["departures", "arrivals", "member_share", "ebike_share",
                 "median_min"], values))
        else:
            by_station[sid]["months"].append([month] + values)
    for sid, is_weekend, hour, dep, arr in hourly:
        by_station[sid]["hourly"]["weekend" if is_weekend else "weekday"][hour] = [dep, arr]
    for sid, year, arr, dep, rush in yearly:
        by_station[sid]["years"].append([year, arr, dep, clean(rush)])
    for sid, day, dep, arr in daily:
        by_station[sid]["daily"][day] = [dep, arr]

    # Trip map: station ends get the station's name and location.
    places = {sid: (name, lat, lon) for sid, name, _r, lat, lon, *_ in stations}
    trip_ends = defaultdict(lambda: {"went": [], "came_from": [],
                                     "round_trips": {"went": 0, "came_from": 0}})
    for direction, rows in (("went", went), ("came_from", came_from)):
        for sid, other, cell_lat, cell_lng, trips in rows:
            ends = trip_ends[sid]
            if other == sid:
                ends["round_trips"][direction] += trips
            elif other is None:
                ends[direction].append([cell_lat, cell_lng, None, trips])
            elif other in places and places[other][1] is not None:
                name, lat, lon = places[other]
                ends[direction].append([round(lat, 5), round(lon, 5), name, trips])
    for ends in trip_ends.values():
        for direction in ("went", "came_from"):
            ends[direction].sort(key=lambda e: -e[3])

    daily_days = [d for d in loaded if d >= daily_start]

    # Start from an empty folder so no old station files are left behind.
    stations_dir = OUT_DIR / "stations"
    if stations_dir.exists():
        shutil.rmtree(stations_dir)
    stations_dir.mkdir(parents=True)

    write_json(OUT_DIR / "meta.json", {
        "data_start": data_start.isoformat(),
        "data_end": data_end.isoformat(),
        "daily_first_day": daily_start.isoformat(),
        "trip_map_first_day": trip_start.isoformat(),
        "months": dict(sorted(months_meta.items())),
        "percentile_period": PERCENTILE_PERIOD,
        "min_ranked_days": MIN_RANKED_DAYS,
        "rush_hour_label": RUSH_HOUR_LABEL,
    })

    keys = {}
    with_trips = 0
    for (sid, name, retired, lat, lon, capacity, last_trip_at,
         region, community) in stations:
        key = file_key(sid)
        # Windows file names ignore case, so two keys must not differ only
        # in case.
        if key.lower() in keys:
            raise RuntimeError(f"File name clash: {sid} and {keys[key.lower()]}")
        keys[key.lower()] = sid

        s = by_station.get(sid)
        first = first_trip.get(sid)
        last = clean(last_trip_at) if retired and last_trip_at else None

        # Loaded days in service, per year: first trip day to last trip day
        # (retired) or to the last loaded day (active). Same as
        # service_days_by_year() in station_savant.py.
        days_by_year = defaultdict(int)
        if first:
            last_day = date.fromisoformat(last) if last else data_end
            for d in loaded:
                if first <= d <= last_day:
                    days_by_year[d.year] += 1

        record = {
            "station_id": sid,
            "name": name,
            "is_retired": retired,
            "lat": clean(lat),
            "lon": clean(lon),
            "capacity": clean(capacity),
            "region": region,
            "community": community.title().replace("Mck", "McK") if community else None,
            "first_trip_day": clean(first),
            "last_trip_day": last,
            "percentiles": percentiles.get(sid),
        }
        if s:
            with_trips += 1
            record.update({
                "years": [y + [days_by_year[y[0]]] for y in sorted(s["years"])],
                "months": sorted(s["months"]),
                "total": s["total"],
                "hourly": s["hourly"],
                "daily": [[d.isoformat()] + s["daily"].get(d, [0, 0])
                          for d in daily_days],
            })
        if sid in trip_ends:
            record["trip_ends"] = trip_ends[sid]
        write_json(stations_dir / f"{key}.json", record)

    total_bytes = sum(f.stat().st_size for f in stations_dir.iterdir())
    print("\nSTATION PAGE JSON EXPORTED")
    print("=" * 55)
    print(f"Folder:     {OUT_DIR}")
    print(f"stations/:  {len(stations):,} files ({with_trips:,} with trips), "
          f"{total_bytes / 1024**2:,.1f} MB")
    print(f"meta.json:  {data_start} to {data_end}, "
          f"{len(months_meta)} months loaded")


if __name__ == "__main__":
    main()