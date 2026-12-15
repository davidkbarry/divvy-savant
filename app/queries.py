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
def region_trending(recent_days=30, base_days=365, min_history_days=60,
                    min_base_per_day=2.0, top=10):
    """
    Top "trending up" stations in each region: avg arrivals + departures
    per day over the last `recent_days` loaded days, compared with the avg
    per day over the last `base_days` (which include the recent days).
    Both windows end at the last day with trip starts in `trips_matched`.
    Not the last day in `station_daily_usage`: rides that start on the
    last loaded day and end after midnight count as arrivals on the next
    day, which would add a nearly empty day to both windows.

    Days are loaded days only. A station's averages start at its first
    trip in the `base_days` window, so stations that opened during it
    aren't diluted by days before they existed. Stations need at least
    `min_history_days` loaded days since then and a base avg of at least
    `min_base_per_day`, so tiny stations don't swamp the list.
    Stations outside every community area (e.g. Evanston) have no region.

    Columns: region, rank, station_id, name, community, recent_per_day,
    base_per_day, change (0.18 = +18%), recent_first_day, base_first_day,
    last_day.
    """
    return query("""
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
    """, {"recent": recent_days, "base": base_days,
          "min_history": min_history_days, "min_base": min_base_per_day,
          "top": top})


@st.cache_data(ttl="1h")
def station_percentiles(station_id):
    """
    Avg daily counts and %tile ranks, or None if the station has no trips.
    Ranks compare the station with the ranked stations in its Region
    (`region`; None for stations outside Chicago, which are ranked among
    each other). `region_ranked_stations` is how many stations that is.
    """
    df = query("""
        SELECT *
        FROM station_percentiles
        WHERE station_id = %s;
    """, (station_id,))
    return None if df.empty else df.iloc[0]