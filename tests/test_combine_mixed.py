"""Spojení výpočtů na různých sítích (auto + MHD, kolo + auto, P+R + MHD): "aspoň jednoho" je nejvýš vlastní
čas uzlu, "všech najednou" aspoň vlastní čas, a čas auta pokračuje pěšky do vedlejších ulic pěší sítě."""
import json
import shutil
import subprocess

import pytest

from izochrony import config as C

SITE = C.ROOT / "site"
pytestmark = pytest.mark.skipif(
    not (SITE / "data" / "transit" / "names.bin.gz").exists() or shutil.which("node") is None,
    reason="chybí export s jízdními řády nebo Node")


def _day():
    meta = json.loads((SITE / "data" / "meta.json").read_text(encoding="utf-8"))
    return meta["transit"]["dates"][min(2, len(meta["transit"]["dates"]) - 1)]


def _run(a, b):
    res = subprocess.run(["node", str(C.ROOT / "tests" / "combine_mixed_check.mjs"), str(SITE),
                          json.dumps({"a": a, "b": b})],
                         capture_output=True, text=True, encoding="utf-8", check=True, timeout=600)
    return json.loads(res.stdout)


def test_car_and_transit_any_spreads_on_foot():
    # auto do bodu u Berouna, MHD do Kostelce nad Černými lesy: autem je to k většině ulic kolem B rychlejší
    r = _run({"mode": "car", "lat": 50.00068, "lon": 14.14902, "minutes": 90, "arrive": True},
             {"mode": "transit", "lat": 49.9940, "lon": 14.8590, "minutes": 90, "arrive": True,
              "date": _day(), "depS": 43020})
    assert r["any"]["bad"] == 0 and r["all"]["bad"] == 0, r
    # dřív jen uzly do 40 m od silnice (~30 %), teď i vedlejší ulice
    assert r["any"]["fasterViaA"] > 0.6 * r["any"]["walkNodesB"], r


@pytest.mark.parametrize("a,b", [
    ({"mode": "bike", "lat": 49.1951, "lon": 16.6068, "minutes": 40}, {"mode": "car", "lat": 49.2100, "lon": 16.5600, "minutes": 20}),
    ({"mode": "transit", "access": "car", "lat": 50.0870, "lon": 14.4210, "minutes": 45, "depS": 28800},
     {"mode": "transit", "lat": 50.1036, "lon": 14.4511, "minutes": 45, "depS": 28800}),
])
def test_mixed_invariants(a, b):
    for q in (a, b):
        if q["mode"] == "transit":
            q["date"] = _day()
    r = _run(a, b)
    assert r["any"]["bad"] == 0 and r["all"]["bad"] == 0, r
