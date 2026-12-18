import random

import numpy as np
from django.test import SimpleTestCase

from fuelroute.services.errors import NoFeasibleFuelPlan
from fuelroute.services.optimizer import haversine_miles, plan_fuel, plan_fuel_greedy, stations_near_route

RANGE, MPG, WINDOW = 500.0, 10.0, 25.0


def plan(miles, prices, trip, **kw):
    params = dict(range_miles=RANGE, mpg=MPG, start_window_miles=WINDOW)
    params.update(kw)
    return plan_fuel(np.array(miles, float), np.array(prices, float), trip, **params)


def brute_force_cost(miles, prices, trip, range_units, unit, start_window, stop_penalty=0.0):
    """Exact DP over discretised fuel levels (fuel measured in `unit`-mile steps).

    Same starting rule as plan_fuel: begin empty at the cheapest station in the start
    window, with the drive from the origin billed there."""
    order = sorted(range(len(miles)), key=lambda i: (miles[i], prices[i]))
    m = [miles[i] for i in order]
    p = [prices[i] for i in order]
    window = [i for i in range(len(m)) if m[i] <= start_window] or [0]
    s = min(window, key=lambda i: p[i])
    pts = m[s:] + [trip]
    pr = p[s:] + [0.0]
    inf = float("inf")
    best = [inf] * (range_units + 1)       # best[f] = min cost to stand at the current point holding f units
    best[0] = m[s] / MPG * p[s]            # the origin -> first station leg
    for k in range(len(pts) - 1):
        # buy any amount at point k
        for f in range(range_units + 1):
            if best[f] < inf:
                for g in range(f + 1, range_units + 1):
                    fee = stop_penalty if k > 0 else 0.0
                    best[g] = min(best[g], best[f] + (g - f) * unit / MPG * pr[k] + fee)
        need = round((pts[k + 1] - pts[k]) / unit)
        best = [best[f + need] if f + need <= range_units else inf for f in range(range_units + 1)]
    return best[0]


class PlanFuelTests(SimpleTestCase):
    def test_short_trip_buys_exactly_trip_fuel_at_start(self):
        result = plan([0, 100], [3.0, 2.0], trip=200)
        # cheaper station at mile 100: buy just enough to get there, then the rest at $2
        self.assertEqual([round(s.gallons, 6) for s in result.stops], [10.0, 10.0])
        self.assertAlmostEqual(result.total_cost, 10 * 3.0 + 10 * 2.0)

    def test_fills_tank_at_cheap_station_before_expensive_stretch(self):
        result = plan([0, 300, 600], [2.0, 4.0, 3.0], trip=900)
        # Fill 50 gal at $2. The $3 station (mile 600) is out of range from mile 0, so the $4
        # stop is unavoidable, but only for the 10 gal needed to reach mile 600.
        self.assertEqual([(s.price, round(s.gallons, 6)) for s in result.stops], [(2.0, 50.0), (4.0, 10.0), (3.0, 30.0)])
        self.assertAlmostEqual(result.total_cost, 50 * 2 + 10 * 4 + 30 * 3)

    def test_total_gallons_always_equals_trip_over_mpg(self):
        rng = random.Random(1)
        for _ in range(50):
            miles = sorted(rng.uniform(0, 2000) for _ in range(40)) + [0.0]
            prices = [rng.uniform(2.8, 4.5) for _ in miles]
            result = plan(miles, prices, trip=2000)
            self.assertAlmostEqual(result.total_gallons, 200.0, places=6)

    def test_start_uses_cheapest_station_in_window(self):
        result = plan([2, 20, 40], [3.5, 3.0, 2.0], trip=100)
        self.assertEqual(result.stops[0].mile, 20)   # $3.00 at mile 20 beats $3.50 at mile 2; mile 40 is outside the window

    def test_gap_longer_than_range_is_infeasible(self):
        with self.assertRaises(NoFeasibleFuelPlan):
            plan([0, 100, 700], [3, 3, 3], trip=1000)

    def test_no_stations_is_infeasible(self):
        with self.assertRaises(NoFeasibleFuelPlan):
            plan([], [], trip=100)

    def test_matches_exact_dynamic_program_on_random_routes(self):
        rng = random.Random(7)
        unit = 10.0                                    # all positions on a 10-mile grid so the DP is exact
        for trial in range(150):
            trip = unit * rng.randint(40, 160)
            count = rng.randint(4, 25)
            miles = sorted({unit * rng.randint(0, int(trip / unit)) for _ in range(count)} | {0.0})
            prices = [round(rng.uniform(2.8, 4.6), 3) for _ in miles]
            try:
                greedy = plan(miles, prices, trip).total_cost
            except NoFeasibleFuelPlan:
                continue
            exact = brute_force_cost(miles, prices, trip, int(RANGE / unit), unit, WINDOW)
            self.assertAlmostEqual(greedy, exact, places=6, msg=f"trial {trial}")


