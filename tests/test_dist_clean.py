"""Engine po sobě nechává pomocná pole sítí v původním stavu, po úspěšném výpočtu i po chybě uprostřed
(nepodaří se stáhnout dlaždici), a nemíchá data dvou sestavení. Zbytky by další trasa vzala jako hotové časy."""
import json
import shutil
import subprocess

import pytest

from izochrony import config as C

SITE = C.ROOT / "site"
pytestmark = pytest.mark.skipif(
    not (SITE / "data" / "transit" / "names.bin.gz").exists() or shutil.which("node") is None,
    reason="chybí export s jízdními řády nebo Node")

A, B, TO = [50.06958, 14.42946], [50.11600, 14.44244], [50.08223, 14.59794]


def _day():
    meta = json.loads((SITE / "data" / "meta.json").read_text(encoding="utf-8"))
    return meta["transit"]["dates"][min(2, len(meta["transit"]["dates"]) - 1)]


def _node(script, payload):
    res = subprocess.run(["node", str(C.ROOT / "tests" / script), str(SITE), json.dumps(payload)],
                         capture_output=True, text=True, encoding="utf-8", check=True, timeout=600)
    return json.loads(res.stdout)


def test_clean_after_app_sequence():
    r = _node("dist_clean_check.mjs", {"a": A, "b": B, "to": TO, "minutes": 40, "date": _day(), "depS": 43020})
    assert r["dirty"] == [], r["dirty"]
    assert r["routes"][0]["total"] == r["routes"][1]["total"], r["routes"]


@pytest.mark.parametrize("access,fail_after", [("car", 40), ("bike", 40), ("walk", 34)])
def test_clean_after_failed_download(access, fail_after):
    q = {"mode": "transit", "lat": A[0], "lon": A[1], "minutes": 40, "date": _day(), "depS": 43020,
         "access": access}
    r = _node("dist_error_check.mjs", {"failAfter": fail_after, "q": q})
    assert r["dirty"] == [], r


def test_new_build_during_session():
    """Nové sestavení na serveru: první volání se stahováním skončí DataChanged, další načte data znovu."""
    r = _node("data_change_check.mjs", {"a": [50.087, 14.421], "b": [49.195, 16.608]})
    assert r[0].startswith("A: ok") and r[1].startswith("A bez stahování: ok"), r
    assert "DataChanged" in r[2], r
    assert r[3].startswith("B znovu: ok") and r[4].startswith("A znovu: ok"), r
