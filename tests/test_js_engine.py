"""Výpočet v prohlížeči (web/worker.js, spuštěný v Node) musí dát totéž co Python engine.

Potřebuje postavené grafy (data/graph/cz) a export (site/) - jinak se přeskočí.
Rozdíly vznikají jen zaokrouhlením při exportu (časy hran na 0,1 s, souřadnice na
jednotky EPSG:3857), proto tolerance 0,05 min a 0,1 % dosažených uzlů.
"""
import datetime as dt
import json
import math
import shutil
import subprocess

import numpy as np
import pytest

from izochrony import config as C
from izochrony import isochrone as iso

SITE = C.ROOT / "site"
PROBES = [[50.0794, 14.4307], [50.0831, 14.4353], [50.1065, 14.2667], [50.0537, 14.2911],
          [50.1093, 14.5776], [50.0311, 14.4905], [50.0755, 14.4378], [50.0911, 14.4012]]

pytestmark = pytest.mark.skipif(
    not (SITE / "data" / "meta.json").exists() or not (C.GRAPH_DIR / "cz" / "walk.npz").exists()
    or shutil.which("node") is None,
    reason="chybí export site/, grafy cz nebo Node")


def _probe(g, dist, la, lo):
    nodes, d = g.nearest(lo, la, k=6, max_dist=300)
    nodes, d = nodes[0], d[0]
    ok = nodes >= 0
    return float(np.min(dist[nodes[ok]] + d[ok] * C.OFFNET_DETOUR / (C.WALK_KMH / 3.6))) / 60 if ok.any() else math.inf


def _python(mode, lat, lon, minutes, dep=None, access="walk"):
    job = iso.compute("cz", mode, lat, lon, minutes, dep, window_min=10, access=access)
    probes = [_probe(job.g, job.dist, la, lo) for la, lo in PROBES]
    reached = int(np.sum(job.dist[job.visited] <= job.budget))
    if "direct" in job.meta:   # kolo/auto k zastávce: v mapě je i přímý dosah tím vozidlem
        g2, d2, v2 = job.meta["direct"]
        probes = [min(a, _probe(g2, d2, la, lo)) for a, (la, lo) in zip(probes, PROBES)]
        reached += int(np.sum(d2[v2] <= job.budget))
    return reached, probes


def test_browser_engine_matches_python():
    meta = json.loads((SITE / "data" / "meta.json").read_text(encoding="utf-8"))
    cases = [("walk", 50.08755, 14.42115, 30), ("bike", 50.08755, 14.42115, 30),
             ("car", 50.08755, 14.42115, 60), ("car", 49.1951, 16.6081, 45)]
    # auto: plný detail všech dosažených dlaždic (jinak jen jádro mimo okolí bodu - viz test_lod.py)
    queries = [{"lat": la, "lon": lo, "mode": m, "minutes": mi, "probes": PROBES, "view": "all"} for m, la, lo, mi in cases]
    dep = None
    if "transit" in meta:
        day = dt.date.fromisoformat(meta["transit"]["dates"][min(3, len(meta["transit"]["dates"]) - 1)])
        dep = dt.datetime.combine(day, dt.time(8, 0))
        for access, la, lo, mi in (("walk", 50.08755, 14.42115, 60), ("bike", 50.08755, 14.42115, 45),
                                   ("car", 50.0313, 14.2600, 45)):
            cases.append(("transit", la, lo, mi, access))
            queries.append({"lat": la, "lon": lo, "mode": "transit", "minutes": mi, "probes": PROBES,
                            "date": day.isoformat(), "depS": 8 * 3600, "windowS": 600, "percentile": 50,
                            "access": access})
    res = subprocess.run(["node", str(C.ROOT / "tests" / "js_engine.mjs"), str(SITE), json.dumps(queries)],
                         capture_output=True, text=True, check=True, timeout=600)
    js = json.loads(res.stdout)
    for (mode, lat, lon, minutes, *acc), r in zip(cases, js):
        reached, probes = _python(mode, lat, lon, minutes, dep if mode == "transit" else None,
                                  acc[0] if acc else "walk")
        assert abs(r["reached"] - reached) <= max(5, reached * 0.001), (mode, r["reached"], reached)
        for a, b in zip(r["probes"], probes):
            a = math.inf if a is None else a
            assert (math.isinf(a) and math.isinf(b)) or abs(a - b) <= 0.05, (mode, a, b)


def test_wasm_egress_matches_js():
    """Pěší odchod MHD: WebAssembly SIMD (engine/egress.wat) = záložní výpočet v JS, bit po bitu."""
    meta = json.loads((SITE / "data" / "meta.json").read_text(encoding="utf-8"))
    if "transit" not in meta:
        pytest.skip("export bez MHD")
    day = meta["transit"]["dates"][0]
    base = {"lat": 50.08755, "lon": 14.42115, "mode": "transit", "date": day, "depS": 8 * 3600, "percentile": 50}
    queries = [{**base, "minutes": 45, "windowS": 600}, {**base, "minutes": 45, "windowS": 600, "arrive": True},
               {**base, "minutes": 30, "windowS": 300, "access": "bike", "percentile": 80},
               {**base, "minutes": 30, "windowS": 0}]
    out = {}
    for how in ("wasm", "js"):
        res = subprocess.run(["node", str(C.ROOT / "tests" / "wasm_check.mjs"), str(SITE), how, json.dumps(queries)],
                             capture_output=True, text=True, check=True, timeout=600)
        out[how] = json.loads(res.stdout)
    assert all(o["simd"] for o in out["wasm"]) and not any(o["simd"] for o in out["js"])
    assert [o["hash"] for o in out["wasm"]] == [o["hash"] for o in out["js"]]
