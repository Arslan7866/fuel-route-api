from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple

import requests
from django.conf import settings
from django.core.cache import cache

METERS_PER_MILE = 1609.344


class RoutingError(RuntimeError):
    """Raised when the external routing engine cannot compute a driving route."""


@dataclass(frozen=True)
class RouteGeometry:
    coordinates: List[Tuple[float, float]]
    distance_miles: float
    duration_seconds: float
    external_calls: int
    cache_hit: bool


def fetch_driving_route(
    start_lat: float,
    start_lon: float,
    finish_lat: float,
    finish_lon: float,
    use_cache: bool = True,
) -> RouteGeometry:
    """
    Fetch a driving route between two US points using a single call to the
    public OSRM API (free, no API key required).
    """
    cache_key = (
        f"osrm:route:{start_lat:.4f},{start_lon:.4f}:"
        f"{finish_lat:.4f},{finish_lon:.4f}"
    )
    if use_cache:
        cached = cache.get(cache_key)
        if cached is not None:
            return RouteGeometry(
                coordinates=cached["coordinates"],
                distance_miles=cached["distance_miles"],
                duration_seconds=cached["duration_seconds"],
                external_calls=0,
                cache_hit=True,
            )

    url = (
        f"{settings.OSRM_BASE_URL.rstrip('/')}/route/v1/driving/"
        f"{start_lon:.6f},{start_lat:.6f};{finish_lon:.6f},{finish_lat:.6f}"
    )
    params = {
        "overview": "full",
        "geometries": "geojson",
        "steps": "false",
    }

    try:
        resp = requests.get(
            url,
            params=params,
            headers={"User-Agent": "SpotterFuelRouteAPI/1.0"},
            timeout=settings.OSRM_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        payload = resp.json()
    except requests.RequestException as exc:
        raise RoutingError(f"Routing service request failed: {exc}") from exc

    if payload.get("code") != "Ok" or not payload.get("routes"):
        msg = payload.get("message") or payload.get("code") or "No driving route found."
        raise RoutingError(f"No driving route available between these locations: {msg}")

    route = payload["routes"][0]
    coords = [(float(lon), float(lat)) for lon, lat in route["geometry"]["coordinates"]]
    distance_miles = float(route["distance"]) / METERS_PER_MILE
    duration_seconds = float(route["duration"])

    cache.set(
        cache_key,
        {
            "coordinates": coords,
            "distance_miles": distance_miles,
            "duration_seconds": duration_seconds,
        },
        timeout=3600,
    )

    return RouteGeometry(
        coordinates=coords,
        distance_miles=distance_miles,
        duration_seconds=duration_seconds,
        external_calls=1,
        cache_hit=False,
    )
