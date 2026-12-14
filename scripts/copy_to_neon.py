"""
Copy data from the local `divvy_workbench` database to Neon (hosted), for
the app on Streamlit Community Cloud.

Usage (from the project folder):
    .\\.venv\\Scripts\\python.exe scripts\\copy_to_neon.py
    .\\.venv\\Scripts\\python.exe scripts\\copy_to_neon.py --status-history

With no option: copies the app tables (run by monthly_refresh.py as its
last step, after build_app_tables.py). Only trips from NEON_START on:
    all_stations             copied as a table (a view locally)
    trips_matched            trips with `started_at` on/after NEON_START
    trips                    only `ride_id`, `start_lat`, `start_lng`,
                             `end_lat`, `end_lng` (q.recent_trips() joins
                             `trips` for trip coordinates), same trips
    station_daily_usage      `usage_date` on/after NEON_START
    station_percentiles      all rows
    community_areas          all rows (from load_community_areas.py)
    station_community_areas  all rows (from load_community_areas.py)
Each table is copied into `<table>__new` and indexed; then all of them
replace the old tables in one transaction, so the app keeps working
during the copy and never sees a mix of old and new tables.

--status-history: ONE TIME, before the GitHub Actions
`Station Status Collector (Neon)` workflow is turned on. Copies
`station_status_collections`, `station_status` and
`station_vehicle_status` (structure, rows and ID sequences) with pg_dump
and psql from your PostgreSQL install. Stops if they already exist on Neon.

Neon connection string, stored once in Windows Credential Manager:
    .\\.venv\\Scripts\\python.exe -c "import keyring; keyring.set_password('DivvyWorkbench', 'neon_url', input('Neon URL: '))"
"""

import glob
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import keyring
import psycopg


PROJECT_ROOT = Path(__file__).resolve().parent.parent

# First day of trips copied to Neon.
NEON_START = "2025-01-01"

# Copy order. "columns": None copies every column of "source" (a local
# table or view). "indexes" run on the new table; {t} is its name.
APP_TABLES = [
    {
        "name": "all_stations",
        "source": "all_stations",
        "columns": None,
        "where": "",
        "indexes": ["CREATE INDEX ON {t} (station_id)"],
    },
    {
        "name": "trips_matched",
        "source": "trips_matched",
        "columns": None,
        "where": f"WHERE started_at >= DATE '{NEON_START}'",
        "indexes": [
            "ALTER TABLE {t} ADD PRIMARY KEY (ride_id)",
            "CREATE INDEX ON {t} (start_station_id, started_at)",
            "CREATE INDEX ON {t} (end_station_id, ended_at)",
            "CREATE INDEX ON {t} (started_at)",
        ],
    },
    {
        "name": "trips",
        "source": "trips",
        "columns": ["ride_id", "start_lat", "start_lng", "end_lat", "end_lng"],
        "where": f"WHERE started_at >= DATE '{NEON_START}'",
        "indexes": ["ALTER TABLE {t} ADD PRIMARY KEY (ride_id)"],
    },
    {
        "name": "station_daily_usage",
        "source": "station_daily_usage",
        "columns": None,
        "where": f"WHERE usage_date >= DATE '{NEON_START}'",
        "indexes": [
            "CREATE INDEX ON {t} (station_id, usage_date)",
            "CREATE INDEX ON {t} (usage_date)",
        ],
    },
    {
        "name": "station_percentiles",
        "source": "station_percentiles",
        "columns": None,
        "where": "",
        "indexes": ["ALTER TABLE {t} ADD PRIMARY KEY (station_id)"],
    },
    {
        "name": "community_areas",
        "source": "community_areas",
        "columns": None,
        "where": "",
        "indexes": ["ALTER TABLE {t} ADD PRIMARY KEY (area_number)"],
    },
    {
        "name": "station_community_areas",
        "source": "station_community_areas",
        "columns": None,
        "where": "",
        "indexes": [
            "ALTER TABLE {t} ADD PRIMARY KEY (station_id)",
            "CREATE INDEX ON {t} (area_number)",
        ],
    },
]

STATUS_TABLES = [
    "station_status_collections",
    "station_status",
    "station_vehicle_status",
]


