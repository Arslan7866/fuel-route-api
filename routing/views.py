from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Any, Dict, Tuple
from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from routing.serializers import RouteRequestSerializer
from routing.services.geocoder import GeocodingError, get_gazetteer
from routing.services.optimizer import (
    OptimizationError,
    build_route_geojson,
    compute_optimal_fuel_stops,
)
from routing.services.osrm import RoutingError, fetch_driving_route
from routing.services.spatial_index import get_spatial_index


def _format_duration(seconds: float) -> str:
    total_minutes = int(round(seconds / 60.0))
    hours, minutes = divmod(total_minutes, 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def plan_fuel_route(
    start_query: str,
    finish_query: str,
    request: HttpRequest | Request,
    use_cache: bool = True,
) -> Dict[str, Any]:
    t0 = time.perf_counter()

    gazetteer = get_gazetteer()
    start_pt = gazetteer.geocode_us_location(start_query)
    finish_pt = gazetteer.geocode_us_location(finish_query)

    route = fetch_driving_route(
        start_lat=start_pt.latitude,
        start_lon=start_pt.longitude,
        finish_lat=finish_pt.latitude,
        finish_lon=finish_pt.longitude,
        use_cache=use_cache,
    )

    t_internal = time.perf_counter()
    spatial = get_spatial_index()
    corridor = settings.DEFAULT_CORRIDOR_MILES
    candidates = spatial.find_stations_along_route(
        coordinates=route.coordinates,
        total_distance_miles=route.distance_miles,
        corridor_miles=corridor,
    )

    # Automatic corridor widening fallback for sparse rural stretches
    plan = None
    last_err = None
    for try_corridor in (corridor, 30.0, 60.0):
        if try_corridor != corridor:
            candidates = spatial.find_stations_along_route(
                coordinates=route.coordinates,
                total_distance_miles=route.distance_miles,
                corridor_miles=try_corridor,
            )
        try:
            plan = compute_optimal_fuel_stops(
                candidates=candidates,
                total_distance_miles=route.distance_miles,
                max_range_miles=settings.VEHICLE_MAX_RANGE_MILES,
                mpg=settings.VEHICLE_MPG,
            )
            break
        except OptimizationError as exc:
            last_err = exc

    if plan is None:
        raise last_err or OptimizationError("Could not compute a feasible fuel plan.")

    geojson = build_route_geojson(
        coordinates=route.coordinates,
        start_name=start_pt.display_name,
        start_lat=start_pt.latitude,
        start_lon=start_pt.longitude,
        finish_name=finish_pt.display_name,
        finish_lat=finish_pt.latitude,
        finish_lon=finish_pt.longitude,
        stops=plan.stops,
    )

    internal_ms = round((time.perf_counter() - t_internal) * 1000.0, 2)
    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    external_calls = start_pt.external_calls + finish_pt.external_calls + route.external_calls

    map_path = reverse("route-map") + "?" + urlencode({"start": start_query, "finish": finish_query})
    map_url = request.build_absolute_uri(map_path)

    return {
        "route": {
            "start": {
                "query": start_pt.query,
                "display_name": start_pt.display_name,
                "latitude": round(start_pt.latitude, 5),
                "longitude": round(start_pt.longitude, 5),
            },
            "finish": {
                "query": finish_pt.query,
                "display_name": finish_pt.display_name,
                "latitude": round(finish_pt.latitude, 5),
                "longitude": round(finish_pt.longitude, 5),
            },
            "total_distance_miles": round(route.distance_miles, 2),
            "estimated_duration_seconds": int(round(route.duration_seconds)),
            "estimated_duration_human": _format_duration(route.duration_seconds),
            "vehicle": {
                "max_range_miles": settings.VEHICLE_MAX_RANGE_MILES,
                "mpg": settings.VEHICLE_MPG,
                "tank_capacity_gallons": settings.VEHICLE_TANK_CAPACITY_GALLONS,
                "tank_model": (
                    "Full-trip fuel accounting (total_gallons = total_distance_miles / 10). "
                    "Exact minimum-cost lookahead refueling with <=500 mi between consecutive "
                    "points and <=50 gal per stop."
                ),
            },
        },
        "fuel_summary": {
            "total_stops": len(plan.stops),
            "total_gallons": plan.total_gallons,
            "total_fuel_cost_usd": plan.total_fuel_cost_usd,
            "average_price_per_gallon": plan.average_price_per_gallon,
            "candidate_stations_considered": plan.candidate_stations_considered,
        },
        "fuel_stops": [asdict(stop) for stop in plan.stops],
        "map_url": map_url,
        "map_geojson": geojson,
        "metadata": {
            "external_api_calls": external_calls,
            "route_cache_hit": route.cache_hit,
            "internal_processing_ms": internal_ms,
            "response_time_ms": total_ms,
        },
    }


class RoutePlanAPIView(APIView):
    """
    POST /api/route/  (JSON body: {"start": "New York, NY", "finish": "Los Angeles, CA"})
    GET  /api/route/?start=New+York,+NY&finish=Los+Angeles,+CA
    """

    def _handle(self, request: Request, data: Dict[str, Any]) -> Response:
        serializer = RouteRequestSerializer(data=data)
        if not serializer.is_valid():
            return Response(
                {"error": "Invalid input parameters.", "details": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        start = serializer.validated_data["start"]
        finish = serializer.validated_data["finish"]
        use_cache = not serializer.validated_data.get("no_cache", False)

        try:
            result = plan_fuel_route(start, finish, request=request, use_cache=use_cache)
        except GeocodingError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except OptimizationError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        except RoutingError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        return Response(result, status=status.HTTP_200_OK)

    def post(self, request: Request) -> Response:
        return self._handle(request, request.data)

    def get(self, request: Request) -> Response:
        data = {
            "start": request.query_params.get("start", ""),
            "finish": request.query_params.get("finish", ""),
            "no_cache": request.query_params.get("no_cache", "false"),
        }
        return self._handle(request, data)


def route_map_view(request: HttpRequest) -> HttpResponse:
    """GET /api/route/map/?start=...&finish=... -> Interactive Leaflet route & fuel map."""
    start = (request.GET.get("start") or "").strip()
    finish = (request.GET.get("finish") or "").strip()
    if not start or not finish:
        return HttpResponse(
            "Missing required query parameters: 'start' and 'finish'. "
            "Example: /api/route/map/?start=New+York,+NY&finish=Los+Angeles,+CA",
            status=400,
            content_type="text/plain",
        )

    try:
        result = plan_fuel_route(start, finish, request=request, use_cache=True)
    except GeocodingError as exc:
        return HttpResponse(f"Invalid location: {exc}", status=400, content_type="text/plain")
    except (OptimizationError, RoutingError) as exc:
        return HttpResponse(f"Route error: {exc}", status=502, content_type="text/plain")

    context = {
        "route": result["route"],
        "fuel_summary": result["fuel_summary"],
        "fuel_stops": result["fuel_stops"],
        "metadata": result["metadata"],
        "geojson_json": json.dumps(result["map_geojson"]),
    }
    return render(request, "routing/map.html", context)


class HealthCheckView(APIView):
    def get(self, request: Request) -> Response:
        get_gazetteer().ensure_loaded()
        spatial = get_spatial_index()
        return Response(
            {
                "status": "ok",
                "stations_loaded": spatial.station_count,
            }
        )
