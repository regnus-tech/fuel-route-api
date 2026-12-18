"""Find stations along a route and choose where to buy fuel at minimum total cost.

Pure functions over numpy arrays, with no Django or I/O, so they are fast and unit-testable.

Fuel plan: the fixed-route "gas station problem". The pure minimum-cost answer (plan_fuel_greedy)
often makes many tiny top-ups (1 gallon here, 2 there), which no driver would do. plan_fuel
therefore minimises

    fuel cost + stop_penalty × number of stops

with a dynamic program over (station along the route, fuel in the tank). The tank level is
discretised to 1-mile units (501 levels), and stations are processed in route order in
O(levels) each using prefix minima. With stop_penalty=0 it reproduces the greedy optimum exactly.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .errors import NoFeasibleFuelPlan

EARTH_RADIUS_MILES = 3958.7613
CELL_DEGREES = 0.15      # spatial hash cell for route points; ≥ 6.8 mi wide even at 49°N
DENSIFY_MILES = 0.5      # max spacing of route points used for snapping stations


# --------------------------------------------------------------------------- geometry
def haversine_miles(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * np.arcsin(np.sqrt(a))


def densify(latlon: np.ndarray, total_miles: float | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Insert points so no gap exceeds DENSIFY_MILES; return (points, cumulative miles).

    Cumulative distance is rescaled to the router's road distance when given, so
    station mile markers agree with the reported trip length."""
    seg = haversine_miles(latlon[:-1, 0], latlon[:-1, 1], latlon[1:, 0], latlon[1:, 1])
    pieces = np.maximum(1, np.ceil(seg / DENSIFY_MILES).astype(int))
    starts = np.repeat(latlon[:-1], pieces, axis=0)
    ends = np.repeat(latlon[1:], pieces, axis=0)
    first = np.repeat(np.cumsum(pieces) - pieces, pieces)          # index where each segment's pieces begin
    frac = ((np.arange(pieces.sum()) - first) / np.repeat(pieces, pieces))[:, None]
    points = np.vstack([starts + (ends - starts) * frac, latlon[-1:]])
    step = np.repeat(seg / pieces, pieces)
    cum = np.concatenate([[0.0], np.cumsum(step)])
    if total_miles and cum[-1] > 0:
        cum *= total_miles / cum[-1]
    return points, cum


@dataclass
class StationsOnRoute:
    index: np.ndarray        # row indices into the station arrays
    mile: np.ndarray         # distance along the route where the station is reached
    offset: np.ndarray       # straight-line distance from the route (miles)


def stations_near_route(route_latlon, station_lat, station_lon, max_offset_miles, total_miles=None) -> StationsOnRoute:
    """Snap stations within max_offset_miles of the route to a route-mile marker."""
    points, cum = densify(np.asarray(route_latlon, dtype=float), total_miles)

    # Bounding-box prefilter, then a spatial hash of route points for exact-ish nearest-point search.
    pad_lat = max_offset_miles / 69.0
    pad_lon = max_offset_miles / (69.0 * np.cos(np.radians(min(abs(points[:, 0]).max(), 70))))
    in_box = (
        (station_lat >= points[:, 0].min() - pad_lat) & (station_lat <= points[:, 0].max() + pad_lat)
        & (station_lon >= points[:, 1].min() - pad_lon) & (station_lon <= points[:, 1].max() + pad_lon)
    )
    candidates = np.flatnonzero(in_box)
    if candidates.size == 0:
        return StationsOnRoute(np.array([], int), np.array([]), np.array([]))

    cells = np.floor(points / CELL_DEGREES).astype(np.int64)
    order = np.lexsort((cells[:, 1], cells[:, 0]))
    boundaries = np.flatnonzero(np.any(np.diff(cells[order], axis=0) != 0, axis=1)) + 1
    groups = np.split(order, boundaries)
    grid = {tuple(cells[g[0]]): g for g in groups}   # (cell_y, cell_x) -> route point indices

    keep_idx, keep_mile, keep_off = [], [], []
    for s in candidates:
        cy, cx = int(np.floor(station_lat[s] / CELL_DEGREES)), int(np.floor(station_lon[s] / CELL_DEGREES))
        near = [grid[c] for c in ((cy + dy, cx + dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)) if c in grid]
        if not near:
            continue
        idx = np.concatenate(near)
        d = haversine_miles(station_lat[s], station_lon[s], points[idx, 0], points[idx, 1])
        best = int(np.argmin(d))
        if d[best] <= max_offset_miles:
            keep_idx.append(s)
            keep_mile.append(cum[idx[best]])
            keep_off.append(float(d[best]))
    return StationsOnRoute(np.array(keep_idx, int), np.array(keep_mile), np.array(keep_off))