# --------------------------------------------------
# Connections
# --------------------------------------------------

def local_password():
    password = keyring.get_password("DivvyWorkbench", "postgres")
    if password is None:
        sys.exit("PostgreSQL credentials not found in Windows Credential Manager.")
    return password


def neon_url():
    url = keyring.get_password("DivvyWorkbench", "neon_url")
    if url is None:
        sys.exit(
            "Neon connection string not found in Windows Credential Manager.\n"
            "Store it with (from the project folder):\n"
            "  .\\.venv\\Scripts\\python.exe -c \"import keyring; "
            "keyring.set_password('DivvyWorkbench', 'neon_url', "
            "input('Neon URL: '))\""
        )
    return url


def connect_local():
    conn = psycopg.connect(
        dbname="divvy_workbench",
        user="postgres",
        password=local_password(),
        host="localhost",
        port=5432,
    )
    conn.execute("SET TIME ZONE 'America/Chicago';")
    return conn


def connect_neon():
    # Autocommit from the start: copy_table() and swap_in() open their own
    # transactions, and autocommit can't be switched on once a statement
    # (like the SET below) has started one.
    conn = psycopg.connect(neon_url(), autocommit=True)
    conn.execute("SET TIME ZONE 'America/Chicago';")
    return conn


# --------------------------------------------------
# App tables
# --------------------------------------------------

def column_defs(local, source, columns):
    """[(column, type)] for `source` in the local database, in order."""
    rows = local.execute(
        """
        SELECT a.attname, format_type(a.atttypid, a.atttypmod)
        FROM pg_attribute a
        WHERE a.attrelid = %s::regclass
          AND a.attnum > 0
          AND NOT a.attisdropped
        ORDER BY a.attnum
        """,
        (source,),
    ).fetchall()
    if columns is None:
        return rows
    types = dict(rows)
    missing = [c for c in columns if c not in types]
    if missing:
        sys.exit(f"{source} has no column(s): {', '.join(missing)}")
    return [(c, types[c]) for c in columns]


def copy_table(local, neon, spec):
    """Copy one table into `<name>__new` on Neon and index it."""
    name = spec["name"]
    new = f"{name}__new"
    start = time.time()
    print(f"\n{name}: copying...")

    defs = column_defs(local, spec["source"], spec["columns"])
    col_list = ", ".join(f'"{c}"' for c, _ in defs)
    col_ddl = ",\n    ".join(f'"{c}" {t}' for c, t in defs)

    with neon.transaction():
        neon.execute(f"DROP TABLE IF EXISTS {new};")
        neon.execute(f"CREATE TABLE {new} (\n    {col_ddl}\n);")

        select_sql = f"SELECT {col_list} FROM {spec['source']} {spec['where']}"
        with local.cursor().copy(f"COPY ({select_sql}) TO STDOUT") as src, \
             neon.cursor().copy(f"COPY {new} ({col_list}) FROM STDIN") as dst:
            for chunk in src:
                dst.write(chunk)

        rows = neon.execute(f"SELECT COUNT(*) FROM {new};").fetchone()[0]
        print(f"{name}: {rows:,} rows copied; indexing...")

        for sql in spec["indexes"]:
            neon.execute(sql.format(t=new))

    print(f"{name}: done ({time.time() - start:.0f}s)")


def swap_in(neon):
    """Replace every app table with its `__new` copy, in one transaction."""
    with neon.transaction():
        for spec in APP_TABLES:
            name = spec["name"]
            neon.execute(f"DROP TABLE IF EXISTS {name};")
            neon.execute(f"ALTER TABLE {name}__new RENAME TO {name};")
    for spec in APP_TABLES:
        neon.execute(f"ANALYZE {spec['name']};")


def copy_app_tables():
    print(f"COPY APP TABLES TO NEON (trips from {NEON_START} on)")
    print("=" * 55)
    with connect_local() as local, connect_neon() as neon:
        for spec in APP_TABLES:
            copy_table(local, neon, spec)

        print("\nSwapping in the new tables...")
        swap_in(neon)

        print("\nNEON APP TABLES")
        print("=" * 55)
        for spec in APP_TABLES:
            size = neon.execute(
                "SELECT pg_size_pretty(pg_total_relation_size(%s::regclass));",
                (spec["name"],),
            ).fetchone()[0]
            print(f"{spec['name']:<26}{size}")
        db_size = neon.execute(
            "SELECT pg_size_pretty(pg_database_size(current_database()));"
        ).fetchone()[0]
        print(f"{'whole database':<26}{db_size}")


