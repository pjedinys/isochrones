"""Rychlostní profily: OSM tagy cesty -> (rychlost tam, rychlost zpět) v km/h, 0 = zakázáno."""
from __future__ import annotations

import re

from . import config as C

_NUM = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(mph|km/h|kmh)?\s*$")


def _access(tags: dict, *keys: str) -> bool | None:
    """Nejkonkrétnější přístupový tag vyhrává (keys od nejobecnějšího)."""
    verdict = None
    for k in keys:
        v = tags.get(k)
        if v is None:
            continue
        v = v.split(";")[0].strip()
        if v in C.DENY:
            verdict = False
        elif v in C.ALLOW:
            verdict = True
    return verdict


def parse_maxspeed(raw: str | None) -> float | None:
    if not raw:
        return None
    raw = raw.strip().lower()
    if raw in C.MAXSPEED_ZONES:
        return float(C.MAXSPEED_ZONES[raw])
    m = _NUM.match(raw.split(";")[0])
    if not m:
        return None
    v = float(m.group(1))
    if m.group(2) == "mph":
        v *= 1.609344
    return v if 3 <= v <= 150 else None


def _oneway(tags: dict, mode_key: str | None = None) -> int:
    """1 = jen tam, -1 = jen zpět, 0 = obousměrně."""
    if mode_key and tags.get(mode_key) in ("no", "false", "0"):
        return 0
    ow = tags.get("oneway")
    if ow in ("yes", "true", "1"):
        return 1
    if ow == "-1" or ow == "reverse":
        return -1
    if ow in ("no", "false", "0"):
        return 0
    if tags.get("junction") in ("roundabout", "circular"):
        return 1
    if tags.get("highway") in ("motorway", "motorway_link"):
        return 1
    return 0


def _apply_oneway(kmh: float, ow: int) -> tuple[float, float]:
    if ow == 1:
        return kmh, 0.0
    if ow == -1:
        return 0.0, kmh
    return kmh, kmh


def walk(tags: dict) -> tuple[float, float]:
    hw = tags.get("highway")
    acc = _access(tags, "access", "foot")
    if hw in ("motorway", "motorway_link", "trunk", "trunk_link"):
        if tags.get("foot") not in ("yes", "designated", "permissive"):
            return 0.0, 0.0
    elif hw not in C.WALK_HIGHWAYS:
        return 0.0, 0.0
    if acc is False or tags.get("area") == "yes" and hw not in ("pedestrian", "footway", "platform"):
        return 0.0, 0.0
    kmh = C.WALK_STEPS_KMH if hw == "steps" else C.WALK_KMH
    ow = 0
    if tags.get("oneway:foot") in ("yes", "1"):
        ow = 1
    return _apply_oneway(kmh, ow)


def bike(tags: dict) -> tuple[float, float]:
    hw = tags.get("highway")
    allowed = _access(tags, "access", "vehicle", "bicycle")  # None = nespecifikováno
    can_walk = walk(tags)[0] > 0
    if hw in ("motorway", "motorway_link", "trunk", "trunk_link"):
        if allowed is not True:
            return 0.0, 0.0
        kmh = 16.0
    elif hw == "steps":
        return (C.BIKE_CARRY_KMH, C.BIKE_CARRY_KMH) if can_walk else (0.0, 0.0)
    elif hw in ("footway", "pedestrian", "platform", "corridor"):
        # v ČR se po chodníku nejezdí, pokud to značka nepovolí - kolo se vede
        if allowed is True:
            kmh = 12.0 if hw == "pedestrian" else 14.0
        elif can_walk:
            kmh = C.BIKE_PUSH_KMH
        else:
            return 0.0, 0.0
    elif hw in C.BIKE_KMH:
        if allowed is False:
            if not can_walk:
                return 0.0, 0.0
            kmh = C.BIKE_PUSH_KMH
        else:
            kmh = float(C.BIKE_KMH[hw])
            if tags.get("surface", "") in _ROUGH:
                kmh = min(kmh, 12.0)
    else:
        return 0.0, 0.0
    if tags.get("area") == "yes" and hw not in ("pedestrian", "footway"):
        return 0.0, 0.0
    ow = 0 if kmh <= C.BIKE_PUSH_KMH else _oneway(tags, "oneway:bicycle")
    if ow and str(tags.get("cycleway", "")).startswith("opposite"):
        ow = 0
    return _apply_oneway(kmh, ow)


_ROUGH = {"gravel", "fine_gravel", "compacted", "dirt", "ground", "grass", "unpaved",
          "sett", "cobblestone", "unhewn_cobblestone", "mud", "sand", "pebblestone"}


def _car_factor(v: float) -> float:
    for limit, f in C.CAR_SPEED_FACTOR:
        if v <= limit:
            return f
    return C.CAR_SPEED_FACTOR[-1][1]


def car(tags: dict) -> tuple[float, float]:
    hw = tags.get("highway")
    if hw not in C.CAR_DEFAULT_MAXSPEED:
        return 0.0, 0.0
    if tags.get("area") == "yes":
        return 0.0, 0.0
    acc = _access(tags, "access", "vehicle", "motor_vehicle", "motorcar")
    if acc is False:
        return 0.0, 0.0
    if hw == "service" and tags.get("service") in ("emergency_access",):
        return 0.0, 0.0
    default = float(C.CAR_DEFAULT_MAXSPEED[hw])
    fwd = parse_maxspeed(tags.get("maxspeed:forward")) or parse_maxspeed(tags.get("maxspeed"))
    bwd = parse_maxspeed(tags.get("maxspeed:backward")) or parse_maxspeed(tags.get("maxspeed"))
    fwd = min(fwd or default, 130.0)
    bwd = min(bwd or default, 130.0)
    if hw == "service" and tags.get("service") in ("parking_aisle", "drive-through"):
        fwd = bwd = min(fwd, 10.0)
    elif hw == "service":
        fwd, bwd = min(fwd, 20.0), min(bwd, 20.0)
    fwd *= _car_factor(fwd)
    bwd *= _car_factor(bwd)
    ow = _oneway(tags)
    if ow == 1:
        bwd = 0.0
    elif ow == -1:
        fwd = 0.0
    return fwd, bwd


PROFILES = {"walk": walk, "bike": bike, "car": car}

# tagy, které profily čtou - jen ty se z OSM kopírují do Pythonu
TAG_KEYS = (
    "highway", "access", "foot", "bicycle", "vehicle", "motor_vehicle", "motorcar",
    "oneway", "oneway:bicycle", "oneway:foot", "junction", "maxspeed",
    "maxspeed:forward", "maxspeed:backward", "service", "area", "surface",
    "cycleway", "sidewalk", "bridge", "tunnel", "footway",
)
