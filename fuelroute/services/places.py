"""Resolve free-text US locations to coordinates.

Request-time lookups hit a local index of ~32k US Census places first, so a
typical "City, ST" input costs zero external calls. Only inputs the index
cannot resolve (street addresses, landmarks) fall back to Nominatim, and those
results are cached.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from functools import lru_cache

import requests
from django.conf import settings
from django.core.cache import cache

from .errors import LocationNotFound

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
STATE_BY_NAME = {name.lower(): code for code, name in US_STATES.items()}

# Census place names carry a legal/statistical suffix: "Bay City city", "Abanda CDP".
_GAZ_SUFFIX = re.compile(
    r"\s+(city and borough|consolidated government|metropolitan government|unified government|"
    r"urban county|metro township|city|town|village|borough|cdp|municipality|plantation|township|"
    r"corporation)$"
)
_LATLON = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")

# Contiguous US + Alaska + Hawaii, generous box.
US_BOUNDS = {"lat": (18.0, 72.0), "lon": (-180.0, -65.0)}


@dataclass(frozen=True)
class Location:
    lat: float
    lon: float
    label: str
    source: str  # "coordinates" | "local_index" | "nominatim"

    def as_dict(self) -> dict:
        return {"label": self.label, "lat": round(self.lat, 6), "lon": round(self.lon, 6), "resolved_by": self.source}


def normalize(name: str, census_name: bool = False) -> str:
    s = name.lower().strip()
    s = re.sub(r"\(.*?\)", "", s).strip()
    if census_name:
        s = _GAZ_SUFFIX.sub("", s)
    s = re.sub(r"\bst\.?(?=\s)", "saint", s)
    s = re.sub(r"\bft\.?(?=\s)", "fort", s)
    s = re.sub(r"\bmt\.?(?=\s)", "mount", s)
    s = re.sub(r"[^a-z0-9 ]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def in_us_bounds(lat: float, lon: float) -> bool:
    return US_BOUNDS["lat"][0] <= lat <= US_BOUNDS["lat"][1] and US_BOUNDS["lon"][0] <= lon <= US_BOUNDS["lon"][1]


@lru_cache(maxsize=1)
def place_index() -> tuple[dict, dict]:
    """(name, state) -> place, and name -> largest place with that name (for inputs without a state)."""
    by_name_state: dict[tuple[str, str], dict] = {}
    by_name: dict[str, dict] = {}
    with open(settings.DATA_DIR / "us_places.csv", newline="") as fh:
        for row in csv.DictReader(fh):
            place = {"name": row["name"], "state": row["state"], "lat": float(row["lat"]),
                     "lon": float(row["lon"]), "area": float(row["area_sqmi"])}
            key = row["key"]
            by_name_state.setdefault((key, row["state"]), place)
            best = by_name.get(key)
            if best is None or place["area"] > best["area"]:
                by_name[key] = place
    return by_name_state, by_name


def _split_state(text: str) -> tuple[str, str | None]:
    """'Dallas, TX' / 'Dallas, Texas' / 'Dallas TX' -> ('Dallas', 'TX')."""
    text = re.sub(r",?\s*(usa|us|united states)$", "", text.strip(), flags=re.I)
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if len(parts) >= 2:
        state = parts[-1]
        code = state.upper() if state.upper() in US_STATES else STATE_BY_NAME.get(state.lower())
        if code:
            return ", ".join(parts[:-1]), code
    match = re.match(r"^(.*\S)\s+([A-Za-z]{2})$", text)
    if match and match.group(2).upper() in US_STATES:
        return match.group(1), match.group(2).upper()
    return text, None


def lookup_local(text: str) -> Location | None:
    city, state = _split_state(text)
    key = normalize(city)
    by_name_state, by_name = place_index()
    place = by_name_state.get((key, state)) if state else by_name.get(key)
    if place is None:
        return None
    return Location(place["lat"], place["lon"], f"{place['name']}, {place['state']}", "local_index")


def nominatim_search(query: str, state: str | None = None) -> dict | None:
    """One Nominatim call, US-only. Returns {'lat','lon','label','state'} or None."""
    params = {"q": query, "format": "jsonv2", "countrycodes": "us", "limit": 1, "addressdetails": 1}
    response = requests.get(
        settings.NOMINATIM_URL, params=params, timeout=settings.HTTP_TIMEOUT_SECONDS,
        headers={"User-Agent": settings.HTTP_USER_AGENT},
    )
    response.raise_for_status()
    results = response.json()
    if not results:
        return None
    hit = results[0]
    iso = hit.get("address", {}).get("ISO3166-2-lvl4", "")
    hit_state = iso.split("-")[-1] if iso.startswith("US-") else None
    if state and hit_state and hit_state != state:
        return None
    return {"lat": float(hit["lat"]), "lon": float(hit["lon"]), "label": hit.get("display_name", query), "state": hit_state}


def resolve(text: str, counter: dict | None = None) -> Location:
    """Free text or 'lat,lon' -> Location inside the US. Raises LocationNotFound."""
    text = (text or "").strip()
    if not text:
        raise LocationNotFound("Location is empty.")

    if match := _LATLON.match(text):
        lat, lon = float(match.group(1)), float(match.group(2))
        if not in_us_bounds(lat, lon):
            raise LocationNotFound(f"'{text}' is outside the USA.")
        return Location(lat, lon, f"{lat:.5f}, {lon:.5f}", "coordinates")

    if local := lookup_local(text):
        return local

    cache_key = f"geocode:{normalize(text)}"
    hit = cache.get(cache_key)
    if hit is None:
        if counter is not None:
            counter["geocoding"] = counter.get("geocoding", 0) + 1
        try:
            hit = nominatim_search(text) or {}
        except requests.RequestException as exc:
            raise LocationNotFound(f"Could not geocode '{text}': geocoding service unavailable ({exc.__class__.__name__}).")
        cache.set(cache_key, hit, timeout=60 * 60 * 24 * 30)
    if not hit or not in_us_bounds(hit["lat"], hit["lon"]):
        raise LocationNotFound(f"Could not find '{text}' in the USA. Try 'City, ST' or 'lat,lon'.")
    return Location(hit["lat"], hit["lon"], hit["label"], "nominatim")