# --------------------------------------------------
# Station status history (one time)
# --------------------------------------------------

def find_pg_tool(name):
    """Path to pg_dump / psql: on PATH, else the newest PostgreSQL install."""
    found = shutil.which(name)
    if found:
        return found
    candidates = glob.glob(rf"C:\Program Files\PostgreSQL\*\bin\{name}.exe")
    if not candidates:
        sys.exit(f"{name} not found on PATH or in C:\\Program Files\\PostgreSQL.")

    def version(path):
        match = re.search(r"PostgreSQL\\(\d+)", path)
        return int(match.group(1)) if match else 0

    return max(candidates, key=version)


def collection_count(conn):
    return conn.execute(
        "SELECT COUNT(*), MAX(collected_at) FROM station_status_collections;"
    ).fetchone()


def copy_status_history():
    print("COPY STATION STATUS HISTORY TO NEON (one time)")
    print("=" * 55)

    url = neon_url()
    with psycopg.connect(url) as neon:
        existing = [
            t for t in STATUS_TABLES
            if neon.execute("SELECT to_regclass(%s);", (t,)).fetchone()[0]
        ]
    if existing:
        sys.exit(
            f"Already on Neon: {', '.join(existing)}. Nothing copied.\n"
            "The history copy is one time only; the GitHub Actions workflow "
            "keeps these tables up to date."
        )

    pg_dump = find_pg_tool("pg_dump")
    psql = find_pg_tool("psql")
    dump_file = PROJECT_ROOT / "data" / "neon_status_history.sql"
    print(f"pg_dump: {pg_dump}")
    print(f"psql:    {psql}")

    print("\nDumping local tables...")
    start = time.time()
    table_args = [arg for t in STATUS_TABLES for arg in ("-t", t)]
    subprocess.run(
        [pg_dump, "-h", "localhost", "-p", "5432", "-U", "postgres",
         "-d", "divvy_workbench", "--no-owner", "--no-privileges",
         *table_args, "-f", str(dump_file)],
        env={**os.environ, "PGPASSWORD": local_password()},
        check=True,
    )
    print(f"Dump: {dump_file.stat().st_size / 1e6:,.0f} MB "
          f"({time.time() - start:.0f}s)")

    print("\nLoading into Neon...")
    start = time.time()
    env = {k: v for k, v in os.environ.items() if k != "PGPASSWORD"}
    result = subprocess.run(
        [psql, url, "-q", "-v", "ON_ERROR_STOP=0", "-f", str(dump_file)],
        env=env, capture_output=True, text=True,
    )
    errors = [line for line in result.stderr.splitlines() if "ERROR" in line]
    print(f"Load time: {time.time() - start:.0f}s")
    if errors:
        print("\npsql reported errors (a foreign key to `stations` failing is "
              "expected, since Neon has no `stations` table):")
        for line in errors:
            print(f"  {line}")

    with connect_local() as local, psycopg.connect(url) as neon:
        local_n, local_last = collection_count(local)
        neon_n, neon_last = collection_count(neon)
    print("\nstation_status_collections")
    print(f"  local: {local_n:,} collections, last {local_last}")
    print(f"  Neon:  {neon_n:,} collections, last {neon_last}")

    # The laptop's `Station Status Collector` may have added a collection or
    # two locally since the dump.
    if neon_n > 0 and 0 <= local_n - neon_n <= 2:
        dump_file.unlink()
        print("\nSTATUS HISTORY COPIED. Now turn on the GitHub Actions workflow.")
    else:
        sys.exit(f"\nCounts differ; dump kept for checking: {dump_file}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--status-history"]:
        copy_status_history()
    elif not sys.argv[1:]:
        copy_app_tables()
    else:
        sys.exit("Usage: copy_to_neon.py [--status-history]")