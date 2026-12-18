# Fuel Route API

A Django 6.1 + DRF API that takes a start and finish anywhere in the USA and returns:

- the driving route (distance, duration, geometry, and a link to an interactive map)
- the **cheapest set of fuel stops** along it, for a vehicle with a **500-mile range** at **10 mpg**
- the **total money spent on fuel**

Each request makes **at most one** external routing call (OSRM). Repeat routes are served from cache and make
none. City-style inputs are geocoded locally, with no external call. An uncached request takes about 0.2–1.5 s,
almost all of it the OSRM round trip. Planning takes 10–30 ms, so a cached route returns in about 15–40 ms.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py load_stations        # loads the ~6.7k geocoded stations from data/stations.csv
python manage.py runserver
```

Open http://127.0.0.1:8000/ for the map UI, or call the API:

```bash
curl "http://127.0.0.1:8000/api/v1/route/?start=New%20York,%20NY&finish=Los%20Angeles,%20CA"
```

Postman: import `postman/fuel_route_api.postman_collection.json`. Each route request has test assertions,
and its **Visualize** tab draws the route and stops on a map.

Tests: `python manage.py test` (no network needed; OSRM is mocked).

## API

| Method | Path | Purpose |
|---|---|---|
| GET / POST | `/api/v1/route/` | Fuel plan (JSON). Params: `start`, `finish`; optional `geometry` = `polyline6` (default) · `geojson` · `none`, and `stop_penalty` (see below) |
| GET | `/api/v1/route/geojson/` | Route + stops as a GeoJSON FeatureCollection (e.g. for geojson.io) |
| GET | `/api/v1/route/map/` | Interactive Leaflet map of the plan (the "map of the route") |
| GET | `/api/v1/health/` | Liveness + number of stations loaded |

`start` / `finish` accept `City, ST`, `City, State`, a street address or landmark, or `lat,lon`.

Example: `GET /api/v1/route/?start=Dallas, TX&finish=Chicago, IL` (real output, trimmed):

```json
{
  "start":  {"label": "Dallas, TX",  "lat": 32.793333, "lon": -96.766513, "resolved_by": "local_index"},
  "finish": {"label": "Chicago, IL", "lat": 41.837045, "lon": -87.684939, "resolved_by": "local_index"},
  "route":  {"distance_miles": 963.2, "duration_hours": 17.12, "polyline6": "aipp}@`|cqwDaFuGc@eDfBmE…"},
  "fuel": {
    "vehicle": {"range_miles": 500, "mpg": 10, "tank_gallons": 50.0},
    "number_of_stops": 2,
    "stops": [
      {"stop_number": 1, "opis_id": 72773, "name": "RaceTrac #2626", "address": "I-20 Exit 472",
       "city": "Dallas", "state": "TX", "lat": 32.793333, "lon": -96.766513, "route_mile": 0.0,
       "distance_from_route_miles": 0.0, "price_per_gallon": 2.864, "gallons": 50.0, "cost": 143.2},
      {"stop_number": 2, "opis_id": 64617, "name": "SHELL", "address": "I-55, EXIT 48",
       "city": "Osceola", "state": "AR", "lat": 35.694195, "lon": -89.993421, "route_mile": 486.0,
       "distance_from_route_miles": 2.9, "price_per_gallon": 2.999, "gallons": 46.32, "cost": 138.92}
    ],
    "total_gallons": 96.32,
    "total_cost": 282.12,
    "average_price_paid": 2.929,
    "stations_along_route": 164,
    "average_price_along_route": 3.294,
    "savings_vs_route_average": 35.14
  },
  "optimization": {"objective": "minimise fuel cost + stop_penalty per stop after the first",
                   "stop_penalty": 10.0, "pure_minimum_fuel_cost": 275.35, "pure_minimum_stops": 5},
  "meta": {"external_api_calls": {"routing": 0, "geocoding": 0}, "route_from_cache": true, "elapsed_ms": 12.8},
  "map_url": "http://127.0.0.1:8000/api/v1/route/map/?start=Dallas%2C+TX&finish=Chicago%2C+IL",
  "geojson_url": "http://127.0.0.1:8000/api/v1/route/geojson/?start=Dallas%2C+TX&finish=Chicago%2C+IL"
}
```

Errors return `{"error": {"code", "message"}}`, using these status codes:
- 400: invalid input
- 422: location outside the USA or not found, no drivable route, or no feasible fuel plan
- 503: the routing service is down

## How it works

```
request ─► places.resolve()          start/finish → lat/lon     local US place index (0 calls), Nominatim fallback (cached)
        ─► routing.get_route()       one OSRM call              cached 24 h by coordinates
        ─► optimizer.stations_near_route()                      stations ≤ 5 mi from the route, snapped to a route-mile
        ─► optimizer.plan_fuel()     minimum-cost purchases     greedy, provably optimal for this problem
