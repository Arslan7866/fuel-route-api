from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

from routing.models import FuelStation

EARTH_RADIUS_MILES = 3958.7613
GRID_CELL_DEGREES = 0.5


@dataclass(frozen=True)
class IndexedStation:
    opis_id: int
    name: str
    address: str
    city: str
    state: str
    retail_price: float
    latitude: float
    longitude: float


@dataclass(frozen=True)
class RouteCandidateStation:
    station: IndexedStation
    mile_marker: float
    off_route_miles: float


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = phi2 - phi1
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi * 0.5) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam * 0.5) ** 2
    return 2.0 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(a)))


def sample_route_points(
    coordinates: Sequence[Tuple[float, float]],
    total_distance_miles: float,
    step_miles: float = 3.0,
) -> List[Tuple[float, float, float]]:
    """
    Convert a GeoJSON (lon, lat) polyline into evenly spaced checkpoints:
    [(lat, lon, cumulative_miles), ...] scaled to OSRM's exact total_distance_miles.
    """
    if not coordinates:
        return []
    if len(coordinates) == 1:
        lon, lat = coordinates[0]
        return [(lat, lon, 0.0)]

    raw_cum = [0.0]
    for i in range(1, len(coordinates)):
        lon0, lat0 = coordinates[i - 1]
        lon1, lat1 = coordinates[i]
        raw_cum.append(raw_cum[-1] + haversine_miles(lat0, lon0, lat1, lon1))

    raw_total = raw_cum[-1]
    scale = (total_distance_miles / raw_total) if raw_total > 0 else 1.0

    sampled: List[Tuple[float, float, float]] = [
        (coordinates[0][1], coordinates[0][0], 0.0)
    ]
    last_kept_mile = 0.0
    for i in range(1, len(coordinates) - 1):
        mile = raw_cum[i] * scale
        if mile - last_kept_mile >= step_miles:
            sampled.append((coordinates[i][1], coordinates[i][0], mile))
            last_kept_mile = mile

    sampled.append((coordinates[-1][1], coordinates[-1][0], total_distance_miles))
    return sampled


class StationSpatialIndex:
    """In-memory 0.5-degree grid index for sub-25ms station lookup along any US route."""

    def __init__(self) -> None:
        self._loaded = False
        self._grid: Dict[Tuple[int, int], List[IndexedStation]] = defaultdict(list)
        self._count = 0

    @staticmethod
    def _cell(lat: float, lon: float) -> Tuple[int, int]:
        return int(math.floor(lat / GRID_CELL_DEGREES)), int(math.floor(lon / GRID_CELL_DEGREES))

    def reload(self) -> None:
        self._grid.clear()
        qs = FuelStation.objects.all().values_list(
            "opis_id", "name", "address", "city", "state", "retail_price", "latitude", "longitude"
        )
        count = 0
        for row in qs.iterator(chunk_size=2000):
            st = IndexedStation(*row)
            self._grid[self._cell(st.latitude, st.longitude)].append(st)
            count += 1
        self._count = count
        self._loaded = True

    def ensure_loaded(self) -> None:
        if not self._loaded:
            self.reload()

    @property
    def station_count(self) -> int:
        self.ensure_loaded()
        return self._count

    def find_stations_along_route(
        self,
        coordinates: Sequence[Tuple[float, float]],
        total_distance_miles: float,
        corridor_miles: float = 15.0,
    ) -> List[RouteCandidateStation]:
        self.ensure_loaded()
        checkpoints = sample_route_points(coordinates, total_distance_miles, step_miles=3.0)
        if not checkpoints:
            return []

        cell_radius = max(1, int(math.ceil(corridor_miles / 25.0)))
        cell_to_checkpoints: Dict[Tuple[int, int], List[Tuple[float, float, float]]] = defaultdict(list)

        for cp in checkpoints:
            cx, cy = self._cell(cp[0], cp[1])
            for dx in range(-cell_radius, cell_radius + 1):
                for dy in range(-cell_radius, cell_radius + 1):
                    key = (cx + dx, cy + dy)
                    if key in self._grid:
                        cell_to_checkpoints[key].append(cp)

        candidates: List[RouteCandidateStation] = []
        seen_ids = set()

        for cell_key, local_cps in cell_to_checkpoints.items():
            for st in self._grid[cell_key]:
                if st.opis_id in seen_ids:
                    continue
                seen_ids.add(st.opis_id)

                cos_lat = math.cos(math.radians(st.latitude))
                best_approx_sq = float("inf")
                best_cp = None
                for cp_lat, cp_lon, cp_mile in local_cps:
                    dy_mi = (st.latitude - cp_lat) * 69.0
                    dx_mi = (st.longitude - cp_lon) * 69.0 * cos_lat
                    d_sq = dx_mi * dx_mi + dy_mi * dy_mi
                    if d_sq < best_approx_sq:
                        best_approx_sq = d_sq
                        best_cp = (cp_lat, cp_lon, cp_mile)

                if best_cp is None or best_approx_sq > (corridor_miles * 1.15) ** 2:
                    continue

                exact_dist = haversine_miles(st.latitude, st.longitude, best_cp[0], best_cp[1])
                if exact_dist <= corridor_miles:
                    candidates.append(
                        RouteCandidateStation(
                            station=st,
                            mile_marker=best_cp[2],
                            off_route_miles=exact_dist,
                        )
                    )

        candidates.sort(key=lambda c: (c.mile_marker, c.station.retail_price))
        return candidates


_spatial_index = StationSpatialIndex()


def get_spatial_index() -> StationSpatialIndex:
    return _spatial_index
