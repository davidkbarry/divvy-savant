"""
Build the tables the Streamlit app reads from.

  trips_matched        One row per trip, with station matching applied
                       (start/end IDs are `stations.station_id`).
                       Indexed by station + time so station pages can
                       filter and group any way, at any granularity.

  station_daily_usage  Departures/arrivals per station, date, rideable
                       type and rider type. Used for system-wide views
                       (Station Map, %tile ranks, service calendar).

  station_percentiles  One row per station: avg daily arrivals/departures
                       (all days, weekdays, weekends), weekday share,
                       rush hour share,
                       and each one's percentile rank among ranked
                       stations in the same Region (`region`, from
                       `community_areas`). Stations outside Chicago have
                       no Region and are ranked among each other.
                       Uses only PERCENTILE_START to PERCENTILE_END.

Run after build_station_matches.py and load_community_areas.py, after
each monthly trip load (monthly_refresh.py runs them in that order).
All tables are rebuilt from scratch in one transaction.
"""

import keyring
import psycopg


# Stations with fewer loaded days in service than this get averages but no
# percentile ranks (too few days for a stable average).
MIN_RANKED_DAYS = 30

# Percentiles use only days in this range (end is exclusive), so stations
# are ranked on current use rather than every loaded year. Stations with no
# trips in the range get no row in `station_percentiles`.
# Keep in step with PERCENTILE_PERIOD in station_savant.py.
PERCENTILE_START = "2026-01-01"
PERCENTILE_END = "2027-01-01"

# Rush hour: weekdays (Mon-Fri), hours starting 7, 8, 16 and 17
# (7:00-8:59am and 4:00-5:59pm). Keep in step with q.yearly_stats() and
# RUSH_HOUR_LABEL in station_savant.py.
RUSH_HOURS = (7, 8, 16, 17)


BUILD_TRIPS_MATCHED = """
    DROP TABLE IF EXISTS trips_matched;

    CREATE TABLE trips_matched AS
    SELECT
        t.ride_id,
        t.rideable_type,
        t.member_casual,
        t.started_at,
        t.ended_at,
        ROUND(EXTRACT(EPOCH FROM (t.ended_at - t.started_at)) / 60.0, 1)
            AS duration_min,
        s.station_id AS start_station_id,
        e.station_id AS end_station_id
    FROM trips t
    LEFT JOIN station_matches s
           ON s.trip_station_id   = t.start_station_id
          AND s.trip_station_name = COALESCE(t.start_station_name, '')
    LEFT JOIN station_matches e
           ON e.trip_station_id   = t.end_station_id
          AND e.trip_station_name = COALESCE(t.end_station_name, '');

    ALTER TABLE trips_matched ADD PRIMARY KEY (ride_id);
    CREATE INDEX ON trips_matched (start_station_id, started_at);
    CREATE INDEX ON trips_matched (end_station_id, ended_at);
    CREATE INDEX ON trips_matched (started_at);
"""

BUILD_DAILY_USAGE = """
    DROP TABLE IF EXISTS station_daily_usage;

    CREATE TABLE station_daily_usage AS
    WITH endpoints AS (
        SELECT start_station_id AS station_id,
               started_at::date AS usage_date,
               rideable_type, member_casual,
               1 AS dep, 0 AS arr
        FROM trips_matched
        WHERE start_station_id IS NOT NULL

        UNION ALL

        SELECT end_station_id,
               ended_at::date,
               rideable_type, member_casual,
               0, 1
        FROM trips_matched
        WHERE end_station_id IS NOT NULL
    )
    SELECT station_id, usage_date, rideable_type, member_casual,
           SUM(dep)::int AS departures,
           SUM(arr)::int AS arrivals
    FROM endpoints
    GROUP BY 1, 2, 3, 4;

    CREATE INDEX ON station_daily_usage (station_id, usage_date);
    CREATE INDEX ON station_daily_usage (usage_date);
"""

