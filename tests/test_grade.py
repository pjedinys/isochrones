import numpy as np

from izochrony.grade import WAY_FLAT, WAY_STEPS, apply, bike_speed, smooth_ref_heights, walk_factor


def test_walk_tobler_shape():
    f = walk_factor(np.array([-0.05, 0.0, 0.1, -0.2]))
    assert f[0] > f[1] == np.float32(1.0)   # mírně z kopce nejrychleji, rovina = 1
    assert f[2] < 0.75 and f[3] < 1.0


def test_bike_speed_monotone_and_capped():
    s = np.linspace(-0.2, 0.2, 41)
    v = bike_speed(np.full(len(s), 16.0), s)
    assert abs(v[20] - 16.0) < 1e-3                 # rovina = rychlost profilu
    assert np.all(np.diff(v) <= 1e-4)               # čím víc do kopce, tím pomaleji
    assert v.max() <= 28.0 + 1e-3 and v.min() >= 4.0 - 1e-3


def test_smoothing_and_bridge():
    # cesta 0: 5 uzlů po 5 m s šumem - cesta 1: most přes údolí (uprostřed terén -20 m)
    h = np.array([100, 102, 99, 101, 100, 200, 180, 200], np.float32)
    seglen = np.array([5, 5, 5, 5, 999, 50, 50], np.float64)
    way_ptr = np.array([0, 5, 8], np.int64)
    wflag = np.array([0, WAY_FLAT], np.int8)
    out = smooth_ref_heights(h, seglen, way_ptr, wflag, 10.0)
    assert np.ptp(out[:5]) < np.ptp(h[:5])          # šum utlumen
    assert np.allclose(out[5:], [200, 200, 200])     # most rovně mezi konci


def test_apply_direction_and_steps():
    fwd = np.array([4.8, 4.8], np.float32)
    bwd = np.array([4.8, 4.8], np.float32)
    slope = np.array([0.05, 0.05], np.float32)      # stoupá ve směru tam (zpět -5 % = Toblerovo maximum)
    flags = np.array([0, WAY_STEPS], np.int8)
    f, b = apply("walk", fwd, bwd, slope, flags)
    assert f[0] < 4.8 < b[0]                        # tam do kopce pomaleji, zpět rychleji
    assert f[1] == b[1] == np.float32(4.8)          # schody mají vlastní rychlost
    fb, bb = apply("bike", np.array([16.0, 0.0], np.float32), np.array([16.0, 16.0], np.float32),
                   np.array([0.06, 0.06], np.float32), np.array([0, 0], np.int8))
    assert fb[0] < 16 < bb[0] and fb[1] == 0        # zakázaný směr zůstane zakázaný
