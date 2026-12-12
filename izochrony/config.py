"""Cesty, regiony a rychlostní profily.

Všechny rychlosti jsou v km/h, časy v sekundách, vzdálenosti v metrech.
Uzly a časová mřížka jsou v EPSG:3857 (sedí na dlaždice mapy) - délky a plochy se
měří v EPSG:3035 (ETRS89-LAEA, plochojevný) nebo s měřítkem Mercatoru 1/cos(φ).
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RAW = DATA / "raw"
GRAPH_DIR = DATA / "graph"
GTFS_DIR = DATA / "gtfs"

# Geofabrik (kanonická adresa od 12/2026), záložní zrcadlo openstreetmap.fr (o trochu širší výřez)
OSM_URLS = [
    "https://download.geofabrik.de/europe/czech-republic/czech-republic-latest.osm.pbf",
    "https://download.openstreetmap.fr/extracts/europe/czech_republic-latest.osm.pbf",
]
OSM_URL = OSM_URLS[0]
OSM_PBF = RAW / "czech-republic-latest.osm.pbf"
PID_GTFS_URL = "https://data.pid.cz/PID_GTFS.zip"
PID_GTFS_ZIP = RAW / "PID_GTFS.zip"
# IDS JMK (Brno a Jihomoravský kraj) - oficiální GTFS KORDIS JMK - městskou dopravu Brna CIS JŘ nemá
IDSJMK_GTFS_URL = "https://kordis-jmk.cz/gtfs/gtfs.zip"
IDSJMK_GTFS_ZIP = RAW / "IDSJMK_GTFS.zip"
# celostátní jízdní řády (CIS JŘ -> GTFS, izochrony/cisjr.py) - když existují, sloučí se s PID
CISJR_GTFS_ZIP = RAW / "CISJR_GTFS.zip"

METRIC_CRS = "EPSG:3035"   # délky a plochy
GRAPH_CRS = "EPSG:3857"    # souřadnice uzlů a časové mřížky (= dlaždice webové mapy)
# kontrakce: nejdelší řetězec bez uzlu (m) - hustota bodů pro přichycení a rastr
MAX_CHAIN_M = {"walk": 100.0, "bike": 100.0, "car": 250.0}
SNAP_GRID_M = 1000.0       # buňka prostorového indexu (jednotky EPSG:3857)

# bbox = (min_lon, min_lat, max_lon, max_lat) - None = celý soubor
REGIONS: dict[str, dict] = {
    "cz": {
        "label": "Celá ČR",
        "bbox": None,
        "center": (49.80, 15.47),
        "modes": ["walk", "bike", "car"],
    },
    # malý region pro vývoj a testy (staví se za ~1,5 min)
    "praha": {
        "label": "Praha + okolí (~15 km)",
        "bbox": (14.05, 49.85, 14.90, 50.30),
        "center": (50.0870, 14.4210),
        "modes": ["walk", "bike", "car"],
    },
}
DEFAULT_REGION = "cz"

WALK_KMH = 4.8
# chůze mimo síť (náměstí, parky bez cest, parkoviště): zpomalení za nepřímost
OFFNET_DETOUR = 1.3

# ---------------------------------------------------------------- chůze
WALK_HIGHWAYS = {
    "footway", "path", "pedestrian", "steps", "living_street", "residential",
    "service", "track", "unclassified", "tertiary", "tertiary_link",
    "secondary", "secondary_link", "primary", "primary_link", "cycleway",
    "bridleway", "corridor", "platform", "road", "elevator",
}
WALK_STEPS_KMH = 2.6

# ---------------------------------------------------------------- kolo
BIKE_KMH = {
    "primary": 16, "primary_link": 16, "secondary": 16, "secondary_link": 16,
    "tertiary": 17, "tertiary_link": 17, "unclassified": 17, "residential": 16,
    "living_street": 12, "service": 14, "road": 14, "cycleway": 18,
    "track": 12, "path": 13, "bridleway": 10,
}
BIKE_PUSH_KMH = 5.0   # chodník / pěší zóna bez povolení: kolo se vede
BIKE_CARRY_KMH = 2.0  # schody

# ---------------------------------------------------------------- auto
# výchozí povolená rychlost, když chybí maxspeed (ČR)
CAR_DEFAULT_MAXSPEED = {
    "motorway": 130, "motorway_link": 70, "trunk": 110, "trunk_link": 60,
    "primary": 80, "primary_link": 50, "secondary": 70, "secondary_link": 50,
    "tertiary": 60, "tertiary_link": 40, "unclassified": 50, "residential": 40,
    "living_street": 20, "service": 20, "road": 40,
}
CAR_NO_SNAP = {"motorway", "motorway_link", "trunk", "trunk_link"}
# průměrná zpomalení oproti povolené rychlosti (křižovatky, provoz) - bez dat
# o skutečné dopravě je to heuristika - ladit podle referenčních jízd
CAR_SPEED_FACTOR = ((50, 0.60), (90, 0.75), (999, 0.88))
CAR_SIGNAL_DELAY_S = 12.0
MAXSPEED_ZONES = {
    "cz:urban": 50, "cz:rural": 90, "cz:motorway": 130, "cz:trunk": 110,
    "cz:living_street": 20, "cz:zone30": 30, "walk": 6, "none": 130,
}

DENY = {"no", "private", "agricultural", "forestry", "delivery", "military",
        "emergency", "use_sidepath", "discouraged_no"}
ALLOW = {"yes", "designated", "permissive", "destination", "customers", "official"}