# --------------------------------------------------------------------------- fuel plan
@dataclass
class Stop:
    station: int          # row index into the station arrays
    mile: float
    price: float
    gallons: float

    @property
    def cost(self) -> float:
        return self.gallons * self.price


@dataclass
class FuelPlan:
    stops: list[Stop] = field(default_factory=list)

    @property
    def total_gallons(self) -> float:
        return sum(s.gallons for s in self.stops)

    @property
    def total_cost(self) -> float:
        return sum(s.cost for s in self.stops)


def plan_fuel_greedy(
    miles: np.ndarray,
    prices: np.ndarray,
    trip_miles: float,
    range_miles: float,
    mpg: float,
    start_window_miles: float,
) -> FuelPlan:
    """Pure minimum fuel cost (no per-stop cost): the classic greedy, kept as the reference
    that plan_fuel(stop_penalty=0) is tested against.

    miles/prices describe stations along the route (station i is reached at miles[i]).
    Returned Stop.station values index into these arrays.

    The vehicle fills up when leaving the origin: at the cheapest station within the
    first `start_window_miles`, or the first station if none is that close. The few
    miles driven to reach it are billed there, so total gallons = trip_miles / mpg exactly.
    """
    miles = np.asarray(miles, float)
    prices = np.asarray(prices, float)
    order = np.lexsort((prices, miles))          # by mile, then cheapest first
    m, p = miles[order], prices[order]
    keep = m <= trip_miles
    order, m, p = order[keep], m[keep], p[keep]
    n = len(m)
    if n == 0:
        raise NoFeasibleFuelPlan("No fuel stations from the price list lie along this route.")

    window = np.flatnonzero(m <= start_window_miles)
    i = int(window[np.argmin(p[window])]) if window.size else 0
    if m[i] > range_miles:
        raise NoFeasibleFuelPlan(f"The first fuel station is {m[i]:.0f} miles from the start, beyond the {range_miles:.0f}-mile range.")

    purchases: dict[int, float] = {i: m[i]}      # miles of fuel bought at each station
    fuel = 0.0                                   # miles of fuel in the tank on arrival at station i

    while True:
        reach = m[i] + range_miles
        ahead = np.arange(i + 1, n)
        ahead = ahead[(m[ahead] <= reach) & (m[ahead] <= trip_miles)]
        cheaper = ahead[p[ahead] < p[i]]

        if cheaper.size:
            j = int(cheaper[0])                  # nearest cheaper station: buy just enough to get there
            need = max(0.0, (m[j] - m[i]) - fuel)
            purchases[i] = purchases.get(i, 0.0) + need
            fuel = fuel + need - (m[j] - m[i])
            i = j
            continue

        if trip_miles - m[i] <= range_miles:     # finish from here, no cheaper option on the way
            need = max(0.0, (trip_miles - m[i]) - fuel)
            purchases[i] = purchases.get(i, 0.0) + need
            break

        if ahead.size == 0:
            raise NoFeasibleFuelPlan(
                f"No fuel station within {range_miles:.0f} miles after mile {m[i]:.0f}; the route cannot be covered."
            )
        purchases[i] = purchases.get(i, 0.0) + (range_miles - fuel)   # fill the tank
        j = int(ahead[np.lexsort((-m[ahead], p[ahead]))[0]])          # cheapest in range, farthest on ties
        fuel = range_miles - (m[j] - m[i])
        i = j

    stops = [
        Stop(station=int(order[k]), mile=float(m[k]), price=float(p[k]), gallons=bought / mpg)
        for k, bought in sorted(purchases.items(), key=lambda kv: m[kv[0]])
        if bought > 1e-9
    ]
    return FuelPlan(stops)


def _start_index(m: np.ndarray, p: np.ndarray, range_miles: float, start_window_miles: float) -> int:
    window = np.flatnonzero(m <= start_window_miles)
    i = int(window[np.argmin(p[window])]) if window.size else 0
    if m[i] > range_miles:
        raise NoFeasibleFuelPlan(
            f"The first fuel station is {m[i]:.0f} miles from the start, beyond the {range_miles:.0f}-mile range.")
    return i