```

**Fuel optimizer** (`fuelroute/services/optimizer.py`). This is the fixed-route "gas station problem".

- **Pure lowest cost.** A classic greedy finds it: at each stop, if a cheaper station is within 500 miles, buy
  just enough to reach it; otherwise fill up and drive to the cheapest station in range. That answer is
  mathematically optimal, but it makes silly plans, e.g. 17 stops for New York → Los Angeles, several of them
  buying 1–2 gallons.
- **What the API returns.** It minimises **fuel cost + `stop_penalty` × extra stops**, using a dynamic program
  over (station, fuel in tank). The tank level is discretised to 1-mile units, and each station takes O(levels)
  thanks to prefix minima, so a whole plan takes a few milliseconds. The default `stop_penalty` is $10 (about 20
  minutes of a driver's time). With it, NY → LA takes **7 stops for $874.33**, versus 17 stops for the $861.34
  theoretical minimum.
- **Choosing the trade-off.** Pass `stop_penalty=0` to get the pure lowest fuel cost. Each response also
  reports that minimum in `optimization`, so the difference is visible.
- **Tests.** The DP is checked against an exact brute-force solver on random routes, both with a stop penalty and
  without one. With a $0 penalty it also matches the greedy.

**Assumptions** (all can be changed in `config/settings.py`):
- The vehicle starts empty and fills up when leaving the origin, at the cheapest station within the first 25
  route-miles. The total cost therefore covers fuel for the whole trip: total gallons = miles ÷ 10.
- A station counts as "on the route" if it is within 5 miles of the route geometry. The detour itself isn't charged.
- Each station's price is the mean of its rows in the price list. The list repeats many stations with different
  prices, and the mean is conservative.
- Canadian stations in the list are excluded (the task is USA-only).

**Station geocoding** (`python manage.py prepare_data`, already run, output committed). The price list has no
coordinates, and its addresses are highway exits ("I-44, EXIT 283 & US-69") that free geocoders handle poorly.
Each station is therefore placed at its city's coordinates:
- 93% come from the US Census 2023 Gazetteer (public domain). That file also feeds the local start/finish index.
- The rest are mostly New England towns and unincorporated places. They come from Nominatim, queried once at 1
  request per second, with the results cached in `data/nominatim_cache.json`.

City-level coordinates are the reason for the 5-mile route tolerance.

**Speed**:
- Stations are held in memory as numpy arrays.
- Route points are densified to 0.5-mile spacing and spatially hashed, so snapping a station is a lookup over
  nearby cells rather than a scan of the whole route.
- OSRM returns a compact `polyline6` that is decoded locally.
- Routes and geocodes are cached in a file-based Django cache, so they survive restarts.

## External services

Both are free and need no API key:
- [OSRM public server](https://router.project-osrm.org) for routing. It's a demo server, so for production
  set `OSRM_BASE_URL` to a self-hosted OSRM.
- [Nominatim](https://nominatim.openstreetmap.org) as the geocoding fallback, used only for inputs the local
  index can't resolve.

The map page loads OpenStreetMap tiles and Leaflet in the browser.

## Layout

```
config/                     Django settings and URLs
fuelroute/
  models.py                 FuelStation
  views.py                  route / geojson / map / health endpoints
  services/places.py        location parsing + local index + Nominatim fallback
  services/routing.py       OSRM client (1 call, cached) + polyline decoder
  services/optimizer.py     station snapping + fuel optimizer (DP with stop penalty; greedy reference)
  services/planner.py       ties a request together, builds the response
  management/commands/      prepare_data (one-time geocoding), load_stations
  templates/fuelroute/map.html
  tests/                    optimizer (incl. exact-DP check) and API tests
data/                       fuel_prices.csv (given), stations.csv, us_places.csv, nominatim_cache.json
postman/                    Postman collection with map visualizer
```
