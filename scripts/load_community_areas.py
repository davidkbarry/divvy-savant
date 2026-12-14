"""
Load Chicago's community area shapes and match every station to the
community area it sits in.

Usage (from the project folder):
    .\\.venv\\Scripts\\python.exe scripts\\load_community_areas.py
    .\\.venv\\Scripts\\python.exe scripts\\load_community_areas.py --download

Shapes come from the City of Chicago Data Portal (Boundaries - Community
Areas, dataset igwz-8jzy). They're downloaded once and saved to
data\\raw\\community_areas.json; later runs reuse that file. --download
fetches a fresh copy.

Rebuilds two tables in the local `divvy_workbench` database:
    community_areas          one row per community area (77), with its
                             region (from REGIONS below) and its shape as
                             GeoJSON (`geometry`)
    station_community_areas  one row per station in `all_stations` that
                             sits inside a community area

Run by monthly_refresh.py after build_station_matches.py (which rebuilds
`all_stations`), so new stations get a community area. copy_to_neon.py
copies both tables to Neon.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import keyring
import psycopg


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SHAPES_FILE = PROJECT_ROOT / "data" / "raw" / "community_areas.json"
SHAPES_URL = "https://data.cityofchicago.org/api/v3/views/igwz-8jzy/query.json"
EXPECTED_AREAS = 77

# Region of each community area (by area_number), from the Chicago
# Department of Public Health map "City of Chicago Regions"
# (Office of Policy & Planning, September 24, 2010):
# https://www.chicago.gov/dam/city/depts/cdph/policy_planning/PP_PlanningRegions101810.pdf
REGIONS = {
    "North":     [1, 2, 3, 4, 5, 6, 7, 77],
    "Central":   [8, 32, 33],
    "Northwest": [9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 76],
    "West":      [23, 24, 25, 26, 27, 28, 29, 30, 31],
    "Southwest": [34, 37, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68,
                  70],
    "South":     [35, 36, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 69],
    "Far South": [49, 50, 51, 52, 53, 54, 55, 71, 72, 73, 74, 75],
}
REGION_OF = {n: region for region, numbers in REGIONS.items() for n in numbers}

CREATE_SQL = """
    DROP TABLE IF EXISTS station_community_areas;
    DROP TABLE IF EXISTS community_areas;

    CREATE TABLE community_areas (
        area_number integer PRIMARY KEY,
        community   text    NOT NULL,
        region      text    NOT NULL,   -- one of the 7 keys of REGIONS
        geometry    jsonb   NOT NULL,   -- GeoJSON MultiPolygon (lon, lat)
        updated_at  timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE station_community_areas (
        station_id  text    PRIMARY KEY,
        area_number integer NOT NULL REFERENCES community_areas,
        updated_at  timestamptz NOT NULL DEFAULT now()
    );
"""


# --------------------------------------------------
# Shapes
# --------------------------------------------------

def download_shapes():
    print(f"Downloading community areas from {SHAPES_URL} ...")
    # Python can fail to verify data.cityofchicago.org's certificate
    # (CERTIFICATE_VERIFY_FAILED) where a browser succeeds. The truststore
    # package, if installed, makes Python verify certificates the way
    # Windows does, which fixes that.
    try:
        import truststore
        truststore.inject_into_ssl()
    except ImportError:
        pass

    request = urllib.request.Request(
        SHAPES_URL, headers={"User-Agent": "divvy-workbench"}
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            raw = response.read()
    except urllib.error.URLError as err:
        sys.exit(
            f"\nDownload failed: {err.reason}\n\n"
            "Fix it one of two ways, then rerun this script:\n"
            "  1. Install truststore (from the project folder):\n"
            "       .\\.venv\\Scripts\\python.exe -m pip install truststore\n"
            f"  2. Or open {SHAPES_URL} in a browser and save the page as\n"
            f"       {SHAPES_FILE}"
        )
    SHAPES_FILE.parent.mkdir(parents=True, exist_ok=True)
    SHAPES_FILE.write_bytes(raw)
    print(f"Saved {len(raw) / 1e6:.1f} MB to {SHAPES_FILE}")


def read_shapes():
    """[(area_number, community, GeoJSON geometry)], sorted by area_number."""
    rows = json.loads(SHAPES_FILE.read_text(encoding="utf-8"))
    areas = []
    for row in rows:
        geometry = row["the_geom"]
        if geometry["type"] == "Polygon":   # store everything as MultiPolygon
            geometry = {"type": "MultiPolygon",
                        "coordinates": [geometry["coordinates"]]}
        areas.append((int(row["area_numbe"]), row["community"].strip(),
                      geometry))
    areas.sort()
    if len(areas) != EXPECTED_AREAS:
        print(f"WARNING: {len(areas)} community areas in the file, "
              f"expected {EXPECTED_AREAS}.")
    no_region = [f"{n}-{c}" for n, c, _ in areas if n not in REGION_OF]
    if no_region:
        sys.exit(f"No region in REGIONS for: {', '.join(no_region)}")
    return areas


# --------------------------------------------------
# Point in community area
# --------------------------------------------------

def in_ring(x, y, ring):
    """Ray casting: is (x, y) inside the closed ring [[x, y], ...]?"""
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def in_multipolygon(x, y, coordinates):
    """Inside any polygon's outer ring, and not inside one of its holes."""
    return any(
        in_ring(x, y, polygon[0])
        and not any(in_ring(x, y, hole) for hole in polygon[1:])
        for polygon in coordinates
    )


def bounding_box(coordinates):
    xs = [p[0] for polygon in coordinates for p in polygon[0]]
    ys = [p[1] for polygon in coordinates for p in polygon[0]]
    return min(xs), min(ys), max(xs), max(ys)


def match_stations(stations, areas):
    """
    {station_id: area_number} for stations inside a community area, and
    the list of (station_id, name) that aren't in any.
    """
    boxes = [(number, bounding_box(geometry["coordinates"]),
              geometry["coordinates"])
             for number, _, geometry in areas]
    matched, unmatched = {}, []
    for station_id, name, lat, lon in stations:
        for number, (x0, y0, x1, y1), coordinates in boxes:
            if (x0 <= lon <= x1 and y0 <= lat <= y1
                    and in_multipolygon(lon, lat, coordinates)):
                matched[station_id] = number
                break
        else:
            unmatched.append((station_id, name))
    return matched, unmatched


# --------------------------------------------------
# Main
# --------------------------------------------------

def connect_local():
    password = keyring.get_password("DivvyWorkbench", "postgres")
    if password is None:
        sys.exit("PostgreSQL credentials not found in Windows Credential Manager.")
    return psycopg.connect(
        dbname="divvy_workbench",
        user="postgres",
        password=password,
        host="localhost",
        port=5432,
    )


def main():
    if sys.argv[1:] not in ([], ["--download"]):
        sys.exit("Usage: load_community_areas.py [--download]")

    print("LOAD COMMUNITY AREAS")
    print("=" * 55)
    start = time.time()

    if sys.argv[1:] == ["--download"] or not SHAPES_FILE.is_file():
        download_shapes()
    areas = read_shapes()
    names = {number: community for number, community, _ in areas}

    with connect_local() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT station_id, name, lat, lon
            FROM all_stations
            WHERE lat IS NOT NULL AND lon IS NOT NULL;
        """)
        stations = cur.fetchall()
        matched, unmatched = match_stations(stations, areas)

        cur.execute(CREATE_SQL)
        cur.executemany(
            "INSERT INTO community_areas "
            "(area_number, community, region, geometry) "
            "VALUES (%s, %s, %s, %s);",
            [(n, c, REGION_OF[n], json.dumps(g)) for n, c, g in areas],
        )
        cur.executemany(
            "INSERT INTO station_community_areas (station_id, area_number) "
            "VALUES (%s, %s);",
            sorted(matched.items()),
        )

    per_area = {}
    for number in matched.values():
        per_area[number] = per_area.get(number, 0) + 1

    print(f"\ncommunity_areas:          {len(areas):,} rows")
    print(f"station_community_areas:  {len(matched):,} of "
          f"{len(stations):,} stations matched")
    print("\nStations per region:")
    for region, numbers in REGIONS.items():
        count = sum(per_area.get(n, 0) for n in numbers)
        print(f"  {region:<12}{count:>5,}")
    empty = [names[n] for n in names if n not in per_area]
    if empty:
        print(f"Community areas with no stations: {', '.join(empty)}")
    if unmatched:
        print(f"\nStations outside every community area ({len(unmatched)}), "
              "e.g. Evanston or Oak Park:")
        for station_id, name in sorted(unmatched, key=lambda s: s[1]):
            print(f"  {station_id:<40}{name}")
    print(f"\nDone ({time.time() - start:.0f}s)")


if __name__ == "__main__":
    main()