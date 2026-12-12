"""Jádro sítě (LOD, auto a kolo): časy v uzlech jádra se rovnají plnému detailu (web/worker.js v Node).

Potřebuje export site/ s jádrem auta a Node - jinak se přeskočí.
"""
import json
import shutil
import subprocess

import pytest

from izochrony import config as C

SITE = C.ROOT / "site"
pytestmark = pytest.mark.skipif(
    not (SITE / "data" / "car" / "c0.bin.gz").exists() or shutil.which("node") is None,
    reason="chybí export s jádrem auta nebo Node")


def test_core_times_equal_full_detail():
    queries = [{"lat": 50.08755, "lon": 14.42115, "mode": "car", "minutes": 60},
               {"lat": 49.1951, "lon": 16.6081, "mode": "car", "minutes": 45},
               {"lat": 49.74933, "lon": 13.39233, "mode": "car", "minutes": 120},
               {"lat": 49.1951, "lon": 16.6081, "mode": "bike", "minutes": 60}]
    res = subprocess.run(["node", str(C.ROOT / "tests" / "lod_check.mjs"), str(SITE), json.dumps(queries)],
                         capture_output=True, text=True, check=True, timeout=900)
    for q, r in zip(queries, json.loads(res.stdout)):
        assert r["coarseNodes"] > 0, q          # opravdu se počítalo přes jádro
        assert r["common"] > 1000 and r["diff"] == 0 and r["maxd"] <= 1, (q, r)
        assert r["missing"] <= 3, (q, r)
