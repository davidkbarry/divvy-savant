"""
Monthly refresh: run once a new month of Divvy trip data is out.

Usage (from the project folder):
    .\\.venv\\Scripts\\python.exe scripts\\monthly_refresh.py 2026-11

Expects the unzipped CSV at:
    data\\raw\\trips\\2026-11\\202611-divvy-tripdata.csv

Steps (stops at the first failure):
    1. Load the month's CSV into `trips`
       (stops without loading if >1% of trips start outside the month)
    2. build_station_matches.py  -> rebuilds `station_matches`
    3. load_community_areas.py   -> rebuilds `community_areas`,
                                    `station_community_areas`
    4. build_app_tables.py       -> rebuilds `trips_matched`, `station_daily_usage`
    5. export_station_map_json.py -> rebuilds web\\station_map\\json\\
                                    (JavaScript `Station Map` page; the
                                    homepage reads its stations.json too)
    6. export_homepage_json.py   -> rebuilds web\\json\\trends.json
                                    (JavaScript homepage)
    7. export_station_pages_json.py -> rebuilds web\\station\\json\\
                                    (JavaScript `Station Savant` pages)
    8. export_trip_explorer_json.py -> rebuilds web\\trip_explorer\\json\\
                                    (JavaScript `Trip Explorer` page)
    9. export_station_availability_json.py
                                 -> rebuilds web\\station\\json\\availability\\
                                    (Bike & Dock Dashboard card on the
                                    `Station Savant` pages; reads
                                    `station_status` on Neon)

Steps 5 to 9 only write files. To update the live pages on GitHub Pages,
commit `web/station_map/json`, `web/json`, `web/station/json` and
`web/trip_explorer/json` and push afterwards (printed at the end as a
reminder).
"""

import re
import subprocess
import sys
import time
from pathlib import Path

import keyring
import psycopg


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"

COLUMNS = """
    ride_id,
    rideable_type,
    started_at,
    ended_at,
    start_station_name,
    start_station_id,
    end_station_name,
    end_station_id,
    start_lat,
    start_lng,
    end_lat,
    end_lng,
    member_casual
"""

# Steps 2 onward: (step number, script in scripts\).
SCRIPT_STEPS = [
    (2, "build_station_matches.py"),
    (3, "load_community_areas.py"),
    (4, "build_app_tables.py"),
    (5, "export_station_map_json.py"),
    (6, "export_homepage_json.py"),
    (7, "export_station_pages_json.py"),
    (8, "export_trip_explorer_json.py"),
    (9, "export_station_availability_json.py"),
]
TOTAL_STEPS = 1 + len(SCRIPT_STEPS)


# --------------------------------------------------
# 0. Check the month argument and find the CSV
# --------------------------------------------------

if len(sys.argv) != 2 or not re.fullmatch(r"\d{4}-\d{2}", sys.argv[1]):
    sys.exit("Usage: monthly_refresh.py YYYY-MM   (e.g. 2026-11)")

month = sys.argv[1]
yyyymm = month.replace("-", "")

csv_path = (
    PROJECT_ROOT / "data" / "raw" / "trips" / month
    / f"{yyyymm}-divvy-tripdata.csv"
)

if not csv_path.is_file():
    sys.exit(
        f"CSV not found: {csv_path}\n"
        "Download and unzip the month's file there, then rerun."
    )

password = keyring.get_password("DivvyWorkbench", "postgres")

if password is None:
    sys.exit("PostgreSQL credentials not found in Windows Credential Manager.")

print(f"MONTHLY REFRESH: {month}")
print("=" * 55)


# --------------------------------------------------
# 1. Load the CSV into `trips`
# --------------------------------------------------

print(f"\n[1/{TOTAL_STEPS}] Loading {csv_path.name} into trips...")
step_start = time.time()

with psycopg.connect(
    dbname="divvy_workbench",
    user="postgres",
    password=password,
    host="localhost",
    port=5432,
) as conn:

    with conn.cursor() as cur:

        cur.execute("""
            CREATE TEMP TABLE trips_staging
            (LIKE trips)
            ON COMMIT DROP;
        """)

        copy_sql = f"""
            COPY trips_staging ({COLUMNS})
            FROM STDIN
            WITH (FORMAT CSV, HEADER TRUE, NULL '');
        """

        with csv_path.open("r", encoding="utf-8-sig", newline="") as file:
            with cur.copy(copy_sql) as copy:
                while chunk := file.read(1024 * 1024):
                    copy.write(chunk)

        cur.execute("SELECT COUNT(*) FROM trips_staging")
        staged = cur.fetchone()[0]

        # Sanity check: trips that don't start in the expected month.
        cur.execute(
            """
            SELECT COUNT(*)
            FROM trips_staging
            WHERE to_char(started_at, 'YYYY-MM') <> %s
            """,
            (month,),
        )
        outside_month = cur.fetchone()[0]

        # Stop before inserting if more than 1% of trips are from
        # another month (e.g. the wrong year's file inside the zip).
        if staged == 0 or outside_month > staged * 0.01:
            cur.execute("""
                SELECT to_char(started_at, 'YYYY-MM'), COUNT(*)
                FROM trips_staging
                GROUP BY 1
                ORDER BY 2 DESC
                LIMIT 5
            """)
            found = ", ".join(f"{m}: {n:,}" for m, n in cur.fetchall())
            conn.rollback()
            sys.exit(
                f"\nREFRESH STOPPED: {outside_month:,} of {staged:,} trips "
                f"don't start in {month}.\n"
                f"Months found in file: {found or 'none'}\n"
                "Nothing was loaded. Check the CSV is the right file."
            )

        cur.execute(f"""
            INSERT INTO trips ({COLUMNS})
            SELECT {COLUMNS}
            FROM trips_staging
            ON CONFLICT (ride_id) DO NOTHING;
        """)
        inserted = cur.rowcount

print(f"Records staged:            {staged:,}")
print(f"Records inserted:          {inserted:,}")
print(f"Duplicates skipped:        {staged - inserted:,}")
print(f"Starting outside {month}: {outside_month:,}")

if inserted == 0:
    print("Note: nothing new was inserted (month already loaded?). "
          "Continuing with the rebuilds anyway.")

print(f"Step time: {time.time() - step_start:.0f}s")


# --------------------------------------------------
# 2-9. Rebuild matching, community areas and app tables, then export the
#      data for the JavaScript pages
# --------------------------------------------------

for step, script in SCRIPT_STEPS:
    print(f"\n[{step}/{TOTAL_STEPS}] Running {script}...")
    step_start = time.time()

    result = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script)],
        cwd=PROJECT_ROOT,
    )

    if result.returncode != 0:
        sys.exit(f"\nREFRESH STOPPED: {script} failed "
                 f"(exit code {result.returncode}).")

    print(f"Step time: {time.time() - step_start:.0f}s")


print(f"\nMONTHLY REFRESH COMPLETE: {month}")
print("\nTo update the live JavaScript pages, commit the new JSON and push:")
print("    git status --short")
print("    git add web/station_map/json web/json web/station/json web/trip_explorer/json")
print(f'    git commit -m "Web data through {month}"')
print("    git push")