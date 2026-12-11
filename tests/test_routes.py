"""Trasy (web/worker.js v Node): čas trasy = čas izochrony v cíli; trasa MHD má jízdy po sobě."""
import json
import shutil
import subprocess

import pytest

from izochrony import config as C

SITE = C.ROOT / "site"
pytestmark = pytest.mark.skipif(
    not (SITE / "data" / "transit" / "names.bin.gz").exists() or shutil.which("node") is None,
    reason="chybí export s názvy zastávek nebo Node")


def test_routes():
    meta = json.loads((SITE / "data" / "meta.json").read_text(encoding="utf-8"))
    day = meta["transit"]["dates"][min(3, len(meta["transit"]["dates"]) - 1)]
    queries = [{"lat": 50.0870, "lon": 14.4210, "mode": "car", "minutes": 40, "to": [50.0536, 14.2911]},
               {"lat": 49.1951, "lon": 16.6068, "mode": "bike", "minutes": 40, "to": [49.2100, 16.5600]},
               {"lat": 50.0870, "lon": 14.4210, "mode": "walk", "minutes": 30, "to": [50.0755, 14.4378]},
               {"lat": 50.0870, "lon": 14.4210, "mode": "transit", "minutes": 60, "to": [50.0536, 14.2911],
                "date": day, "depS": 8 * 3600, "windowS": 0, "percentile": 50}]
    res = subprocess.run(["node", str(C.ROOT / "tests" / "route_check.mjs"), str(SITE), json.dumps(queries)],
                         capture_output=True, text=True, check=True, timeout=900)
    for q, r in zip(queries, json.loads(res.stdout)):
        if q["mode"] == "transit":
            assert r["ordered"] and r["rides"], r
            assert abs(r["route"] - r["probe"]) <= 60, r    # okno 0: trasa i izochrona pro týž odjezd
        else:
            assert abs(r["route"] - r["probe"]) <= 2, r
