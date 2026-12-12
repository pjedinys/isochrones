"""Sklon úseků z výškopisu a jeho vliv na rychlost chůze a jízdy na kole.

Chůze: Toblerova funkce v = 6*exp(-3,5*|s + 0,05|) km/h normovaná na rovinnou rychlost
profilu (nejrychlejší je mírný sestup -5 %, do kopce i prudce z kopce pomaleji).

Kolo: výkonový model - jezdec drží na rovině výkon odpovídající rychlosti profilu,
do kopce přidá (nejméně CLIMB_W), z kopce nešlape a brzdí na rozumnou rychlost;
na prudkém stoupání kolo tlačí (V_PUSH). Kolo vedené (<= 5 km/h) = chodec.

Šum výškopisu na krátkých úsecích tlumí vyhlazení výšek podél cesty (+-SMOOTH_M);
mosty a tunely dostanou rovnoměrný sklon mezi koncovými body (DMR je terén pod mostem).
"""
from __future__ import annotations

import numpy as np
from numba import njit

SMOOTH_M = 10.0
MAX_SLOPE = 0.35

# kolo: hmotnost jezdce s kolem, valivý odpor, aerodynamika, výkon do kopce
BIKE_MASS = 90.0
CRR = 0.007
CDA = 0.5
RHO = 1.2
CLIMB_W = 120.0
V_PUSH = 4.0 / 3.6
G = 9.81

WAY_FLAT = 1    # most / tunel
WAY_STEPS = 2   # schody: vlastní pevná rychlost


@njit(cache=True)
def smooth_ref_heights(h_node_of_ref, seglen, way_ptr, wflag, window):
    """Výška pro každý odkaz cesty: klouzavý průměr v okně +-window metrů podél cesty;
    u mostů a tunelů lineárně mezi prvním a posledním uzlem. NaN zůstává NaN."""
    n = h_node_of_ref.shape[0]
    out = np.empty(n, np.float32)
    dist = np.empty(n, np.float64)
    for w in range(way_ptr.shape[0] - 1):
        a, b = way_ptr[w], way_ptr[w + 1]
        dist[a] = 0.0
        for i in range(a + 1, b):
            dist[i] = dist[i - 1] + seglen[i - 1]
        if wflag[w] & 1:
            ha, hb, L = h_node_of_ref[a], h_node_of_ref[b - 1], dist[b - 1]
            for i in range(a, b):
                out[i] = ha + (hb - ha) * (dist[i] / L if L > 0 else 0.0)
            continue
        lo = a
        for i in range(a, b):
            while dist[i] - dist[lo] > window:
                lo += 1
            s = 0.0
            c = 0
            k = lo
            while k < b and dist[k] - dist[i] <= window:
                hk = h_node_of_ref[k]
                if hk == hk:   # není NaN
                    s += hk
                    c += 1
                k += 1
            out[i] = s / c if c else np.nan
    return out


def walk_factor(s):
    """Toblerův poměr rychlosti ve sklonu s (stoupání ve směru chůze kladné) k rovině."""
    return np.exp(-3.5 * (np.abs(s + 0.05) - 0.05)).astype(np.float32)


def bike_speed(v0_kmh, s, iters=30):
    """Rychlost kola (km/h) ve sklonu s pro rovinnou rychlost v0 (pole stejného tvaru)."""
    v0_kmh = np.asarray(v0_kmh, np.float64)
    s = np.asarray(s, np.float64)
    out = v0_kmh.copy()
    ride = v0_kmh > 5.0          # vedené / nesené kolo se řeší jinde
    if not ride.any():
        return out.astype(np.float32)
    v0 = v0_kmh[ride] / 3.6
    sl = s[ride]
    k = 0.5 * RHO * CDA
    p_flat = (BIKE_MASS * G * CRR + k * v0 ** 2) * v0
    p = np.where(sl > 0, np.maximum(p_flat, CLIMB_W), p_flat)
    th = np.arctan(sl)
    a = BIKE_MASS * G * (np.sin(th) + CRR * np.cos(th))
    # Newton na k v^3 + a v - p = 0 zprava (funkce je tam konvexní a rostoucí)
    v = np.cbrt(p / k) + np.sqrt(np.maximum(-a, 0) / k) + 1.0
    for _ in range(iters):
        f = k * v ** 3 + a * v - p
        v = v - f / (3 * k * v ** 2 + a)
    cap = np.where(v0 >= 14 / 3.6, 28 / 3.6, 18 / 3.6)          # z kopce se brzdí (město, cesty)
    v = np.minimum(v, np.maximum(cap, v0))
    v = np.where(sl > 0, np.minimum(v, v0), v)                   # do kopce nikdy rychleji než po rovině
    v = np.maximum(v, V_PUSH)                                    # strmě do kopce: tlačit
    out[ride] = v * 3.6
    return out.astype(np.float32)


def apply(mode, fwd_kmh, bwd_kmh, slope, wflag_seg):
    """Rychlosti tam/zpět (km/h) upravené podle sklonu úseku (kladný = stoupá ve směru tam)."""
    s = np.clip(np.nan_to_num(slope, nan=0.0), -MAX_SLOPE, MAX_SLOPE).astype(np.float32)
    s = np.where(wflag_seg & WAY_STEPS, 0.0, s).astype(np.float32)
    if mode == "walk":
        return fwd_kmh * walk_factor(s), bwd_kmh * walk_factor(-s)
    if mode == "bike":
        pushed_f, pushed_b = (fwd_kmh > 0) & (fwd_kmh <= 5.0), (bwd_kmh > 0) & (bwd_kmh <= 5.0)
        f = np.where(pushed_f, fwd_kmh * walk_factor(s), bike_speed(fwd_kmh, s))
        b = np.where(pushed_b, bwd_kmh * walk_factor(-s), bike_speed(bwd_kmh, -s))
        return np.where(fwd_kmh > 0, f, 0).astype(np.float32), np.where(bwd_kmh > 0, b, 0).astype(np.float32)
    return fwd_kmh, bwd_kmh
