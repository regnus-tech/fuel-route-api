"""One-time, offline data preparation. Its outputs are committed, so reviewers never need to run it.

1. data/us_places.csv   compact US place index (from the US Census 2023 Gazetteer, public domain)
2. data/stations.csv    fuel stations deduplicated by OPIS id and geocoded to city level

City-level geocoding: the price list gives only highway-exit addresses ("I-44, EXIT 283 & US-69"),
which no free geocoder resolves reliably. Every station is placed at its city's Census
coordinates, and cities the Census places file lacks (mostly New England towns and unincorporated
communities) come from Nominatim at <= 1 request/second, cached in data/nominatim_cache.json.
"""
from __future__ import annotations

import csv
import io
import json
import statistics
import time
import zipfile
from collections import defaultdict

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

from fuelroute.services.places import US_STATES, normalize, nominatim_search

GAZETTEER_URL = "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2023_Gazetteer/2023_Gaz_place_national.zip"


class Command(BaseCommand):
    help = "Build data/us_places.csv and data/stations.csv from the raw inputs."

    def add_arguments(self, parser):
        parser.add_argument("--fuel-csv", default=str(settings.DATA_DIR / "fuel_prices.csv"))
        parser.add_argument("--no-nominatim", action="store_true", help="Drop stations the Census index cannot place.")

    def handle(self, *args, **opts):
        data = settings.DATA_DIR
        places = self.build_place_index(data)
        self.stdout.write(f"us_places.csv: {len(places):,} places")

        stations = self.read_stations(opts["fuel_csv"])
        self.stdout.write(f"price list: {len(stations):,} unique US stations")

        coords = {}
        missing = set()
        for (city, state) in {(s["city"], s["state"]) for s in stations}:
            hit = places.get((normalize(city), state))
            if hit:
                coords[(city, state)] = (hit[0], hit[1], "census_place")
            else:
                missing.add((city, state))
        self.stdout.write(f"cities placed from Census: {len(coords):,}; missing: {len(missing):,}")

        if missing and not opts["no_nominatim"]:
            coords.update(self.geocode_missing(sorted(missing), data / "nominatim_cache.json"))

        written = dropped = 0
        with open(data / "stations.csv", "w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["opis_id", "name", "address", "city", "state", "rack_id", "price", "lat", "lon", "geocode_source"])
            for s in stations:
                c = coords.get((s["city"], s["state"]))
                if c is None:
                    dropped += 1
                    continue
                writer.writerow([s["opis_id"], s["name"], s["address"], s["city"], s["state"], s["rack_id"],
                                 f"{s['price']:.4f}", f"{c[0]:.6f}", f"{c[1]:.6f}", c[2]])
                written += 1
        self.stdout.write(self.style.SUCCESS(f"stations.csv: {written:,} geocoded stations ({dropped} dropped)"))

    # ------------------------------------------------------------------ helpers
    def build_place_index(self, data) -> dict:
        raw = data / "raw" / "2023_Gaz_place_national.txt"
        if not raw.exists():
            self.stdout.write("downloading Census Gazetteer…")
            response = requests.get(GAZETTEER_URL, timeout=60, headers={"User-Agent": settings.HTTP_USER_AGENT})
            response.raise_for_status()
            raw.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
                raw.write_bytes(zf.read("2023_Gaz_place_national.txt"))

        index: dict[tuple[str, str], tuple] = {}
        with open(raw, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                row = {k.strip(): (v or "").strip() for k, v in row.items()}
                if row["USPS"] not in US_STATES:
                    continue
                lat, lon, area = float(row["INTPTLAT"]), float(row["INTPTLONG"]), float(row["ALAND_SQMI"])
                full = row["NAME"]
                display = normalize_display(full)
                keys = {normalize(full, census_name=True)}
                # Consolidated cities: "Athens-Clarke County unified government (balance)" -> also "athens".
                if "-" in full and ("balance" in full or "government" in full):
                    keys.add(normalize(full.split("-")[0]))
                for key in keys:
                    current = index.get((key, row["USPS"]))
                    if current is None or area > current[2]:
                        index[(key, row["USPS"])] = (lat, lon, area, display)

        with open(data / "us_places.csv", "w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["key", "name", "state", "lat", "lon", "area_sqmi"])
            for (key, state), (lat, lon, area, display) in sorted(index.items()):
                writer.writerow([key, display, state, lat, lon, area])
        return index

    def read_stations(self, path) -> list[dict]:
        grouped = defaultdict(list)
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                row = {k.strip(): (v or "").strip() for k, v in row.items()}
                if row["State"] in US_STATES:  # the list also contains Canadian provinces
                    grouped[int(row["OPIS Truckstop ID"])].append(row)
        stations = []
        for opis_id, rows in sorted(grouped.items()):
            first = rows[0]
            stations.append({
                "opis_id": opis_id,
                # Duplicate rows repeat the station with different prices; the mean is the
                # conservative representative price (min would overstate savings).
                "price": statistics.fmean(float(r["Retail Price"]) for r in rows),
                "name": first["Truckstop Name"], "address": first["Address"],
                "city": first["City"].title() if first["City"].isupper() else first["City"],
                "state": first["State"], "rack_id": first["Rack ID"] or "",
            })
        return stations

    def geocode_missing(self, missing, cache_path) -> dict:
        cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
        out = {}
        for i, (city, state) in enumerate(missing, 1):
            key = f"{city}|{state}"
            if key not in cache:
                try:
                    hit = nominatim_search(f"{city}, {US_STATES[state]}", state=state)
                except requests.RequestException as exc:
                    self.stderr.write(f"  {city}, {state}: {exc}")
                    hit = None
                cache[key] = hit
                cache_path.write_text(json.dumps(cache, indent=1, sort_keys=True))
                time.sleep(1.1)  # Nominatim usage policy: max 1 request/second
            if cache[key]:
                out[(city, state)] = (cache[key]["lat"], cache[key]["lon"], "nominatim")
            if i % 25 == 0:
                self.stdout.write(f"  nominatim {i}/{len(missing)}")
        self.stdout.write(f"placed via Nominatim: {len(out)}/{len(missing)}")
        return out


def normalize_display(census_name: str) -> str:
    """'Bay City city' -> 'Bay City', 'Abanda CDP' -> 'Abanda'."""
    import re

    name = re.sub(r"\s*\(.*?\)", "", census_name)
    words = name.split()
    while len(words) > 1 and words[-1] in {"city", "town", "village", "borough", "CDP", "municipality", "plantation",
                                           "township", "corporation", "government", "county", "consolidated",
                                           "unified", "metropolitan", "urban", "and"}:
        words.pop()
    return " ".join(words)
