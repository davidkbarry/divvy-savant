import getpass
import json
from datetime import datetime, timezone
from pathlib import Path
import keyring

import psycopg
from psycopg.types.json import Jsonb


# Find the latest saved station information file.
files = sorted(
    Path("data/raw/gbfs/station_information").glob(
        "station_information_*.json"
    )
)

if not files:
    raise FileNotFoundError("No station information JSON file found.")

json_path = files[-1]

print(f"Loading source file: {json_path}")

# Read the GBFS feed.
with json_path.open("r", encoding="utf-8") as file:
    feed = json.load(file)

stations = feed["data"]["stations"]

version = feed["version"]

feed_last_updated = datetime.fromtimestamp(
    feed["last_updated"],
    timezone.utc
)

loaded_at = datetime.now(timezone.utc)


# Validate station identifiers.
station_ids = [s["station_id"] for s in stations]

if len(station_ids) != len(set(station_ids)):
    raise ValueError("Duplicate station IDs found in feed.")


# Prepare records for PostgreSQL.
records = []

for station in stations:

    charging = station.get("is_charging_station")

    if charging is None:
        charging = station.get("is_charging")

    records.append((
        station["station_id"],
        station["name"],
        station.get("short_name"),
        station["lat"],
        station["lon"],
        station.get("capacity"),
        charging,
        version,
        feed_last_updated,
        loaded_at,
        Jsonb(station)
    ))


password = keyring.get_password("DivvyWorkbench", "postgres")

if password is None:
    raise RuntimeError(
        "PostgreSQL credentials not found in Windows Credential Manager."
    )

insert_sql = """
    INSERT INTO stations (
        station_id,
        name,
        short_name,
        lat,
        lon,
        capacity,
        is_charging_station,
        gbfs_version,
        feed_last_updated,
        loaded_at,
        raw_data
    )
    VALUES (
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s
    )
    ON CONFLICT (station_id)
    DO UPDATE SET
        name = EXCLUDED.name,
        short_name = EXCLUDED.short_name,
        lat = EXCLUDED.lat,
        lon = EXCLUDED.lon,
        capacity = EXCLUDED.capacity,
        is_charging_station = EXCLUDED.is_charging_station,
        gbfs_version = EXCLUDED.gbfs_version,
        feed_last_updated = EXCLUDED.feed_last_updated,
        loaded_at = EXCLUDED.loaded_at,
        raw_data = EXCLUDED.raw_data;
"""


with psycopg.connect(
    dbname="divvy_workbench",
    user="postgres",
    password=password,
    host="localhost",
    port=5432,
) as conn:

    with conn.cursor() as cur:

        cur.executemany(insert_sql, records)

        cur.execute("SELECT COUNT(*) FROM stations")
        total = cur.fetchone()[0]

        cur.execute("""
            SELECT COUNT(*)
            FROM stations
            WHERE short_name IS NULL
        """)
        missing_short_names = cur.fetchone()[0]


print("\nSTATION INGESTION COMPLETE")
print("=" * 45)
print(f"Records processed: {len(records):,}")
print(f"Total stations in database: {total:,}")
print(f"Missing short names: {missing_short_names:,}")