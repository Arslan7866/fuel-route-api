from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

from routing.services.spatial_index import RouteCandidateStation


class OptimizationError(RuntimeError):
    """Raised when no feasible refueling plan exists along the route."""


@dataclass(frozen=True)
class PlannedFuelStop:
    stop_number: int
    opis_id: int
    name: str
    address: str
    city: str
    state: str
    latitude: float
    longitude: float
    mile_marker: float
    distance_off_route_miles: float
    retail_price_per_gallon: float
    gallons_to_buy: float
    cost_usd: float


@dataclass(frozen=True)
class FuelPlan:
    stops: List[PlannedFuelStop]
    total_gallons: float
    total_fuel_cost_usd: float
    average_price_per_gallon: float
    candidate_stations_considered: int


def _deduplicate_by_mile_bucket(
    candidates: Sequence[RouteCandidateStation],
) -> List[RouteCandidateStation]:
    """
    Keep the cheapest station at each 1-mile bucket so the optimizer stays
    fast without discarding a cheaper station.
    """
    buckets: Dict[int, RouteCandidateStation] = {}
    for c in candidates:
        b = int(round(c.mile_marker))
        prev = buckets.get(b)
        if prev is None or (
            c.station.retail_price,
            c.off_route_miles,
        ) < (
            prev.station.retail_price,
            prev.off_route_miles,
        ):
            buckets[b] = c
    return sorted(buckets.values(), key=lambda c: (c.mile_marker, c.station.retail_price))


