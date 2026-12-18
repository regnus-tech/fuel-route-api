"""Orchestrates one request: resolve locations -> route (1 external call, cached) -> stations -> fuel plan."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import numpy as np
from django.conf import settings

from fuelroute.models import FuelStation

from . import places, routing
from .optimizer import plan_fuel, plan_fuel_greedy, stations_near_route


@dataclass
class StationTable:
    lat: np.ndarray
    lon: np.ndarray
    price: np.ndarray
    rows: list[dict]


_table: StationTable | None = None
_lock = threading.Lock()


def station_table() -> StationTable:
    """All stations as numpy arrays, loaded from the DB once per process (~7k rows, a few ms)."""
    global _table
    if _table is None:
        with _lock:
            if _table is None:
                rows = list(FuelStation.objects.values(
                    "opis_id", "name", "address", "city", "state", "price", "latitude", "longitude"))
                _table = StationTable(
                    lat=np.array([r["latitude"] for r in rows], float),
                    lon=np.array([r["longitude"] for r in rows], float),
                    price=np.array([float(r["price"]) for r in rows], float),
                    rows=rows,
                )
    return _table


def reset_station_table() -> None:
    global _table
    _table = None


def plan_trip(start_text: str, finish_text: str, stop_penalty: float | None = None) -> dict:
    t0 = time.perf_counter()
    calls: dict[str, int] = {"routing": 0, "geocoding": 0}

    start = places.resolve(start_text, calls)
    finish = places.resolve(finish_text, calls)
    route, cached = routing.get_route(start, finish, calls)

    route_latlon = route.coordinates
    table = station_table()
    near = stations_near_route(route_latlon, table.lat, table.lon,
                               settings.MAX_STATION_OFFSET_MILES, route.distance_miles)
    if stop_penalty is None:
        stop_penalty = settings.STOP_PENALTY_DOLLARS
    common = dict(
        miles=near.mile,
        prices=table.price[near.index],
        trip_miles=route.distance_miles,
        range_miles=settings.VEHICLE_RANGE_MILES,
        mpg=settings.VEHICLE_MPG,
        start_window_miles=settings.START_WINDOW_MILES,
    )
    plan = plan_fuel(**common, stop_penalty=stop_penalty)
    cheapest = plan_fuel_greedy(**common)   # pure minimum fuel cost, for comparison

    stops = []
    for n, stop in enumerate(plan.stops, 1):
        k = int(near.index[stop.station])
        row = table.rows[k]
        stops.append({
            "stop_number": n,
            "opis_id": row["opis_id"],
            "name": row["name"],
            "address": row["address"],
            "city": row["city"],
            "state": row["state"],
            "lat": round(row["latitude"], 6),
            "lon": round(row["longitude"], 6),
            "route_mile": round(stop.mile, 1),
            "distance_from_route_miles": round(float(near.offset[stop.station]), 1),
            "price_per_gallon": round(stop.price, 3),
            "gallons": round(stop.gallons, 2),
            "cost": round(stop.cost, 2),
        })

    total_gallons = plan.total_gallons
    corridor_avg = float(table.price[near.index].mean())
    return {
        "start": start.as_dict(),
        "finish": finish.as_dict(),
        "route": {
            "distance_miles": round(route.distance_miles, 1),
            "duration_hours": round(route.duration_seconds / 3600, 2),
            "polyline6": route.polyline6,
        },
        "fuel": {
            "vehicle": {
                "range_miles": settings.VEHICLE_RANGE_MILES,
                "mpg": settings.VEHICLE_MPG,
                "tank_gallons": settings.VEHICLE_RANGE_MILES / settings.VEHICLE_MPG,
            },
            "number_of_stops": len(stops),
            "stops": stops,
            "total_gallons": round(total_gallons, 2),
            "total_cost": round(plan.total_cost, 2),
            "average_price_paid": round(plan.total_cost / total_gallons, 3) if total_gallons else None,
            "stations_along_route": int(near.index.size),
            "average_price_along_route": round(corridor_avg, 3),
            "savings_vs_route_average": round(total_gallons * corridor_avg - plan.total_cost, 2),
        },
        "optimization": {
            "objective": "minimise fuel cost + stop_penalty per stop after the first",
            "stop_penalty": stop_penalty,
            "pure_minimum_fuel_cost": round(cheapest.total_cost, 2),
            "pure_minimum_stops": len(cheapest.stops),
        },
        "_route_latlon": route_latlon,  # internal: used by the map/GeoJSON renderers, stripped from JSON
        "meta": {
            "external_api_calls": calls,
            "route_from_cache": cached,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        },
    }
