class FuelRouteError(Exception):
    """Base class for errors that map to a client-facing API response."""

    status_code = 400
    code = "bad_request"


class LocationNotFound(FuelRouteError):
    status_code = 422
    code = "location_not_found"


class RouteNotFound(FuelRouteError):
    status_code = 422
    code = "route_not_found"


class RoutingUnavailable(FuelRouteError):
    status_code = 503
    code = "routing_unavailable"


class NoFeasibleFuelPlan(FuelRouteError):
    status_code = 422
    code = "no_feasible_fuel_plan"