def compute_optimal_fuel_stops(
    candidates: Sequence[RouteCandidateStation],
    total_distance_miles: float,
    max_range_miles: float = 500.0,
    mpg: float = 10.0,
) -> FuelPlan:
    """
    Exact minimum-cost lookahead refueling planner for a vehicle with fixed tank range.

    Tank model:
      - Vehicle consumes 1 gallon per mpg miles (10 MPG) and holds up to
        max_range_miles / mpg gallons (50 gallons = 500 miles range).
      - Total fuel paid for across the trip equals total_distance_miles / mpg
        so every mile driven is accounted for cleanly.
      - For short trips (<= 500 miles): selects the single cheapest station
        along the route and buys total_distance_miles / mpg gallons there.
      - For longer trips (> 500 miles): starts at the cheapest station near the
        origin (within 50 miles of start, or nearest reachable station if rural),
        then applies lookahead minimum-cost refueling to the destination:
          * Case A: If a strictly cheaper station (or destination) is within
            range, buy just enough fuel to reach the first such station.
          * Case B: Otherwise, fill the tank at the current cheapest station
            and advance to the best-priced reachable station ahead (preferring
            stations >= 150 miles ahead when available to avoid tiny micro-stops).
        Guarantees:
          1. No consecutive gap (start -> stop_1 -> ... -> stop_k -> finish)
             ever exceeds max_range_miles (500 miles).
          2. No single stop purchases more than tank_capacity (50 gallons).
          3. sum(gallons_to_buy) == round(total_distance_miles / mpg, 2).
    """
    if total_distance_miles <= 0:
        return FuelPlan(
            stops=[],
            total_gallons=0.0,
            total_fuel_cost_usd=0.0,
            average_price_per_gallon=0.0,
            candidate_stations_considered=len(candidates),
        )

    if not candidates:
        raise OptimizationError("No fuel stations found near this route.")

    tank_capacity = max_range_miles / mpg
    pruned = _deduplicate_by_mile_bucket(candidates)

    if total_distance_miles <= max_range_miles:
        best = min(pruned, key=lambda c: (c.station.retail_price, c.off_route_miles))
        gallons = round(total_distance_miles / mpg, 2)
        cost = round(gallons * best.station.retail_price, 2)
        stop = PlannedFuelStop(
            stop_number=1,
            opis_id=best.station.opis_id,
            name=best.station.name,
            address=best.station.address,
            city=best.station.city,
            state=best.station.state,
            latitude=best.station.latitude,
            longitude=best.station.longitude,
            mile_marker=round(best.mile_marker, 2),
            distance_off_route_miles=round(best.off_route_miles, 2),
            retail_price_per_gallon=round(best.station.retail_price, 4),
            gallons_to_buy=gallons,
            cost_usd=cost,
        )
        return FuelPlan(
            stops=[stop],
            total_gallons=gallons,
            total_fuel_cost_usd=cost,
            average_price_per_gallon=round(cost / gallons, 4) if gallons > 0 else 0.0,
            candidate_stations_considered=len(candidates),
        )

    near_start_indices = [i for i, c in enumerate(pruned) if c.mile_marker <= 50.0]
    if not near_start_indices:
        near_start_indices = [i for i, c in enumerate(pruned) if c.mile_marker <= 150.0]
    if not near_start_indices:
        near_start_indices = [i for i, c in enumerate(pruned) if c.mile_marker <= max_range_miles]
    if not near_start_indices:
        raise OptimizationError(
            f"No fuel station found within {max_range_miles:.0f} miles of the starting point."
        )

    start_idx = min(
        near_start_indices,
        key=lambda i: (pruned[i].station.retail_price, pruned[i].mile_marker),
    )

    nodes = pruned[start_idx:]
    n = len(nodes)
    miles = [c.mile_marker for c in nodes] + [total_distance_miles]
    prices = [c.station.retail_price for c in nodes] + [0.0]

    raw_purchases: List[Tuple[int, float]] = []
    cur = 0
    fuel_in_tank = 0.0

    while cur < n:
        cur_mile = miles[cur]
        cur_price = prices[cur]
        approach_gallons = (cur_mile / mpg) if cur == 0 else 0.0
        max_forward_gallons = max(0.0, tank_capacity - approach_gallons)
        max_forward_range = max_forward_gallons * mpg

        reachable = []
        j = cur + 1
        while j <= n and (miles[j] - cur_mile) <= max_forward_range + 1e-6:
            reachable.append(j)
            j += 1

        if not reachable:
            raise OptimizationError(
                f"Route gap exceeds {max_range_miles:.0f}-mile vehicle range near mile {cur_mile:.1f}."
            )

        # Case A: Reachable destination or strictly cheaper station ahead
        first_cheaper = None
        for idx in reachable:
            if idx == n or prices[idx] < cur_price - 1e-6:
                first_cheaper = idx
                break

        if first_cheaper is not None:
            needed_forward = (miles[first_cheaper] - cur_mile) / mpg
            buy_forward = max(0.0, needed_forward - fuel_in_tank)
            total_buy = approach_gallons + buy_forward
            if total_buy > 1e-9:
                raw_purchases.append((cur, total_buy))
            fuel_in_tank = max(0.0, fuel_in_tank + buy_forward - needed_forward)
            cur = first_cheaper
        else:
            # Case B: Current station is cheapest within reach -> fill tank to full
            # and drive to the cheapest reachable station ahead (preferring meaningful
            # leg distance >= 150 mi when available to avoid tiny 1-2 gal micro-stops).
            buy_forward = max(0.0, max_forward_gallons - fuel_in_tank)
            total_buy = approach_gallons + buy_forward
            if total_buy > 1e-9:
                raw_purchases.append((cur, total_buy))
            meaningful = [idx for idx in reachable if (miles[idx] - cur_mile) >= 150.0]
            pool = meaningful if meaningful else reachable
            next_idx = min(pool, key=lambda idx: (prices[idx], -miles[idx]))
            fuel_burned = (miles[next_idx] - cur_mile) / mpg
            fuel_in_tank = max(0.0, max_forward_gallons - fuel_burned)
            cur = next_idx

    target_total_gallons = round(total_distance_miles / mpg, 2)
    rounded_gallons = [round(g, 2) for _, g in raw_purchases]
    diff = round(target_total_gallons - sum(rounded_gallons), 2)
    if rounded_gallons and abs(diff) > 0:
        rounded_gallons[-1] = round(rounded_gallons[-1] + diff, 2)

    stops: List[PlannedFuelStop] = []
    total_cost = 0.0
    for stop_num, ((node_idx, _), gal) in enumerate(zip(raw_purchases, rounded_gallons), start=1):
        cand = nodes[node_idx]
        st = cand.station
        cost = round(gal * st.retail_price, 2)
        total_cost = round(total_cost + cost, 2)
        stops.append(
            PlannedFuelStop(
                stop_number=stop_num,
                opis_id=st.opis_id,
                name=st.name,
                address=st.address,
                city=st.city,
                state=st.state,
                latitude=st.latitude,
                longitude=st.longitude,
                mile_marker=round(cand.mile_marker, 2),
                distance_off_route_miles=round(cand.off_route_miles, 2),
                retail_price_per_gallon=round(st.retail_price, 4),
                gallons_to_buy=gal,
                cost_usd=cost,
            )
        )

    avg_price = round(total_cost / target_total_gallons, 4) if target_total_gallons > 0 else 0.0
    return FuelPlan(
        stops=stops,
        total_gallons=target_total_gallons,
        total_fuel_cost_usd=total_cost,
        average_price_per_gallon=avg_price,
        candidate_stations_considered=len(candidates),
    )


