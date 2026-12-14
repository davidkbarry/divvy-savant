"""
Cached queries for the Streamlit pages.

Cached for an hour; the data only changes at the monthly refresh.
Each trip counts once at its start station (departure, by `started_at`)
and once at its end station (arrival, by `ended_at`).
"""

import streamlit as st

from db import query


@st.cache_data(ttl="1h")
def station_list():
    """Every station, with its location (for the homepage map)."""
    return query("""
        SELECT station_id, name, is_retired, lat, lon
        FROM all_stations
        ORDER BY name, station_id;
    """)


@st.cache_data(ttl="1h")
def station_info(station_id):
    return query("""
        SELECT a.*,
               LEAST(
                   (SELECT MIN(started_at) FROM trips_matched
                    WHERE start_station_id = a.station_id),
                   (SELECT MIN(ended_at) FROM trips_matched
                    WHERE end_station_id = a.station_id)
               ) AS first_trip_at,
               (SELECT COUNT(DISTINCT usage_date) FROM station_daily_usage
                WHERE station_id = a.station_id) AS active_days
        FROM all_stations a
        WHERE a.station_id = %s;
    """, (station_id,)).iloc[0]


@st.cache_data(ttl="1h")
def data_window():
    """First/last loaded trip, and days loaded per month."""
    bounds = query("""
        SELECT MIN(started_at) AS data_start, MAX(started_at) AS data_end
        FROM trips_matched;
    """).iloc[0]
    days = query("""
        SELECT date_trunc('month', d)::date AS month,
               COUNT(*) AS days,
               COUNT(*) FILTER (WHERE EXTRACT(ISODOW FROM d) < 6)
                   AS weekday_days,
               COUNT(*) FILTER (WHERE EXTRACT(ISODOW FROM d) >= 6)
                   AS weekend_days
        FROM (SELECT DISTINCT usage_date AS d FROM station_daily_usage) dates
        GROUP BY 1;
    """)
    return bounds, days


@st.cache_data(ttl="1h")
def loaded_dates():
    """Every date with any loaded trips (to tell gaps from zero-use days)."""
    return query("""
        SELECT DISTINCT usage_date AS day
        FROM station_daily_usage
        ORDER BY 1;
    """)["day"]


@st.cache_data(ttl="1h")
def daily_counts(station_id, start_date):
    """Departures/arrivals per day from start_date on."""
    return query("""
        WITH endpoints AS (
            SELECT started_at::date AS day,
                   TRUE AS is_departure
            FROM trips_matched
            WHERE start_station_id = %(sid)s
              AND started_at >= %(start)s

            UNION ALL

            SELECT ended_at::date,
                   FALSE
            FROM trips_matched
            WHERE end_station_id = %(sid)s
              AND ended_at >= %(start)s
        )
        SELECT day,
               COUNT(*) FILTER (WHERE is_departure)     AS departures,
               COUNT(*) FILTER (WHERE NOT is_departure) AS arrivals
        FROM endpoints
        GROUP BY day
        ORDER BY day;
    """, {"sid": station_id, "start": start_date})


@st.cache_data(ttl="1h")
def yearly_stats(station_id):
    """
    Departures/arrivals per calendar year, and the share of them in
    weekday rush hour (Mon-Fri, 7:00-8:59 or 16:00-17:59). Departures use
    `started_at`, arrivals use `ended_at`.
    """
    return query("""
        WITH endpoints AS (
            SELECT EXTRACT(YEAR FROM started_at)::int AS year,
                   EXTRACT(HOUR FROM started_at)::int AS hour,
                   EXTRACT(ISODOW FROM started_at) < 6 AS is_weekday,
                   TRUE AS is_departure
            FROM trips_matched
            WHERE start_station_id = %(sid)s

            UNION ALL

            SELECT EXTRACT(YEAR FROM ended_at)::int,
                   EXTRACT(HOUR FROM ended_at)::int,
                   EXTRACT(ISODOW FROM ended_at) < 6,
                   FALSE
            FROM trips_matched
            WHERE end_station_id = %(sid)s
        )
        SELECT year,
               COUNT(*) FILTER (WHERE is_departure)          AS departures,
               COUNT(*) FILTER (WHERE NOT is_departure)      AS arrivals,
               AVG((is_weekday AND hour IN (7, 8, 16, 17))::int)::float8
                                                             AS rush_share
        FROM endpoints
        GROUP BY year
        ORDER BY year;
    """, {"sid": station_id})


# For recent_trips(): which side of the trip is this station, and which
# side is plotted.
#   "went":      trips that started here, plotted where they ended
#   "came_from": trips that ended here, plotted where they started
_RECENT_TRIP_SIDES = {
    "went": {"here": "start", "here_at": "started_at",
             "other": "end", "other_station": "end_station_id"},
    "came_from": {"here": "end", "here_at": "ended_at",
                  "other": "start", "other_station": "start_station_id"},
}