# Avg per day = trips / loaded days in the station's service window, so
# zero-trip days count and a station that opened mid-year isn't diluted by
# days before it existed. Only days from PERCENTILE_START to PERCENTILE_END
# count. Service window: first trip day to last trip day (retired) or to
# the last loaded day (active), within that range. Weekends are Sat-Sun;
# holidays count as weekdays (same as the station pages).
# Weekday share = weekday (Mon-Fri) arrivals + departures, divided by all
# arrivals + departures, in the same date range.
# Rush hour share = arrivals + departures in weekday rush hour, divided by
# all arrivals + departures (departures by `started_at`, arrivals by
# `ended_at`), in the same date range.
# Percentile ranks compare each ranked station with the other ranked
# stations in its Region (`community_areas.region`, through
# `station_community_areas`). Stations outside Chicago have a NULL
# `region`; PARTITION BY puts all of them in one group, so they're ranked
# among each other. `region_ranked_stations` is the size of that group.
BUILD_PERCENTILES = f"""
    DROP TABLE IF EXISTS station_percentiles;

    CREATE TABLE station_percentiles AS
    WITH usage AS (
        SELECT *
        FROM station_daily_usage
        WHERE usage_date >= DATE '{PERCENTILE_START}'
          AND usage_date <  DATE '{PERCENTILE_END}'
    ),
    loaded AS (
        SELECT DISTINCT usage_date AS d,
               EXTRACT(ISODOW FROM usage_date) >= 6 AS is_weekend
        FROM usage
    ),
    windows AS (
        SELECT u.station_id,
               MIN(u.usage_date) AS first_day,
               CASE WHEN COALESCE(a.is_retired, FALSE)
                    THEN MAX(u.usage_date)
                    ELSE (SELECT MAX(d) FROM loaded)
               END AS last_day
        FROM usage u
        LEFT JOIN all_stations a USING (station_id)
        GROUP BY u.station_id, a.is_retired
    ),
    service_days AS (
        SELECT w.station_id,
               COUNT(*)                                  AS days,
               COUNT(*) FILTER (WHERE NOT l.is_weekend)  AS weekday_days,
               COUNT(*) FILTER (WHERE l.is_weekend)      AS weekend_days
        FROM windows w
        JOIN loaded l ON l.d BETWEEN w.first_day AND w.last_day
        GROUP BY w.station_id
    ),
    counts AS (
        SELECT station_id,
               SUM(arrivals)   AS arr,
               SUM(departures) AS dep,
               COALESCE(SUM(arrivals)   FILTER (WHERE EXTRACT(ISODOW FROM usage_date) < 6), 0)  AS wkd_arr,
               COALESCE(SUM(departures) FILTER (WHERE EXTRACT(ISODOW FROM usage_date) < 6), 0)  AS wkd_dep,
               COALESCE(SUM(arrivals)   FILTER (WHERE EXTRACT(ISODOW FROM usage_date) >= 6), 0) AS wke_arr,
               COALESCE(SUM(departures) FILTER (WHERE EXTRACT(ISODOW FROM usage_date) >= 6), 0) AS wke_dep
        FROM usage
        GROUP BY station_id
    ),
    rush AS (
        SELECT station_id,
               AVG(is_rush::int)::float8 AS rush_share
        FROM (
            SELECT start_station_id AS station_id,
                   EXTRACT(ISODOW FROM started_at) < 6
                   AND EXTRACT(HOUR FROM started_at) IN {RUSH_HOURS} AS is_rush
            FROM trips_matched
            WHERE start_station_id IS NOT NULL
              AND started_at >= DATE '{PERCENTILE_START}'
              AND started_at <  DATE '{PERCENTILE_END}'

            UNION ALL

            SELECT end_station_id,
                   EXTRACT(ISODOW FROM ended_at) < 6
                   AND EXTRACT(HOUR FROM ended_at) IN {RUSH_HOURS}
            FROM trips_matched
            WHERE end_station_id IS NOT NULL
              AND ended_at >= DATE '{PERCENTILE_START}'
              AND ended_at <  DATE '{PERCENTILE_END}'
        ) endpoints
        GROUP BY station_id
    ),
    avgs AS (
        SELECT c.station_id,
               ca.region,
               s.days, s.weekday_days, s.weekend_days,
               s.days >= {MIN_RANKED_DAYS} AS is_ranked,
               (c.arr + c.dep)::float8 / s.days                  AS avg_total_activity,
               c.arr::float8 / s.days                            AS avg_arrivals,
               c.dep::float8 / s.days                            AS avg_departures,
               c.wkd_arr::float8 / NULLIF(s.weekday_days, 0)     AS avg_weekday_arrivals,
               c.wkd_dep::float8 / NULLIF(s.weekday_days, 0)     AS avg_weekday_departures,
               c.wke_arr::float8 / NULLIF(s.weekend_days, 0)     AS avg_weekend_arrivals,
               c.wke_dep::float8 / NULLIF(s.weekend_days, 0)     AS avg_weekend_departures,
               (c.wkd_arr + c.wkd_dep)::float8
                   / NULLIF(c.arr + c.dep, 0)                    AS weekday_share,
               r.rush_share
        FROM counts c
        JOIN service_days s ON s.station_id = c.station_id
        LEFT JOIN rush r ON r.station_id = c.station_id
        LEFT JOIN station_community_areas sca ON sca.station_id = c.station_id
        LEFT JOIN community_areas ca ON ca.area_number = sca.area_number
    )
    -- Percentile rank 0-100 among ranked stations in the same Region.
    SELECT *,
           CASE WHEN is_ranked THEN COUNT(*) OVER (
               PARTITION BY is_ranked, region)::int
           END AS region_ranked_stations,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY avg_total_activity))::int
           END AS pct_total_activity,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY avg_arrivals))::int
           END AS pct_arrivals,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY avg_departures))::int
           END AS pct_departures,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY avg_weekday_arrivals))::int
           END AS pct_weekday_arrivals,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY avg_weekday_departures))::int
           END AS pct_weekday_departures,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY avg_weekend_arrivals))::int
           END AS pct_weekend_arrivals,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY avg_weekend_departures))::int
           END AS pct_weekend_departures,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY weekday_share))::int
           END AS pct_weekday_share,
           CASE WHEN is_ranked THEN ROUND(100 * PERCENT_RANK() OVER (
               PARTITION BY is_ranked, region ORDER BY rush_share))::int
           END AS pct_rush_share
    FROM avgs;

    ALTER TABLE station_percentiles ADD PRIMARY KEY (station_id);
"""


