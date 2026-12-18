from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fuelroute.models import FuelStation
from fuelroute.services import places
from fuelroute.services.planner import reset_station_table
from fuelroute.services.routing import decode_polyline

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def encode_polyline(coords, precision=6):
    factor, out, prev = 10 ** precision, [], (0, 0)
    for lat, lon in coords:
        cur = (round(lat * factor), round(lon * factor))
        for delta in (cur[0] - prev[0], cur[1] - prev[1]):
            value = ~(delta << 1) if delta < 0 else delta << 1
            while value >= 0x20:
                out.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        prev = cur
    return "".join(out)


# A synthetic straight route along 35°N from -100° to -88° (~680 road miles after rescaling).
ROUTE = [(35.0, -100.0 + i * 0.5) for i in range(25)]
OSRM_OK = {"code": "Ok", "routes": [{"distance": 680 * 1609.344, "duration": 36000, "geometry": encode_polyline(ROUTE)}]}


def fake_osrm(payload, status=200):
    response = mock.Mock(status_code=status)
    response.json.return_value = payload
    return mock.patch("fuelroute.services.routing._session.get", return_value=response)


class PolylineTests(SimpleTestCase):
    def test_decodes_google_reference_example(self):
        self.assertEqual(
            decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@", precision=5).tolist(),
            [[38.5, -120.2], [40.7, -120.95], [43.252, -126.453]],
        )

    def test_round_trip(self):
        self.assertEqual(decode_polyline(encode_polyline(ROUTE)).tolist(), [list(p) for p in ROUTE])


class PlacesTests(SimpleTestCase):
    def test_city_state_variants_resolve_locally(self):
        for text in ("Dallas, TX", "dallas, texas", "Dallas TX", "St. Louis, MO", "Saint Louis, Missouri, USA"):
            loc = places.resolve(text)
            self.assertEqual(loc.source, "local_index", text)

    def test_coordinates(self):
        loc = places.resolve("40.7128, -74.0060")
        self.assertEqual((loc.lat, loc.lon, loc.source), (40.7128, -74.006, "coordinates"))

    def test_outside_usa_rejected(self):
        with self.assertRaises(places.LocationNotFound):
            places.resolve("48.8566, 2.3522")  # Paris


@override_settings(CACHES=LOCMEM, START_WINDOW_MILES=25, MAX_STATION_OFFSET_MILES=5)
class RouteApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Stations on the route at roughly miles 0, 170, 340, 510 and one far off the route.
        specs = [(1, -100.0, "3.50"), (2, -97.0, "3.10"), (3, -94.0, "3.90"), (4, -91.0, "3.20"), (5, -95.0, "2.00")]
        for opis, lon, price in specs:
            FuelStation.objects.create(
                opis_id=opis, name=f"Stop {opis}", address="I-40", city="Town", state="OK", price=price,
                latitude=35.0 if opis != 5 else 40.0, longitude=lon, geocode_source="census_place")

    def setUp(self):
        reset_station_table()
        from django.core.cache import cache
        cache.clear()

    def get(self, **params):
        return self.client.get(reverse("route"), params)

    def test_plan_structure_and_cost(self):
        with fake_osrm(OSRM_OK) as osrm:
            response = self.get(start="35.0,-100.0", finish="35.0,-88.0")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        fuel = body["fuel"]
        self.assertEqual(osrm.call_count, 1)
        self.assertEqual(body["meta"]["external_api_calls"], {"routing": 1, "geocoding": 0})
        self.assertAlmostEqual(fuel["total_gallons"], 68.0, places=1)
        self.assertAlmostEqual(fuel["total_cost"], sum(s["cost"] for s in fuel["stops"]), places=1)
        self.assertNotIn(5, [s["opis_id"] for s in fuel["stops"]])          # off-route station ignored
        self.assertNotIn(3, [s["opis_id"] for s in fuel["stops"]])          # the $3.90 station is avoidable
        self.assertIn("polyline6", body["route"])
        self.assertTrue(body["map_url"].startswith("http://testserver/api/v1/route/map/"))

    def test_second_request_uses_cached_route(self):
        with fake_osrm(OSRM_OK) as osrm:
            self.get(start="35.0,-100.0", finish="35.0,-88.0")
            body = self.get(start="35.0,-100.0", finish="35.0,-88.0").json()
        self.assertEqual(osrm.call_count, 1)
        self.assertTrue(body["meta"]["route_from_cache"])
        self.assertEqual(body["meta"]["external_api_calls"]["routing"], 0)

    def test_post_and_geojson_geometry(self):
        with fake_osrm(OSRM_OK):
            response = self.client.post(reverse("route"), {"start": "35.0,-100.0", "finish": "35.0,-88.0",
                                                           "geometry": "geojson"}, content_type="application/json")
        route = response.json()["route"]
        self.assertEqual(route["geojson"]["type"], "LineString")
        self.assertNotIn("polyline6", route)

    def test_geojson_and_map_endpoints(self):
        with fake_osrm(OSRM_OK) as osrm:
            fc = self.client.get(reverse("route-geojson"), {"start": "35.0,-100.0", "finish": "35.0,-88.0"}).json()
            page = self.client.get(reverse("route-map"), {"start": "35.0,-100.0", "finish": "35.0,-88.0"})
        self.assertEqual(osrm.call_count, 1)
        self.assertEqual(fc["type"], "FeatureCollection")
        self.assertEqual({f["properties"]["kind"] for f in fc["features"]}, {"route", "start", "finish", "fuel_stop"})
        self.assertContains(page, "total fuel cost")

    def test_missing_parameter_is_400(self):
        response = self.get(start="Dallas, TX")
        self.assertEqual(response.status_code, 400)
        self.assertIn("finish", response.json()["error"]["fields"])

    def test_no_route_is_422(self):
        with fake_osrm({"code": "NoRoute", "routes": []}):
            response = self.get(start="35.0,-100.0", finish="35.0,-88.0")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "route_not_found")

    def test_routing_outage_is_503(self):
        with fake_osrm({"message": "busy"}, status=429):
            response = self.get(start="35.0,-100.0", finish="35.0,-88.0")
        self.assertEqual(response.status_code, 503)

    def test_location_outside_usa_is_422(self):
        response = self.get(start="51.5074,-0.1278", finish="35.0,-88.0")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "location_not_found")


@override_settings(CACHES=LOCMEM)
class UrlTests(TestCase):
    def test_post_without_trailing_slash(self):
        reset_station_table()
        FuelStation.objects.create(opis_id=1, name="S", address="I-40", city="T", state="OK", price="3.0",
                                   latitude=35.0, longitude=-100.0, geocode_source="census_place")
        with fake_osrm(OSRM_OK):
            response = self.client.post("/api/v1/route", {"start": "35.0,-100.0", "finish": "35.0,-99.0"},
                                        content_type="application/json")
        self.assertNotEqual(response.status_code, 500)