def plan_fuel(
    miles: np.ndarray,
    prices: np.ndarray,
    trip_miles: float,
    range_miles: float,
    mpg: float,
    start_window_miles: float,
    stop_penalty: float = 0.0,
    unit_miles: float = 1.0,
) -> FuelPlan:
    """Purchases minimising fuel cost + stop_penalty per stop, for a trip that starts empty.

    miles/prices describe stations along the route (station i is reached at miles[i]); the
    returned Stop.station values index into these arrays.

    Start rule (same as the greedy): fill up when leaving the origin at the cheapest station in
    the first `start_window_miles`. The drive from the origin to it is billed there, so total
    gallons = trip_miles / mpg.
    """
    miles = np.asarray(miles, float)
    prices = np.asarray(prices, float)
    order = np.lexsort((prices, miles))
    m, p = miles[order], prices[order]
    keep = m <= trip_miles
    order, m, p = order[keep], m[keep], p[keep]
    if len(m) == 0:
        raise NoFeasibleFuelPlan("No fuel stations from the price list lie along this route.")

    s0 = _start_index(m, p, range_miles, start_window_miles)
    # Chain: the start station, then later stations. Several stations at one route position:
    # keep the cheapest (it dominates; buying at two of them only adds a stop).
    pos = np.round(m / unit_miles).astype(int)
    chain = [s0]
    for k in range(s0 + 1, len(m)):
        if pos[k] == pos[chain[-1]]:
            continue  # sorted by (mile, price): the first at a position is the cheapest
        chain.append(k)
    chain = np.array(chain)

    levels = int(round(range_miles / unit_miles))          # tank capacity in units
    finish = int(round(trip_miles / unit_miles))
    gaps = np.diff(np.append(pos[chain], finish))           # units driven after each chain station
    if (gaps > levels).any():
        at = m[chain][np.argmax(gaps > levels)]
        raise NoFeasibleFuelPlan(
            f"No fuel station within {range_miles:.0f} miles after mile {at:.0f}; the route cannot be covered.")

    INF = np.inf
    f = np.arange(levels + 1)
    best = np.full(levels + 1, INF)
    best[0] = 0.0                                            # arrive at the start station empty
    source = np.empty((len(chain), levels + 1), dtype=np.int32)   # level before buying; -1 = no purchase
    afters = []
    for n, k in enumerate(chain):
        unit_cost = p[k] * unit_miles / mpg
        g = best - f * unit_cost
        run_min = np.minimum.accumulate(g)
        run_arg = np.maximum.accumulate(np.where(g <= run_min, f, 0))
        # buy to reach level f' from some level f < f' (exclusive prefix)
        prev_min = np.concatenate(([INF], run_min[:-1]))
        prev_arg = np.concatenate(([0], run_arg[:-1]))
        penalty = 0.0 if n == 0 else stop_penalty            # the start fill-up is not optional
        buy = prev_min + f * unit_cost + penalty
        take = buy < best
        after = np.where(take, buy, best)
        source[n] = np.where(take, prev_arg, -1)
        afters.append(after)
        need = gaps[n]
        best = np.full(levels + 1, INF)
        best[: levels + 1 - need] = after[need:]

    # Reconstruct: arrive at the finish with the cheapest leftover (normally 0).
    level = int(np.argmin(best))
    if not np.isfinite(best[level]):
        raise NoFeasibleFuelPlan("The route cannot be covered within the vehicle range.")
    bought_units: dict[int, int] = {}
    for n in range(len(chain) - 1, -1, -1):
        level += gaps[n]                                    # level after buying at chain[n]
        src = int(source[n, level])
        if src >= 0:
            bought_units[n] = level - src
            level = src

    bought_units.setdefault(0, 0)                           # the origin leg is always billed at the start station
    stops = []
    for n, units in sorted(bought_units.items()):
        k = int(chain[n])
        miles_bought = units * unit_miles + (m[k] if n == 0 else 0.0)   # origin leg billed at the first stop
        if miles_bought > 1e-9:
            stops.append(Stop(station=int(order[k]), mile=float(m[k]), price=float(p[k]), gallons=miles_bought / mpg))
    if stops:
        # Absorb position rounding so total gallons equal trip_miles / mpg exactly.
        residual = trip_miles / mpg - sum(s.gallons for s in stops)
        stops[-1].gallons += residual
    return FuelPlan(stops)
