"""Zákazy odbočení rozdělením uzlu (izochrony/turns.py)."""
import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from izochrony import turns

# křižovatka V=0, ramena N=1, E=2, S=3, W=4 - cesty: 0 = S-V, 1 = N-V, 2 = W-V, 3 = E-V (obousměrné)
ARMS = {3: 0, 1: 1, 4: 2, 2: 3}


def _graph():
    src, dst, way = [], [], []
    for node, w in ARMS.items():
        src += [node, 0]
        dst += [0, node]
        way += [w, w]
    return np.array(src), np.array(dst), np.array(way)


def _dist(n, src, dst, w):
    g = csr_matrix((w, (src, dst)), shape=(n, n))
    return dijkstra(g, indices=[3])[0]


def _apply(kind, frm, to):
    src, dst, way = _graph()
    add_from, add_src, new_dst, copy_of = turns.apply(5, src, dst, way, (np.array([kind]), np.array([frm]),
                                                                        np.array([0]), np.array([to])))
    s2 = np.r_[src, add_src]
    d2 = np.r_[new_dst, new_dst[add_from]]
    return 5 + len(copy_of), s2, d2, copy_of


def test_no_left_turn_forces_detour():
    n, s2, d2, copy_of = _apply(0, 0, 2)          # ze S nesmí doleva na W
    assert list(copy_of) == [0]
    out_of_copy = sorted(d2[s2 == 5].tolist())
    assert out_of_copy == [1, 2, 3]               # N, E, otočka zpět na S - ne W
    d = _dist(n, s2, d2, np.ones(len(s2)))
    assert d[4] == 4                              # S->V'->N->V->W místo S->V->W (2)
    assert d[2] == 2 and d[1] == 2                # rovně a doprava beze změny


def test_only_straight_on():
    n, s2, d2, _ = _apply(1, 0, 1)                # ze S jen rovně na N
    assert sorted(d2[s2 == 5].tolist()) == [1]
    d = _dist(n, s2, d2, np.ones(len(s2)))
    assert d[1] == 2 and d[4] == 4 and d[2] == 4
