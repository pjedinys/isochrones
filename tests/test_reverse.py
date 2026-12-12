"""Izochrona "do bodu" (obrácený výpočet ve web/worker.js) proti dopřednému výpočtu z vybraných míst.

Auto, kolo, chůze: čas z místa do cíle = dopředný výpočet z toho místa. MHD (příjezd do 8:00, okno 0):
z místa s odjezdem 8:00 - T se do cíle dojede nejpozději v 8:00. Potřebuje export site/ a Node.
"""
import json
import shutil
import subprocess

import pytest

from izochrony import config as C

SITE = C.ROOT / "site"
pytestmark = pytest.mark.skipif(
    not (SITE / "data" / "meta.json").exists() or shutil.which("node") is None, reason="chybí export site/ nebo Node")


def test_reverse_matches_forward():
    meta = json.loads((SITE / "data" / "meta.json").read_text(encoding="utf-8"))
    queries = [{"lat": 50.08755, "lon": 14.42115, "mode": "walk", "minutes": 20},
               {"lat": 49.1951, "lon": 16.6081, "mode": "bike", "minutes": 25},
               {"lat": 50.08755, "lon": 14.42115, "mode": "car", "minutes": 25}]
    if "transit" in meta:
        day = meta["transit"]["dates"][min(3, len(meta["transit"]["dates"]) - 1)]
        base = {"mode": "transit", "minutes": 40, "date": day, "depS": 8 * 3600, "windowS": 0, "percentile": 50,
                "samples": 10}
        queries += [{**base, "lat": 50.08755, "lon": 14.42115},
                    {**base, "lat": 50.08755, "lon": 14.42115, "access": "car"},
                    {**base, "lat": 49.1951, "lon": 16.6068, "access": "bike_train", "minutes": 50}]
    res = subprocess.run(["node", str(C.ROOT / "tests" / "rev_check.mjs"), str(SITE), json.dumps(queries)],
                         capture_output=True, text=True, check=True, timeout=900)
    for q, r in zip(queries, json.loads(res.stdout)):
        assert r["checked"] >= 8, (q["mode"], r)
        assert r["bad"] == 0, (q["mode"], r)
