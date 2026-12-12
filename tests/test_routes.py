"""Trasy (web/worker.js v Node): čas trasy = čas izochrony v cíli (i "do bodu") - trasa MHD má jízdy
po sobě a varianty spojů jsou různé, seřazené a v čase - cíl mimo izochronu a navigace do bodu."""
import json
import shutil
import subprocess

import pytest

from izochrony import config as C

SITE = C.ROOT / "site"
pytestmark = pytest.mark.skipif(
    not (SITE / "data" / "transit" / "names.bin.gz").exists() or shutil.which("node") is None,
    reason="chybí export s názvy zastávek nebo Node")

PRAHA, ZLICIN = [50.0870, 14.4210], [50.0536, 14.2911]


def test_routes():
    meta = json.loads((SITE / "data" / "meta.json").read_text(encoding="utf-8"))
    day = meta["transit"]["dates"][min(3, len(meta["transit"]["dates"]) - 1)]
    mhd = {"mode": "transit", "minutes": 60, "date": day, "depS": 8 * 3600, "windowS": 0, "percentile": 50}
    queries = [{"lat": PRAHA[0], "lon": PRAHA[1], "mode": "car", "minutes": 40, "to": ZLICIN},
               {"lat": PRAHA[0], "lon": PRAHA[1], "mode": "car", "minutes": 40, "to": ZLICIN, "arrive": True},
               {"lat": 49.1951, "lon": 16.6068, "mode": "bike", "minutes": 40, "to": [49.2100, 16.5600]},
               {"lat": PRAHA[0], "lon": PRAHA[1], "mode": "walk", "minutes": 30, "to": [50.0755, 14.4378]},
               {"lat": PRAHA[0], "lon": PRAHA[1], **mhd, "to": ZLICIN},
               {"lat": PRAHA[0], "lon": PRAHA[1], **mhd, "to": ZLICIN, "arrive": True},
               # cíl daleko za izochronou (30 min) -> samostatné hledání, varianty zůstanou
               {"lat": PRAHA[0], "lon": PRAHA[1], **mhd, "minutes": 30, "to": [49.1951, 16.6068]},
               # navigace do bodu (další úsek trasy "do bodu"): z cíle do q.from s příjezdem v depS
               {"lat": PRAHA[0], "lon": PRAHA[1], **mhd, "nav": True, "arrive": True, "from": ZLICIN,
                "to": [50.1036, 14.4511]}]
    res = subprocess.run(["node", str(C.ROOT / "tests" / "route_check.mjs"), str(SITE), json.dumps(queries)],
                         capture_output=True, text=True, check=True, timeout=900)
    for q, r in zip(queries, json.loads(res.stdout)):
        if q["mode"] == "transit":
            assert r["ordered"] and r["rides"] and r["distinct"] and r["inTime"], r
            if q.get("nav"):
                assert r["options"] == 1, r
            elif q["minutes"] >= 60:
                assert r["options"] >= 3, r                  # spoje do hodiny
                assert abs(r["route"] - r["probe"]) <= 60, r  # okno 0: trasa i izochrona pro týž odjezd
            else:
                assert r["options"] >= 2 and r["route"] > q["minutes"] * 60, r
        else:
            assert abs(r["route"] - r["probe"]) <= 2, r
