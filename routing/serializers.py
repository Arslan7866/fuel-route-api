from rest_framework import serializers


class RouteRequestSerializer(serializers.Serializer):
    start = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=255,
        help_text="Start location within the USA (e.g. 'New York, NY', '10001', or '40.7128,-74.0060').",
    )
    finish = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=255,
        help_text="Finish location within the USA (e.g. 'Los Angeles, CA', '90001', or '34.0522,-118.2437').",
    )
    no_cache = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Bypass cached OSRM route if set to true.",
    )