def downsample_coordinates(
    coordinates: Sequence[Tuple[float, float]],
    max_points: int = 500,
) -> List[List[float]]:
    """Uniformly downsample route coordinates for compact GeoJSON responses."""
    n = len(coordinates)
    if n <= max_points:
        return [[round(lon, 5), round(lat, 5)] for lon, lat in coordinates]
    step = (n - 1) / (max_points - 1)
    result = []
    for i in range(max_points - 1):
        lon, lat = coordinates[int(round(i * step))]
        result.append([round(lon, 5), round(lat, 5)])
    lon_last, lat_last = coordinates[-1]
    result.append([round(lon_last, 5), round(lat_last, 5)])
    return result


def build_route_geojson(
    coordinates: Sequence[Tuple[float, float]],
    start_name: str,
    start_lat: float,
    start_lon: float,
    finish_name: str,
    finish_lat: float,
    finish_lon: float,
    stops: Sequence[PlannedFuelStop],
) -> Dict[str, Any]:
    """Build a GeoJSON FeatureCollection with the route LineString and all Point markers."""
    features: List[Dict[str, Any]] = [
        {
            "type": "Feature",
            "properties": {
                "feature_type": "route",
                "start": start_name,
                "finish": finish_name,
            },
            "geometry": {
                "type": "LineString",
                "coordinates": downsample_coordinates(coordinates, max_points=500),
            },
        },
        {
            "type": "Feature",
            "properties": {
                "feature_type": "start",
                "label": f"Start: {start_name}",
            },
            "geometry": {
                "type": "Point",
                "coordinates": [round(start_lon, 5), round(start_lat, 5)],
            },
        },
        {
            "type": "Feature",
            "properties": {
                "feature_type": "finish",
                "label": f"Finish: {finish_name}",
            },
            "geometry": {
                "type": "Point",
                "coordinates": [round(finish_lon, 5), round(finish_lat, 5)],
            },
        },
    ]

    for stop in stops:
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "feature_type": "fuel_stop",
                    "stop_number": stop.stop_number,
                    "opis_id": stop.opis_id,
                    "name": stop.name,
                    "address": stop.address,
                    "city": stop.city,
                    "state": stop.state,
                    "mile_marker": stop.mile_marker,
                    "distance_off_route_miles": stop.distance_off_route_miles,
                    "retail_price_per_gallon": stop.retail_price_per_gallon,
                    "gallons_to_buy": stop.gallons_to_buy,
                    "cost_usd": stop.cost_usd,
                },
                "geometry": {
                    "type": "Point",
                    "coordinates": [round(stop.longitude, 5), round(stop.latitude, 5)],
                },
            }
        )

    return {
        "type": "FeatureCollection",
        "features": features,
    }
