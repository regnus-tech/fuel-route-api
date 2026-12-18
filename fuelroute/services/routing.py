"""Driving route from the public OSRM server: exactly one HTTP call per new route, then cached."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import requests
from django.conf import settings
from django.core.cache import cache

from .errors import RouteNotFound, RoutingUnavailable
from .places import Location

METERS_PER_MILE = 1609.344
_session = requests.Session()
_session.headers["User-Agent"] = settings.HTTP_USER_AGENT


@dataclass(frozen=True)
class Route:
    distance_miles: float
    duration_seconds: float
    polyline6: str  # encoded polyline, precision 1e6 (compact; decoded locally)

    @property
    def coordinates(self) -> np.ndarray:
        """(n, 2) array of (lat, lon) decoded from the polyline."""
        return decode_polyline(self.polyline6, precision=6)


def get_route(start: Location, finish: Location, counter: dict | None = None) -> tuple[Route, bool]:
    """Returns (route, served_from_cache)."""
    key = f"route:{start.lat:.5f},{start.lon:.5f}:{finish.lat:.5f},{finish.lon:.5f}"
    if (cached := cache.get(key)) is not None:
        return Route(**cached), True

    if counter is not None:
        counter["routing"] = counter.get("routing", 0) + 1
    url = f"{settings.OSRM_BASE_URL}/route/v1/driving/{start.lon:.6f},{start.lat:.6f};{finish.lon:.6f},{finish.lat:.6f}"
    try:
        response = _session.get(
            url,
            params={"overview": "full", "geometries": "polyline6", "steps": "false", "alternatives": "false"},
            timeout=settings.HTTP_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise RoutingUnavailable(f"Routing service unavailable ({exc.__class__.__name__}).") from exc

    try:
        payload = response.json()
    except ValueError:
        payload = {}
    code = payload.get("code")
    if code in {"NoRoute", "NoSegment"}:
        raise RouteNotFound("No drivable route was found between these locations.")
    if response.status_code != 200 or code != "Ok" or not payload.get("routes"):
        raise RoutingUnavailable(f"Routing service error (HTTP {response.status_code}, code {code}).")

    best = payload["routes"][0]
    route = Route(
        distance_miles=best["distance"] / METERS_PER_MILE,
        duration_seconds=best["duration"],
        polyline6=best["geometry"],
    )
    cache.set(key, route.__dict__, timeout=settings.ROUTE_CACHE_SECONDS)
    return route, False


def decode_polyline(encoded: str, precision: int = 6) -> np.ndarray:
    """Google encoded-polyline algorithm -> array of shape (n, 2) holding (lat, lon), vectorised with numpy.

    A cross-country route is ~150k characters; a per-character Python loop takes ~50 ms,
    this takes ~2 ms."""
    if not encoded:
        return np.empty((0, 2))
    chunks = np.frombuffer(encoded.encode("ascii"), dtype=np.uint8).astype(np.int64) - 63
    is_last = chunks < 0x20                                   # final 5-bit chunk of each varint
    ends = np.flatnonzero(is_last)
    starts = np.concatenate(([0], ends[:-1] + 1))
    position = np.arange(chunks.size) - np.repeat(starts, ends - starts + 1)
    values = np.add.reduceat((chunks & 0x1F) << (5 * position), starts)
    values = np.where(values & 1, ~(values >> 1), values >> 1)  # zig-zag decode
    return np.cumsum(values.reshape(-1, 2), axis=0) / 10 ** precision
