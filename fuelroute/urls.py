from django.urls import path

from . import views

routes = [
    ("route/", views.RouteView.as_view(), "route"),
    ("route/geojson/", views.RouteGeoJSONView.as_view(), "route-geojson"),
    ("route/map/", views.route_map, "route-map"),
    ("health/", views.HealthView.as_view(), "health"),
]

# Canonical URLs end with "/". Each also answers without the slash: API clients (Postman, curl)
# often omit it, and Django cannot redirect a POST to the slashed URL.
urlpatterns = [path(url, view, name=name) for url, view, name in routes]
urlpatterns += [path(url.rstrip("/"), view) for url, view, _ in routes]
