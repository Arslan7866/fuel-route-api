from __future__ import annotations

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from routing.models import FuelStation
from routing.services.geocoder import GeocodingError, get_gazetteer
from routing.services.optimizer import compute_optimal_fuel_stops
from routing.services.osrm import RouteGeometry
from routing.services.spatial_index import (
    IndexedStation,
    RouteCandidateStation,
    get_spatial_index,
)


def _make_candidate(opis_id: int, mile: float, price: float, state: str = "TX") -> RouteCandidateStation:
    st = IndexedStation(
        opis_id=opis_id,
        name=f"Station #{opis_id}",
        address=f"I-10 Exit {int(mile)}",
        city=f"Town {opis_id}",
        state=state,
        retail_price=price,
        latitude=35.0,
        longitude=-100.0 + mile * 0.01,
    )
    return RouteCandidateStation(station=st, mile_marker=mile, off_route_miles=1.5)


class OptimizerUnitTests(TestCase):
    def test_short_route_under_500_miles(self):
        candidates = [
            _make_candidate(1, 20.0, 3.80),
            _make_candidate(2, 110.0, 2.95),
            _make_candidate(3, 190.0, 3.40),
        ]
        plan = compute_optimal_fuel_stops(candidates, total_distance_miles=210.0)
        self.assertEqual(len(plan.stops), 1)
        self.assertEqual(plan.stops[0].opis_id, 2)
        self.assertEqual(plan.total_gallons, 21.0)
        self.assertEqual(plan.total_fuel_cost_usd, round(21.0 * 2.95, 2))

    def test_medium_route_1000_miles_invariants(self):
        candidates = [
            _make_candidate(1, 15.0, 3.50),
            _make_candidate(2, 220.0, 2.80),
            _make_candidate(3, 490.0, 3.60),
            _make_candidate(4, 680.0, 2.90),
            _make_candidate(5, 920.0, 3.70),
        ]
        total_dist = 1000.0
        plan = compute_optimal_fuel_stops(candidates, total_distance_miles=total_dist)
        self.assertGreaterEqual(len(plan.stops), 2)
        self.assertEqual(plan.total_gallons, 100.0)
        self.assertAlmostEqual(
            sum(s.gallons_to_buy for s in plan.stops),
            plan.total_gallons,
            places=2,
        )
        self.assertAlmostEqual(
            sum(s.cost_usd for s in plan.stops),
            plan.total_fuel_cost_usd,
            places=2,
        )
        # Verify <= 500 mi between any two consecutive points and <= 50 gal per stop
        prev_mile = 0.0
        for s in plan.stops:
            self.assertLessEqual(s.mile_marker - prev_mile, 500.0 + 1e-6)
            self.assertLessEqual(s.gallons_to_buy, 50.0 + 1e-6)
            prev_mile = s.mile_marker
        self.assertLessEqual(total_dist - prev_mile, 500.0 + 1e-6)

    def test_cross_country_2800_miles_beats_naive_fillup(self):
        # Alternating expensive and cheap stations along a 2,800-mile corridor
        candidates = []
        for idx, mile in enumerate(range(10, 2790, 120), start=1):
            price = 2.85 if idx % 3 == 0 else (3.95 if idx % 3 == 1 else 3.45)
            candidates.append(_make_candidate(idx, float(mile), price))

        total_dist = 2800.0
        plan = compute_optimal_fuel_stops(candidates, total_distance_miles=total_dist)

        # Range and tank invariants
        prev_mile = 0.0
        for s in plan.stops:
            self.assertLessEqual(s.mile_marker - prev_mile, 500.0 + 1e-6)
            self.assertLessEqual(s.gallons_to_buy, 50.0 + 1e-6)
            prev_mile = s.mile_marker
        self.assertLessEqual(total_dist - prev_mile, 500.0 + 1e-6)

        self.assertEqual(plan.total_gallons, 280.0)
        self.assertAlmostEqual(
            sum(s.cost_usd for s in plan.stops),
            plan.total_fuel_cost_usd,
            places=2,
        )

        # Compare against naive strategy: fill full tank every ~480 miles at whatever station is there
        naive_cost = 0.0
        rem = total_dist
        pos = 0.0
        while rem > 0:
            near = min(candidates, key=lambda c: abs(c.mile_marker - pos))
            leg = min(480.0, rem)
            naive_cost += (leg / 10.0) * near.station.retail_price
            pos += leg
            rem -= leg

        self.assertLess(plan.total_fuel_cost_usd, naive_cost)