class StopPenaltyTests(SimpleTestCase):
    def random_route(self, rng, unit=10.0):
        trip = unit * rng.randint(40, 200)
        miles = sorted({unit * rng.randint(0, int(trip / unit)) for _ in range(rng.randint(5, 40))} | {0.0})
        return miles, [round(rng.uniform(2.8, 4.6), 3) for _ in miles], trip

    def test_zero_penalty_matches_greedy(self):
        rng = random.Random(3)
        for _ in range(100):
            miles, prices, trip = self.random_route(rng)
            try:
                greedy = plan_fuel_greedy(np.array(miles), np.array(prices), trip, RANGE, MPG, WINDOW).total_cost
            except NoFeasibleFuelPlan:
                with self.assertRaises(NoFeasibleFuelPlan):
                    plan(miles, prices, trip)
                continue
            self.assertAlmostEqual(plan(miles, prices, trip).total_cost, greedy, places=6)

    def test_penalised_plan_matches_exact_dynamic_program(self):
        rng = random.Random(11)
        for trial in range(120):
            miles, prices, trip = self.random_route(rng)
            try:
                result = plan(miles, prices, trip, stop_penalty=10.0)
            except NoFeasibleFuelPlan:
                continue
            objective = result.total_cost + 10.0 * (len(result.stops) - 1)
            exact = brute_force_cost(miles, prices, trip, int(RANGE / 10), 10.0, WINDOW, stop_penalty=10.0)
            self.assertAlmostEqual(objective, exact, places=6, msg=f"trial {trial}")

    def test_penalty_removes_tiny_top_ups(self):
        # Pure min-cost buys a sliver at each slightly cheaper station; with a $10 stop cost it should not.
        miles = [0, 100, 200, 300, 400, 600, 800]
        prices = [3.50, 3.49, 3.48, 3.47, 3.46, 3.45, 3.44]
        pure = plan(miles, prices, trip=900)
        practical = plan(miles, prices, trip=900, stop_penalty=10.0)
        self.assertLess(len(practical.stops), len(pure.stops))
        self.assertLessEqual(practical.total_cost - pure.total_cost, 10.0 * (len(pure.stops) - len(practical.stops)))
        self.assertAlmostEqual(practical.total_gallons, 90.0)


class StationsNearRouteTests(SimpleTestCase):
    def setUp(self):
        # Straight east-west route along 35°N, about 566 miles.
        self.route = [(35.0, -100.0), (35.0, -95.0), (35.0, -90.0)]

    def test_snaps_nearby_stations_and_rejects_far_ones(self):
        lat = np.array([35.0 + 3 / 69.0, 35.0 + 8 / 69.0, 35.0, 30.0])
        lon = np.array([-97.0, -97.0, -92.0, -95.0])
        near = stations_near_route(self.route, lat, lon, max_offset_miles=5)
        self.assertEqual(sorted(near.index.tolist()), [0, 2])
        expected_mile = haversine_miles(35.0, -100.0, 35.0, -97.0)
        got = dict(zip(near.index.tolist(), near.mile.tolist()))
        self.assertAlmostEqual(got[0], expected_mile, delta=1.0)
        self.assertTrue(all(o <= 5 for o in near.offset))

    def test_mile_markers_rescaled_to_road_distance(self):
        near = stations_near_route(self.route, np.array([35.0]), np.array([-90.0]), 5, total_miles=700.0)
        self.assertAlmostEqual(float(near.mile[0]), 700.0, delta=1.0)

    def test_no_candidates(self):
        near = stations_near_route(self.route, np.array([45.0]), np.array([-70.0]), 5)
        self.assertEqual(near.index.size, 0)
