"""
Station Status Collector (Neon): download the station status feed and load
into the Neon database. Run every 15 minutes via the GitHub
Actions workflow `.github/workflows/collect_station_status.yml`.

Same logic as collect_station_status.py and load_station_status.py 
(which keep loading the local database from my laptop), except:
  - no JSON file is saved; `station_status.raw_data` keeps each station's
    record, as locally
  - `source_file` is a label, github_actions/station_status_<Chicago
    time>.json, so the one-load-per-snapshot check still works
  - `collected_at` is the download time (UTC)

Needs NEON_DATABASE_URL in the environment (a GitHub Actions secret).
"""

import json
import os
import sys
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb


STATUS_URL = "https://gbfs.lyft.com/gbfs/2.3/chi/fr/station_status.json"


def download_feed():
    """Download and check the feed; returns (feed, download time UTC)."""
    request = Request(STATUS_URL, headers={"User-Agent": "DivvyWorkbench/1.0"})
    with urlopen(request, timeout=60) as response:
        raw_data = response.read()
    collected_at = datetime.now(timezone.utc)

    feed = json.loads(raw_data)
    stations = feed["data"]["stations"]

    if not isinstance(stations, list) or not stations:
        raise ValueError("Feed contains no station records.")

    station_ids = [station["station_id"] for station in stations]
    if len(station_ids) != len(set(station_ids)):
        raise ValueError("Duplicate station IDs found.")

    for station in stations:
        if not isinstance(station.get("vehicle_types_available"), list):
            raise ValueError("Invalid vehicle_types_available field.")

    if "last_updated" not in feed or "version" not in feed:
        raise ValueError("Feed metadata is incomplete.")

    return feed, collected_at


def to_bool(value):
    return None if value is None else bool(value)


def load_feed(conn, feed, collected_at):
    """Insert one collection; returns (collection_id, stations, vehicles)."""
    stations = feed["data"]["stations"]
    chicago = collected_at.astimezone(ZoneInfo("America/Chicago"))
    source_file = (
        f"github_actions/station_status_{chicago:%Y%m%d_%H%M%S_%f}.json"
    )
    feed_last_updated = datetime.fromtimestamp(
        feed["last_updated"], tz=timezone.utc
    )

    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM station_status_collections WHERE source_file = %s",
            (source_file,),
        )
        if cur.fetchone():
            raise ValueError(f"This snapshot has already been loaded: {source_file}")

        cur.execute(
            """
            INSERT INTO station_status_collections (
                collected_at, feed_last_updated, feed_ttl,
                gbfs_version, source_file, station_count
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING collection_id
            """,
            (collected_at, feed_last_updated, feed.get("ttl"),
             feed["version"], source_file, len(stations)),
        )
        collection_id = cur.fetchone()[0]

        status_rows = []
        for station in stations:
            last_reported = (
                datetime.fromtimestamp(station["last_reported"], tz=timezone.utc)
                if station.get("last_reported") is not None
                else None
            )
            status_rows.append((
                collection_id,
                station["station_id"],
                station.get("num_bikes_available"),
                station.get("num_bikes_disabled"),
                station.get("num_docks_available"),
                station.get("num_docks_disabled"),
                to_bool(station.get("is_installed")),
                to_bool(station.get("is_renting")),
                to_bool(station.get("is_returning")),
                last_reported,
                station.get("num_ebikes_available"),
                station.get("num_scooters_available"),
                station.get("num_scooters_unavailable"),
                Jsonb(station),
            ))

        cur.executemany(
            """
            INSERT INTO station_status (
                collection_id, station_id,
                num_bikes_available, num_bikes_disabled,
                num_docks_available, num_docks_disabled,
                is_installed, is_renting, is_returning,
                last_reported,
                num_ebikes_available, num_scooters_available,
                num_scooters_unavailable,
                raw_data
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            status_rows,
        )

        vehicle_rows = [
            (collection_id, station["station_id"],
             vehicle["vehicle_type_id"], vehicle["count"])
            for station in stations
            for vehicle in station["vehicle_types_available"]
        ]
        cur.executemany(
            """
            INSERT INTO station_vehicle_status (
                collection_id, station_id, vehicle_type_id, vehicle_count
            )
            VALUES (%s, %s, %s, %s)
            """,
            vehicle_rows,
        )

    return collection_id, len(status_rows), len(vehicle_rows)


def main():
    url = os.environ.get("NEON_DATABASE_URL")
    if not url:
        sys.exit("NEON_DATABASE_URL is not set.")

    feed, collected_at = download_feed()
    print(f"Downloaded: {len(feed['data']['stations']):,} stations "
          f"at {collected_at:%Y-%m-%d %H:%M:%S} UTC")

    # One transaction: if any insert fails, nothing from this snapshot stays.
    with psycopg.connect(url) as conn:
        collection_id, n_status, n_vehicle = load_feed(conn, feed, collected_at)

    print("STATION STATUS INGESTION COMPLETE (Neon)")
    print(f"Collection ID: {collection_id}")
    print(f"Stations inserted: {n_status:,}")
    print(f"Vehicle records inserted: {n_vehicle:,}")


if __name__ == "__main__":
    main()