class GeocoderUnitTests(TestCase):
    def test_us_city_and_zip_zero_external_calls(self):
        gz = get_gazetteer()
        ny = gz.geocode_us_location("New York, NY")
        la = gz.geocode_us_location("Los Angeles, California")
        z = gz.geocode_us_location("10001")
        coord = gz.geocode_us_location("30.2672, -97.7431")

        self.assertEqual(ny.external_calls, 0)
        self.assertEqual(la.external_calls, 0)
        self.assertEqual(z.external_calls, 0)
        self.assertEqual(coord.external_calls, 0)
        self.assertEqual(ny.state, "NY")
        self.assertEqual(la.state, "CA")

    def test_non_us_locations_rejected(self):
        gz = get_gazetteer()
        for bad in ("London, UK", "Toronto, ON", "Paris, France", "51.5074, -0.1278"):
            with self.assertRaises(GeocodingError):
                gz.geocode_us_location(bad)


class RouteAPIIntegrationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        # Seed a clean corridor of stations along a ~1,200-mile synthetic NY -> Chicago -> Dallas path
        coords_and_prices = [
            (101, "Origin Truckstop", "Newark", "NJ", 40.7357, -74.1724, 3.39),
            (102, "PA Turnpiker", "Harrisburg", "PA", 40.2732, -76.8867, 3.15),
            (103, "Ohio Budget Fuel", "Columbus", "OH", 39.9612, -82.9988, 2.89),
            (104, "Indy Stop", "Indianapolis", "IN", 39.7684, -86.1581, 3.25),
            (105, "Midwest Cheap Fuel", "St. Louis", "MO", 38.6270, -90.1994, 2.79),
            (106, "Oklahoma Fuel", "Tulsa", "OK", 36.1540, -95.9928, 2.92),
            (107, "Dallas Plaza", "Dallas", "TX", 32.7767, -96.7970, 3.10),
        ]
        FuelStation.objects.bulk_create(
            [
                FuelStation(
                    opis_id=oid,
                    name=name,
                    address="Interstate Exit",
                    city=city,
                    state=st,
                    retail_price=price,
                    latitude=lat,
                    longitude=lon,
                )
                for oid, name, city, st, lat, lon, price in coords_and_prices
            ]
        )
        get_spatial_index().reload()

        self.mock_route = RouteGeometry(
            coordinates=[
                (-74.0060, 40.7128),
                (-74.1724, 40.7357),
                (-76.8867, 40.2732),
                (-82.9988, 39.9612),
                (-86.1581, 39.7684),
                (-90.1994, 38.6270),
                (-95.9928, 36.1540),
                (-96.7970, 32.7767),
            ],
            distance_miles=1540.0,
            duration_seconds=82800.0,
            external_calls=1,
            cache_hit=False,
        )

    @patch("routing.views.fetch_driving_route")
    def test_post_route_success_and_single_external_call(self, mock_osrm):
        mock_osrm.return_value = self.mock_route
        resp = self.client.post(
            "/api/route/",
            {"start": "New York, NY", "finish": "Dallas, TX"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(mock_osrm.call_count, 1)
        self.assertEqual(data["metadata"]["external_api_calls"], 1)
        self.assertEqual(data["route"]["total_distance_miles"], 1540.0)
        self.assertEqual(data["fuel_summary"]["total_gallons"], 154.0)
        self.assertGreaterEqual(len(data["fuel_stops"]), 3)
        self.assertEqual(data["map_geojson"]["type"], "FeatureCollection")
        self.assertIn("/api/route/map/", data["map_url"])

        # Range invariant check on API output
        prev = 0.0
        for s in data["fuel_stops"]:
            self.assertLessEqual(s["mile_marker"] - prev, 500.0)
            self.assertLessEqual(s["gallons_to_buy"], 50.0)
            prev = s["mile_marker"]
        self.assertLessEqual(1540.0 - prev, 500.0)

    @patch("routing.views.fetch_driving_route")
    def test_get_route_and_interactive_map_html(self, mock_osrm):
        mock_osrm.return_value = self.mock_route
        resp_api = self.client.get("/api/route/?start=10001&finish=75201")
        self.assertEqual(resp_api.status_code, 200)

        resp_map = self.client.get("/api/route/map/?start=New+York,+NY&finish=Dallas,+TX")
        self.assertEqual(resp_map.status_code, 200)
        self.assertIn("text/html", resp_map["Content-Type"])
        html = resp_map.content.decode("utf-8")
        self.assertIn("leaflet", html.lower())
        self.assertIn("FeatureCollection", html)
        self.assertIn("Optimal Fuel Stops", html)

    def test_invalid_and_non_us_inputs_return_400(self):
        r1 = self.client.post("/api/route/", {"start": "", "finish": "Dallas, TX"}, format="json")
        self.assertEqual(r1.status_code, 400)

        r2 = self.client.post(
            "/api/route/",
            {"start": "London, UK", "finish": "New York, NY"},
            format="json",
        )
        self.assertEqual(r2.status_code, 400)
        self.assertIn("error", r2.json())

        r3 = self.client.post(
            "/api/route/",
            {"start": "New York, NY", "finish": "Toronto, ON"},
            format="json",
        )
        self.assertEqual(r3.status_code, 400)

    def test_health_endpoint(self):
        resp = self.client.get("/api/health/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "ok")
        self.assertEqual(resp.json()["stations_loaded"], 7)