@st.cache_data(ttl="1h")
def recent_trips(station_id, direction, n=100):
    """
    The n most recent trips that started here (direction "went") or ended
    here ("came_from"), with the location of the trip's other end. A trip
    whose other end is a station uses that station's location (from
    `all_stations`); otherwise the trip's own coordinates from `trips`.
    Trips with no location for the other end are left out.
    Columns: ride_id, at (time at this station), other_station_name,
    lat, lng.
    """
    side = _RECENT_TRIP_SIDES[direction]
    other = side["other"]
    return query(f"""
        SELECT m.ride_id,
               m.{side["here_at"]}                       AS at,
               a.name                                    AS other_station_name,
               COALESCE(a.lat, t.{other}_lat::float8)    AS lat,
               COALESCE(a.lon, t.{other}_lng::float8)    AS lng
        FROM trips_matched m
        JOIN trips t USING (ride_id)
        LEFT JOIN all_stations a ON a.station_id = m.{side["other_station"]}
        WHERE m.{side["here"]}_station_id = %(sid)s
          AND COALESCE(a.lat, t.{other}_lat) IS NOT NULL
          AND COALESCE(a.lon, t.{other}_lng) IS NOT NULL
        ORDER BY m.{side["here_at"]} DESC
        LIMIT %(n)s;
    """, {"sid": station_id, "n": n})


@st.cache_data(ttl="1h")
def monthly_stats(station_id):
    return query("""
        WITH endpoints AS (
            SELECT date_trunc('month', started_at)::date AS month,
                   TRUE AS is_departure,
                   rideable_type, member_casual, duration_min
            FROM trips_matched
            WHERE start_station_id = %(sid)s

            UNION ALL

            SELECT date_trunc('month', ended_at)::date,
                   FALSE,
                   rideable_type, member_casual, duration_min
            FROM trips_matched
            WHERE end_station_id = %(sid)s
        )
        SELECT month,
               GROUPING(month) = 1                              AS is_total,
               COUNT(*) FILTER (WHERE is_departure)             AS departures,
               COUNT(*) FILTER (WHERE NOT is_departure)         AS arrivals,
               AVG((member_casual = 'member')::int)::float8     AS member_share,
               AVG((rideable_type = 'electric_bike')::int)::float8
                                                                AS ebike_share,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_min)
                   FILTER (WHERE is_departure)                  AS median_min
        FROM endpoints
        GROUP BY GROUPING SETS ((month), ())
        ORDER BY is_total, month;
    """, {"sid": station_id})


@st.cache_data(ttl="1h")
def hourly_counts(station_id):
    """Counts by hour and weekday/weekend (Sat-Sun)."""
    return query("""
        SELECT is_weekend,
               hour,
               COUNT(*) FILTER (WHERE is_departure)     AS departures,
               COUNT(*) FILTER (WHERE NOT is_departure) AS arrivals
        FROM (
            SELECT EXTRACT(ISODOW FROM started_at) >= 6 AS is_weekend,
                   EXTRACT(HOUR FROM started_at)::int   AS hour,
                   TRUE AS is_departure
            FROM trips_matched
            WHERE start_station_id = %(sid)s

            UNION ALL

            SELECT EXTRACT(ISODOW FROM ended_at) >= 6,
                   EXTRACT(HOUR FROM ended_at)::int,
                   FALSE
            FROM trips_matched
            WHERE end_station_id = %(sid)s
        ) endpoints
        GROUP BY is_weekend, hour
        ORDER BY is_weekend, hour;
    """, {"sid": station_id})


@st.cache_data(ttl="1h")
def region_leaders(days=30, top=10):
    """
    Top stations in each region by arrivals + departures over the last
    `days` days of loaded data (ending at the last day in
    `station_daily_usage`). Stations outside every community area (e.g.
    Evanston) have no region and aren't ranked.
    Columns: region, rank, station_id, name, community, total, first_day,
    last_day.
    """
    return query("""
        WITH window_days AS (
            SELECT MAX(usage_date) - (%(days)s - 1) AS first_day,
                   MAX(usage_date)                  AS last_day
            FROM station_daily_usage
        ),
        totals AS (
            SELECT u.station_id,
                   SUM(u.arrivals + u.departures) AS total
            FROM station_daily_usage u, window_days w
            WHERE u.usage_date BETWEEN w.first_day AND w.last_day
            GROUP BY u.station_id
        ),
        ranked AS (
            SELECT c.region, t.station_id, a.name, c.community, t.total,
                   ROW_NUMBER() OVER (
                       PARTITION BY c.region
                       ORDER BY t.total DESC, a.name
                   ) AS rank
            FROM totals t
            JOIN station_community_areas sca USING (station_id)
            JOIN community_areas c USING (area_number)
            JOIN all_stations a USING (station_id)
        )
        SELECT r.region, r.rank, r.station_id, r.name, r.community, r.total,
               w.first_day, w.last_day
        FROM ranked r, window_days w
        WHERE r.rank <= %(top)s
        ORDER BY r.region, r.rank;
    """, {"days": days, "top": top})


@st.cache_data(ttl="1h")
def station_percentiles(station_id):
    """Avg daily counts and %tile ranks, or None if the station has no trips."""
    df = query("""
        SELECT p.*,
               (SELECT COUNT(*) FROM station_percentiles WHERE is_ranked)
                   AS ranked_stations
        FROM station_percentiles p
        WHERE p.station_id = %s;
    """, (station_id,))
    return None if df.empty else df.iloc[0]