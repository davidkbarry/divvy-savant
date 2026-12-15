"""
Export the data for the JavaScript homepage (`web/index.html`) as JSON, so
the page can run as a static site with no server.

  web/json/trends.json
      Neighborhood Trends: for each Region, the top stations by change in
      avg arrivals + departures per day over the last RECENT_DAYS days,
      compared with the last BASE_DAYS days.
        {"last_day", "recent_first_day", "base_first_day", "recent_days",
         "base_days", "min_history_days", "min_base_per_day",
         "regions": {"North": [{rank, station_id, name, community,
                                recent_per_day, base_per_day, change}, ...],
                     ...}}
      change: 0.18 = +18%.

Same rules as q.region_trending() in app/queries.py (TRENDS_SQL below is a
copy of its SQL) and the TREND_* settings in app/station_savant.py. Keep
all three in step until the Streamlit homepage retires.

The homepage's station search and map read
web/station_map/json/stations.json (from export_station_map_json.py).

Reads the local `divvy_workbench` database. Run after build_app_tables.py.

Usage:
    python scripts\\export_homepage_json.py
"""

import json
from datetime import timedelta
from pathlib import Path

import keyring
import psycopg


# Keep in step with TREND_* and LEADER_TOP in station_savant.py.
RECENT_DAYS = 30
BASE_DAYS = 365
MIN_HISTORY_DAYS = 60
MIN_BASE_PER_DAY = 2.0
TOP = 10

# Not "data": .gitignore excludes every folder named data/, and these files
# need to be committed for GitHub Pages.
OUT_DIR = Path(__file__).resolve().parent.parent / "web" / "json"


# Last day with trip starts (same as in q.region_trending()).
LAST_DAY_SQL = "SELECT MAX(started_at)::date FROM trips_matched;"

# Copy of the SQL in q.region_trending() (app/queries.py).
TRENDS_SQL = """
    WITH bounds AS (
        SELECT MAX(started_at)::date                    AS last_day,
               MAX(started_at)::date - (%(recent)s - 1) AS recent_first,
               MAX(started_at)::date - (%(base)s - 1)   AS base_first
        FROM trips_matched
    ),
    daily AS (
        SELECT u.station_id, u.usage_date,
               SUM(u.arrivals + u.departures) AS total
        FROM station_daily_usage u, bounds b
        WHERE u.usage_date BETWEEN b.base_first AND b.last_day
        GROUP BY u.station_id, u.usage_date
    ),
    loaded AS (
        SELECT DISTINCT usage_date AS d FROM daily
    ),
    first_trip AS (
        SELECT station_id, MIN(usage_date) AS first_day
        FROM daily
        GROUP BY station_id
    ),
    -- Every loaded day from each station's first trip on, so days
    -- with no trips count as zero.
    station_days AS (
        SELECT f.station_id, l.d, l.d >= b.recent_first AS is_recent
        FROM first_trip f
        JOIN loaded l ON l.d >= f.first_day
        CROSS JOIN bounds b
    ),
    stats AS (
        SELECT sd.station_id,
               COUNT(*)                                  AS base_n,
               COUNT(*) FILTER (WHERE sd.is_recent)      AS recent_n,
               COALESCE(SUM(dy.total), 0)                AS base_total,
               COALESCE(SUM(dy.total) FILTER (WHERE sd.is_recent), 0)
                                                         AS recent_total
        FROM station_days sd
        LEFT JOIN daily dy
               ON dy.station_id = sd.station_id AND dy.usage_date = sd.d
        GROUP BY sd.station_id
    ),
    avgs AS (
        SELECT station_id,
               recent_total::float8 / recent_n AS recent_per_day,
               base_total::float8 / base_n     AS base_per_day
        FROM stats
        WHERE recent_n > 0
          AND base_n >= %(min_history)s
          AND base_total::float8 / base_n >= %(min_base)s
    ),
    ranked AS (
        SELECT c.region, v.station_id, a.name, c.community,
               v.recent_per_day, v.base_per_day,
               v.recent_per_day / v.base_per_day - 1 AS change,
               ROW_NUMBER() OVER (
                   PARTITION BY c.region
                   ORDER BY v.recent_per_day / v.base_per_day DESC, a.name
               ) AS rank
        FROM avgs v
        JOIN station_community_areas sca USING (station_id)
        JOIN community_areas c USING (area_number)
        JOIN all_stations a USING (station_id)
    )
    SELECT r.region, r.rank, r.station_id, r.name, r.community,
           r.recent_per_day, r.base_per_day, r.change,
           b.recent_first AS recent_first_day,
           b.base_first   AS base_first_day,
           b.last_day
    FROM ranked r, bounds b
    WHERE r.rank <= %(top)s
    ORDER BY r.region, r.rank;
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


def community_label(community):
    """'LINCOLN PARK' -> 'Lincoln Park' (and 'MCKINLEY PARK' -> 'McKinley Park').
    Same as community_label() in station_savant.py."""
    return community.title().replace("Mck", "McK")


def main():
    with connect() as conn, conn.cursor() as cur:
        cur.execute(LAST_DAY_SQL)
        last_day = cur.fetchone()[0]
        if last_day is None:
            raise RuntimeError("trips_matched is empty.")

        print("Reading Neighborhood Trends...")
        cur.execute(TRENDS_SQL, {
            "recent": RECENT_DAYS, "base": BASE_DAYS,
            "min_history": MIN_HISTORY_DAYS, "min_base": MIN_BASE_PER_DAY,
            "top": TOP,
        })
        rows = cur.fetchall()

    regions = {}
    for (region, rank, sid, name, community, recent, base, change,
         _recent_first, _base_first, _last) in rows:
        regions.setdefault(region, []).append({
            "rank": rank,
            "station_id": sid,
            "name": name,
            "community": community_label(community),
            "recent_per_day": round(recent, 2),
            "base_per_day": round(base, 2),
            "change": round(change, 4),
        })

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "trends.json"
    out.write_text(json.dumps({
        "last_day": last_day.isoformat(),
        "recent_first_day": (last_day - timedelta(days=RECENT_DAYS - 1)).isoformat(),
        "base_first_day": (last_day - timedelta(days=BASE_DAYS - 1)).isoformat(),
        "recent_days": RECENT_DAYS,
        "base_days": BASE_DAYS,
        "min_history_days": MIN_HISTORY_DAYS,
        "min_base_per_day": MIN_BASE_PER_DAY,
        "regions": regions,
    }, separators=(",", ":")), encoding="utf-8")

    print("\nHOMEPAGE JSON EXPORTED")
    print("=" * 55)
    print(f"Folder:       {OUT_DIR}")
    print(f"trends.json:  {last_day - timedelta(days=RECENT_DAYS - 1)} to "
          f"{last_day} vs. the last {BASE_DAYS} days "
          f"({out.stat().st_size / 1024:,.1f} kB)")
    for region, stations in sorted(regions.items()):
        n = len(stations)
        print(f"  {region:<12}{n} station{'' if n == 1 else 's'}")


if __name__ == "__main__":
    main()