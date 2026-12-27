"""
Bike Status Collector (Neon): download the bike status feed and load
it into the Neon database. Run every 15 minutes by the GitHub
Actions workflow `.github/workflows/collect_bike_status.yml`.

Creating this script based on collect_station_status_neon.py.

Needs NEON_DATABASE_URL in the environment (a GitHub Actions secret).
"""

import json
import os
import sys
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from collections import Counter

import psycopg
from psycopg.types.json import Jsonb

STATUS_URL = "https://gbfs.lyft.com/gbfs/2.3/chi/en/free_bike_status.json"

required_bike_fields = ["bike_id", "vehicle_type_id", "lat", "lon"]

def download_feed():
    """Download and check the feed; returns (feed, download time UTC)."""
    request = Request(STATUS_URL, headers={"User-Agent": "DivvyWorkbench/1.0"})
    with urlopen(request, timeout=60) as response:
        raw_data = response.read()
    collected_at = datetime.now(timezone.utc)

    feed = json.loads(raw_data)
    bikes = feed["data"]["bikes"]

    if not isinstance(bikes, list) or not bikes:
        raise ValueError("Feed contains no bike records.")
    
    for bike in bikes:
          for field in required_bike_fields:
              if bike.get(field) is None:
                raise ValueError(f"Bike missing required field: {field}")

    bike_ids = [bike["bike_id"] for bike in bikes]
    if len(bike_ids) != len(set(bike_ids)):
        raise ValueError("Duplicate bike IDs found.")

    for bike in bikes:
        if not isinstance(bike.get("vehicle_type_id"), str):
            raise ValueError("Invalid vehicle_type_id field.")


    if "last_updated" not in feed or "version" not in feed:
        raise ValueError("Feed metadata is incomplete.")

    return feed, collected_at

def to_bool(value):
    return None if value is None else bool(value)

def load_feed(conn, feed, collected_at):
    bikes = feed["data"]["bikes"]

    feed_last_updated = datetime.fromtimestamp(
        feed["last_updated"], tz=timezone.utc
    )

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO bike_status_collections (
                collected_at, feed_last_updated,
                gbfs_version, bike_count
            )
            VALUES (%s, %s, %s, %s)
            RETURNING collection_id
            """,
            (collected_at, feed_last_updated,
             feed["version"], len(bikes)),
        )
        collection_id = cur.fetchone()[0]

        status_rows = []

        for bike in bikes:
            status_rows.append((
                collection_id,
                bike["bike_id"],
                bike.get("lat"),
                bike.get("lon"),
                to_bool(bike.get("is_reserved")),
                to_bool(bike.get("is_disabled")),

                bike.get("current_range_meters"),
                bike.get("vehicle_type_id"),
            ))

        cur.executemany(
            """
            INSERT INTO bike_status (
                collection_id,
                bike_id,
                lat, lon,
                is_reserved, is_disabled,
                current_range_meters,
                vehicle_type_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            status_rows,
        )

    return collection_id, len(status_rows)

def main():
    url = os.environ.get("NEON_DATABASE_URL")
    if not url:
        sys.exit("NEON_DATABASE_URL is not set.")

    feed, collected_at = download_feed()
    bikes = feed["data"]["bikes"]
    
    print(f"Downloaded: {len(feed['data']['bikes']):,} bikes "
          f"at {collected_at:%Y-%m-%d %H:%M:%S} UTC")

    with psycopg.connect(url) as conn:
        collection_id, n_status = load_feed(conn, feed, collected_at)

    print("BIKE STATUS INGESTION COMPLETE (Neon)")
    print(f"Collection ID: {collection_id}")
    print(f"Bikes inserted: {n_status:,}")

if __name__ == "__main__":
    main()