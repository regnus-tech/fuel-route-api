from __future__ import annotations

from urllib.parse import urlencode

from django.shortcuts import render
from django.urls import reverse
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import FuelStation
from .services.errors import FuelRouteError
from .services.planner import plan_trip


class RouteRequestSerializer(serializers.Serializer):
    start = serializers.CharField(max_length=200, help_text="'City, ST', a US address, or 'lat,lon'")
    finish = serializers.CharField(max_length=200, help_text="'City, ST', a US address, or 'lat,lon'")
    geometry = serializers.ChoiceField(choices=["polyline6", "geojson", "none"], default="polyline6", required=False)
    stop_penalty = serializers.FloatField(
        required=False, min_value=0, max_value=1000,
        help_text="$ charged per extra stop while optimising (default 10). 0 = lowest possible fuel cost.")


def error_response(exc: FuelRouteError) -> Response:
    return Response({"error": {"code": exc.code, "message": str(exc)}}, status=exc.status_code)


def _plan(params) -> tuple[dict | None, Response | None]:
    serializer = RouteRequestSerializer(data=params)
    if not serializer.is_valid():
        return None, Response({"error": {"code": "invalid_request", "fields": serializer.errors}},
                              status=status.HTTP_400_BAD_REQUEST)
    try:
        data = serializer.validated_data
        return {"request": data, **plan_trip(data["start"], data["finish"], data.get("stop_penalty"))}, None
    except FuelRouteError as exc:
        return None, error_response(exc)


class RouteView(APIView):
    """
    Plan the cheapest fuel stops between two US locations.

    GET  /api/v1/route/?start=Dallas, TX&finish=Chicago, IL
    POST /api/v1/route/  {"start": "Dallas, TX", "finish": "Chicago, IL"}

    Optional: geometry=polyline6 (default) | geojson | none
              stop_penalty=<dollars per extra stop> (default 10; 0 = lowest possible fuel cost)
    """

    def get(self, request):
        return self._respond(request, request.query_params)

    def post(self, request):
        return self._respond(request, request.data)

    def _respond(self, request, params):
        result, error = _plan(params)
        if error:
            return error
        req = result.pop("request")
        latlon = result.pop("_route_latlon")
        geometry = req.get("geometry", "polyline6")
        if geometry == "geojson":
            result["route"]["geojson"] = {"type": "LineString", "coordinates": latlon[:, ::-1].round(6).tolist()}
        if geometry != "polyline6":
            result["route"].pop("polyline6")
        params = {"start": req["start"], "finish": req["finish"]}
        if req.get("stop_penalty") is not None:
            params["stop_penalty"] = req["stop_penalty"]
        query = urlencode(params)
        result["map_url"] = request.build_absolute_uri(f"{reverse('route-map')}?{query}")
        result["geojson_url"] = request.build_absolute_uri(f"{reverse('route-geojson')}?{query}")
        return Response(result)


class RouteGeoJSONView(APIView):
    """Route + fuel stops as a GeoJSON FeatureCollection (paste into geojson.io, QGIS, Postman visualizer…)."""

    def get(self, request):
        result, error = _plan(request.query_params)
        if error:
            return error
        return Response(to_feature_collection(result))


def to_feature_collection(result: dict) -> dict:
    fuel = result["fuel"]
    features = [{
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": result["_route_latlon"][:, ::-1].round(6).tolist()},
        "properties": {"kind": "route", "distance_miles": result["route"]["distance_miles"],
                       "total_fuel_cost": fuel["total_cost"], "total_gallons": fuel["total_gallons"],
                       "stroke": "#257de0", "stroke-width": 4},
    }]
    for key in ("start", "finish"):
        loc = result[key]
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [loc["lon"], loc["lat"]]},
                         "properties": {"kind": key, "label": loc["label"]}})
    for stop in fuel["stops"]:
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [stop["lon"], stop["lat"]]},
                         "properties": {"kind": "fuel_stop", **stop, "marker-color": "#f47230"}})
    return {"type": "FeatureCollection", "features": features}


def route_map(request):
    """Interactive Leaflet map of the route and fuel stops (OpenStreetMap tiles load in the browser)."""
    result, error = _plan(request.GET)
    if error:
        return render(request, "fuelroute/map.html", {"error": error.data["error"]}, status=error.status_code)
    result.pop("request")
    collection = to_feature_collection(result)
    result.pop("_route_latlon")
    return render(request, "fuelroute/map.html", {"result": result, "collection": collection})


class HealthView(APIView):
    def get(self, request):
        return Response({"status": "ok", "stations_loaded": FuelStation.objects.count()})