password = keyring.get_password("DivvyWorkbench", "postgres")

if password is None:
    raise RuntimeError(
        "PostgreSQL credentials not found in Windows Credential Manager."
    )

with psycopg.connect(
    dbname="divvy_workbench",
    user="postgres",
    password=password,
    host="localhost",
    port=5432,
) as conn:

    with conn.cursor() as cur:

        # Divvy timestamps are Chicago local time; keep dates in Chicago time.
        cur.execute("SET TIME ZONE 'America/Chicago';")

        print("Building trips_matched...")
        cur.execute(BUILD_TRIPS_MATCHED)

        print("Building station_daily_usage...")
        cur.execute(BUILD_DAILY_USAGE)

        print("Building station_percentiles...")
        cur.execute(BUILD_PERCENTILES)

        cur.execute("ANALYZE trips_matched;")
        cur.execute("ANALYZE station_daily_usage;")
        cur.execute("ANALYZE station_percentiles;")

        cur.execute("""
            SELECT
                COUNT(*),
                COUNT(start_station_id),
                COUNT(end_station_id),
                MIN(started_at),
                MAX(started_at)
            FROM trips_matched;
        """)
        trips, with_start, with_end, first_trip, last_trip = cur.fetchone()

        cur.execute("""
            SELECT COUNT(*), COUNT(DISTINCT station_id)
            FROM station_daily_usage;
        """)
        daily_rows, stations_used = cur.fetchone()

        cur.execute("""
            SELECT COUNT(*) FILTER (WHERE is_ranked),
                   COUNT(*) FILTER (WHERE NOT is_ranked)
            FROM station_percentiles;
        """)
        ranked, unranked = cur.fetchone()

        cur.execute("""
            SELECT COALESCE(region, '(outside Chicago)'), COUNT(*)
            FROM station_percentiles
            WHERE is_ranked
            GROUP BY 1
            ORDER BY 2 DESC;
        """)
        ranked_by_region = cur.fetchall()

        cur.execute("""
            SELECT
                pg_size_pretty(pg_total_relation_size('trips_matched')),
                pg_size_pretty(pg_total_relation_size('station_daily_usage'));
        """)
        trips_size, daily_size = cur.fetchone()


print("\nAPP TABLES BUILT")
print("=" * 55)
print(f"trips_matched:        {trips:,} trips ({trips_size})")
print(f"  with start station: {with_start:,} ({with_start / trips:.1%})")
print(f"  with end station:   {with_end:,} ({with_end / trips:.1%})")
print(f"  date range:         {first_trip} to {last_trip}")
print(f"station_daily_usage:  {daily_rows:,} rows ({daily_size})")
print(f"  stations with use:  {stations_used:,}")
print(f"station_percentiles:  {ranked:,} ranked, {unranked:,} unranked "
      f"(< {MIN_RANKED_DAYS} days in service)")
print(f"  days used:          {PERCENTILE_START} to before {PERCENTILE_END}")
print("  ranked by Region (each Region is ranked separately):")
for region, n in ranked_by_region:
    print(f"    {region:<20}{n:,}")