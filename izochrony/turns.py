"""Zákazy odbočení (OSM relace type=restriction) pro auto.

Zákaz "z cesty F přes uzel V do cesty T" (no_*), nebo příkaz "z F přes V jen do T" (only_*).
Uvažují se jen zákazy přes uzel (přes cestu jsou vzácné a vynechávají se) a ty, které platí pro
osobní auta (bez except=motorcar/motor_vehicle - restriction:motorcar má přednost).

Uplatnění rozdělením uzlu: každá hrana, která do V vjíždí z cesty se zákazem, dostane vlastní
kopii V (stejné souřadnice) a z kopie vedou jen povolené hrany. Ostatní hrany do V zůstávají
u původního uzlu se všemi odbočkami. Je to přesné a graf naroste jen v uzlech se zákazem.
"""
from __future__ import annotations

import time
from collections import defaultdict

import numpy as np


def read_restrictions(pbf) -> list[tuple[str, int, int, int]]:
    """[(druh 'no'/'only', id cesty z, id uzlu přes, id cesty do)] pro osobní auta."""
    import osmium
    out, skipped = [], defaultdict(int)
    t0 = time.time()
    fp = osmium.FileProcessor(str(pbf), osmium.osm.RELATION).with_filter(osmium.filter.KeyFilter("type"))
    for r in fp:
        tg = r.tags
        if tg.get("type") != "restriction":
            continue
        val = tg.get("restriction:motorcar") or tg.get("restriction")
        if not val:
            skipped["bez druhu"] += 1
            continue
        exc = {x.strip() for x in (tg.get("except") or "").split(";")}
        if exc & {"motorcar", "motor_vehicle", "vehicle"} and "restriction:motorcar" not in tg:
            skipped["výjimka pro auta"] += 1
            continue
        kind = "no" if val.startswith("no_") else "only" if val.startswith("only_") else None
        if kind is None:
            skipped["jiný druh"] += 1
            continue
        frm, via, to = [], [], []
        for m in r.members:
            if m.role == "from" and m.type == "w":
                frm.append(m.ref)
            elif m.role == "to" and m.type == "w":
                to.append(m.ref)
            elif m.role == "via":
                via.append((m.type, m.ref))
        if len(frm) != 1 or len(to) != 1 or len(via) != 1 or via[0][0] != "n":
            skipped["přes cestu / neúplný"] += 1
            continue
        out.append((kind, frm[0], via[0][1], to[0]))
    print(f"  zákazy odbočení: {len(out):,} přes uzel ({time.time() - t0:.0f} s); vynecháno "
          + ", ".join(f"{k} {v:,}" for k, v in skipped.items()), flush=True)
    return out


def apply(n, src, dst, way_e, restr):
    """Rozdělí uzly se zákazy. src/dst/way_e: orientované hrany (indexy uzlů a cest), restr: pole
    (druh 1 = only / 0 = no, index cesty z, index uzlu přes, index cesty do).
    Vrací (nové hrany: index původní hrany pro každou přidanou, jejich nový src), přesměrování
    dst pro existující hrany a copy_of (původní uzel každé kopie)."""
    kind, fw, vn, tw = restr
    # jeden dtype všude: searchsorted s jiným dtype by pokaždé převáděl celé pole (minuty na ČR)
    src, dst = src.astype(np.int64), dst.astype(np.int64)
    vn = np.asarray(vn, np.int64)
    o_in = np.argsort(dst, kind="stable")
    d_sorted = dst[o_in]
    o_out = np.argsort(src, kind="stable")
    s_sorted = src[o_out]

    def edges_in(v):
        a, b = np.searchsorted(d_sorted, v), np.searchsorted(d_sorted, v, side="right")
        return o_in[a:b]

    def edges_out(v):
        a, b = np.searchsorted(s_sorted, v), np.searchsorted(s_sorted, v, side="right")
        return o_out[a:b]

    forbidden: dict[int, set] = defaultdict(set)    # vjezdová hrana -> zakázané výjezdové hrany
    applied = 0
    for k, f, v, t in zip(kind, fw, vn, tw):
        ein = [e for e in edges_in(v) if way_e[e] == f]
        eout = edges_out(v)
        to_e = {int(e) for e in eout if way_e[e] == t}
        if not ein or not to_e:
            continue
        bad = to_e if k == 0 else {int(e) for e in eout} - to_e
        if not bad:
            continue
        applied += 1
        for e in ein:
            forbidden[int(e)] |= bad
    new_dst = dst.copy()   # int64 - volající převede
    add_from, add_src, copy_of = [], [], []
    for e_in, bad in forbidden.items():
        v = int(dst[e_in])
        c = n + len(copy_of)
        copy_of.append(v)
        new_dst[e_in] = c
        for e in edges_out(v):
            if int(e) not in bad:
                add_from.append(int(e))
                add_src.append(c)
    print(f"  zákazy odbočení: uplatněno {applied:,}, {len(copy_of):,} kopií uzlů, {len(add_from):,} hran navíc",
          flush=True)
    return (np.asarray(add_from, np.int64), np.asarray(add_src, np.int64), new_dst,
            np.asarray(copy_of, np.int64))
