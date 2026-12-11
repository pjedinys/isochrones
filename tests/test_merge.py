import numpy as np
import pytest

from izochrony import config as C
from izochrony import gtfs


def _feed(path, prefix, n_stops, start, end):
    """Minimální feed.npz: jeden spoj přes všechny zastávky, jedna služba."""
    path.mkdir(parents=True)
    u = lambda xs: np.asarray(xs, dtype=str)
    np.savez(path / "feed.npz",
             stop_id=u([f"{prefix}{i}" for i in range(n_stops)]), stop_name=u([f"Z{i}" for i in range(n_stops)]),
             stop_lat=np.zeros(n_stops), stop_lon=np.zeros(n_stops), stop_parent=u([""] * n_stops),
             stop_min_transfer=np.zeros(n_stops, np.int32),
             route_id=u(["r"]), route_short=u(["1"]), route_type=np.array([3], np.int16), route_color=u([""]),
             trip_id=u(["t"]), trip_route=np.array([0], np.int32), trip_service=np.array([0], np.int32),
             trip_ptr=np.array([0, n_stops], np.int64), st_stop=np.arange(n_stops, dtype=np.int32),
             st_arr=np.arange(n_stops, dtype=np.int32) * 60, st_dep=np.arange(n_stops, dtype=np.int32) * 60,
             st_pick=np.zeros(n_stops, np.int8), st_drop=np.zeros(n_stops, np.int8),
             service_id=u(["s"]), cal_svc=np.array([0], np.int32), cal_days=np.ones((1, 7), np.int8),
             cal_start=np.array([start], np.int32), cal_end=np.array([end], np.int32),
             cd_svc=np.zeros(0, np.int32), cd_date=np.zeros(0, np.int32), cd_type=np.zeros(0, np.int8),
             feed_start=np.int32(start), feed_end=np.int32(end))


def test_merge_offsets_and_validity(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "GTFS_DIR", tmp_path)
    _feed(tmp_path / "a", "a", 3, 20261211, 20261224)
    _feed(tmp_path / "b", "b", 2, 20261210, 20261231)
    gtfs.merge(["a", "b"], "ab")
    z = np.load(tmp_path / "ab" / "feed.npz")
    assert list(z["stop_id"]) == ["a:a0", "a:a1", "a:a2", "b:b0", "b:b1"]
    assert list(z["st_stop"]) == [0, 1, 2, 3, 4]                 # zastávky druhého feedu posunuté
    assert list(z["trip_ptr"]) == [0, 3, 5]
    assert list(z["trip_service"]) == [0, 1] and list(z["trip_route"]) == [0, 1]
    assert int(z["feed_start"]) == 20261211 and int(z["feed_end"]) == 20261224   # průnik


def test_merge_without_common_days_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "GTFS_DIR", tmp_path)
    _feed(tmp_path / "a", "a", 2, 20261211, 20261224)
    _feed(tmp_path / "old", "o", 2, 20261101, 20261120)        # zastaralý převod
    with pytest.raises(RuntimeError):
        gtfs.merge(["a", "old"], "x")
