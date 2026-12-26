from django.urls import path
from routing.views import HealthCheckView, RoutePlanAPIView, route_map_view

urlpatterns = [
    path("health/", HealthCheckView.as_view(), name="health-check"),
    path("route/", RoutePlanAPIView.as_view(), name="route-plan"),
    path("route/map/", route_map_view, name="route-map"),
]
