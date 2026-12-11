import json
import struct

import numpy as np

from izochrony.isochrone import Job, lines_payload
from tests.test_polygons import lattice


def parse(buf):
    """Stejné čtení jako v prohlížeči (web/index.html: parse)."""
    assert buf[:4] == b"ISO2"
    hl = struct.unpack("<I", buf[4:8])[0]
    head = json.loads(buf[8:8 + hl])
    off, r = 8 + hl, {}
    for d in head["arrays"]:
        dt = np.dtype(d["dtype"])
        r[d["name"]] = np.frombuffer(buf, dt, d["length"], off)
        off += -(-d["length"] * dt.itemsize // 4) * 4
    assert off == len(buf)
    x = y = e = 0
    nx, ny = [], []
    for dx, dy in zip(r["cdx"].tolist(), r["cdy"].tolist()):
        if dx == -32768:
            x, y = int(r["cex"][e]), int(r["cey"][e])
            e += 1
        else:
            x, y = x + dx, y + dy
        nx.append(x)
        ny.append(y)
    ea = np.repeat(np.arange(len(r["nc"])), r["nc"])
    return head, {"nx": np.array(nx), "ny": np.array(ny), "nt": r["nt"], "ea": ea, "eb": r["eb"], "pw": r["pw"]}


def test_payload_edges_once_and_oriented():
    g, c = lattice(n=21)
    budget = 55
    dist, vis = g.run(np.array([c]), np.array([0.0]), budget)
    job = Job(("t",), "t", "walk", 0.0, 0.0, budget, g, dist.astype(np.float32), vis,
              (float(g.x[c]), float(g.y[c])), {"mode": "walk"})
    head, a = parse(lines_payload(job))
    ea, eb = a["ea"].astype(int), a["eb"].astype(int)
    pairs = {tuple(sorted(p)) for p in zip(ea, eb)}
    assert len(pairs) == len(ea)                      # každý úsek jednou
    ta, tb = a["nt"][ea], a["nt"][eb]
    assert np.all(ta <= budget)                       # začíná v dosaženém uzlu
    assert np.all((tb >= ta) | (tb == 65535))         # orientace od dřív dosaženého konce
    # všechny dosažené hrany mřížky jsou ve výstupu: uzly s t<=55 s v kosočtverci |dx|+|dy|<=5
    reached = int(np.sum(dist <= budget))
    assert reached == 61                              # 2*5*6+1
    xy = np.column_stack([a["nx"], a["ny"]])
    assert np.abs(xy[a["nt"] == 0]).max() == 0          # výchozí uzel = počátek
    # souřadnice po dekódování rozdílů sedí na celé jednotky
    exp = np.round(np.column_stack([g.x, g.y]) - np.array([g.x[c], g.y[c]]))
    reached_ids = np.sort(vis[dist[vis] <= budget])
    assert np.array_equal(xy[:len(reached_ids)], exp[reached_ids])
    # čas hrany jen pro úseky do nedosaženého uzlu
    assert len(a["pw"]) == int(np.sum(a["nt"][eb] == 65535))


def test_delta16_escapes_large_jumps():
    from izochrony.isochrone import _delta16
    qx = np.array([0, 5, 40000, 40001, -3])
    qy = np.array([0, -2, 7, 7, 100000])
    dx, dy, ex, ey = _delta16(qx, qy)
    x = y = e = 0
    out = []
    for a_, b_ in zip(dx.tolist(), dy.tolist()):
        if a_ == -32768:
            x, y = int(ex[e]), int(ey[e])
            e += 1
        else:
            x, y = x + a_, y + b_
        out.append((x, y))
    assert out == list(zip(qx.tolist(), qy.tolist()))
