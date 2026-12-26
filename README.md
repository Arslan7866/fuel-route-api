# Fuel Route Optimization API (Django)

A fast Django REST API that computes driving routes between any two locations in the United States, selects cost-optimal fuel stops along the route for a vehicle with a **500-mile maximum range** and **10 MPG** fuel economy, calculates the exact total fuel spend, and returns both a **GeoJSON FeatureCollection** and an **interactive Leaflet map**.

## Key Highlights

- **Latest stable stack**: Django 6.1.4 + Django REST Framework 3.18.3 (Python 3.13).
- **1 external API call per uncached route**: Uses the free public [OSRM](https://project-osrm.org/) driving route API (no API key required) with in-memory Django caching for repeat routes (0 external calls on cache hit).
- **Zero external geocoding calls for standard US inputs**: Bundles a compact offline US gazetteer (`data/us_cities.csv.gz` and `data/us_zips.csv.gz`, built from GeoNames US populated places and postal codes) supporting `"City, ST"`, `"City, State"`, 5-digit ZIP codes, and `"lat, lon"` coordinates, with automatic Nominatim fallback only for street-level addresses not matched locally.
- **100% US truckstop geocoding coverage**: `manage.py load_fuel_stations` cleans whitespace, filters out the 620 Canadian rows present in the raw CSV, deduplicates by `OPIS Truckstop ID` keeping the lowest valid retail price, and offline-geocodes **6,626 / 6,626 (100.00%)** unique US truckstops into SQLite in ~1.3 seconds.
- **Sub-25 ms internal processing**: Loads all 6,626 stations into an in-memory 0.5-degree spatial grid index for fast corridor filtering and projection onto the route polyline.

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

python manage.py migrate
python manage.py load_fuel_stations
python manage.py runserver
```

Run the test suite:

```bash
python manage.py test
```

## API Endpoints

### 1. Plan Optimal Fuel Route
- **`POST /api/route/`** (JSON body)
- **`GET /api/route/?start=New+York,+NY&finish=Los+Angeles,+CA`**

**Request Body (`POST`):**
```json
{
  "start": "New York, NY",
  "finish": "Los Angeles, CA"
}
```

Supported location formats (USA only):
- City & state: `"New York, NY"`, `"Los Angeles, California"`
- 5-digit US ZIP code: `"10001"`, `"90001"`
- Coordinates: `"40.7128, -74.0060"`
- Street address: `"1600 Pennsylvania Ave NW, Washington, DC 20500"`

Optional parameter: `"no_cache": true` to force a fresh OSRM call.

**Response Structure:**
- `route`: resolved start/finish coordinates, `total_distance_miles`, `estimated_duration_seconds`, `estimated_duration_human`, and vehicle specs (`max_range_miles: 500`, `mpg: 10`, `tank_capacity_gallons: 50`).
- `fuel_summary`: `total_stops`, `total_gallons`, `total_fuel_cost_usd`, `average_price_per_gallon`, `candidate_stations_considered`.
- `fuel_stops`: ordered list of optimal stops with `opis_id`, `name`, `address`, `city`, `state`, `latitude`, `longitude`, `mile_marker`, `distance_off_route_miles`, `retail_price_per_gallon`, `gallons_to_buy`, `cost_usd`.
- `map_url`: direct link to the interactive Leaflet map for the route.
- `map_geojson`: GeoJSON `FeatureCollection` containing the route `LineString` and `Point` features for start, finish, and every fuel stop.
- `metadata`: `external_api_calls`, `route_cache_hit`, `internal_processing_ms`, `response_time_ms`.

### 2. Interactive Route Map
- **`GET /api/route/map/?start=New+York,+NY&finish=Los+Angeles,+CA`**
  Returns an interactive Leaflet HTML page plotting the driving route polyline, start/finish markers, clickable fuel-stop markers with price/gallon/cost popups, and a summary panel.

### 3. Health Check
- **`GET /api/health/`**
  Returns `{"status": "ok", "stations_loaded": 6626}`.

## Refueling Algorithm & Tank Model

- **Vehicle parameters**: 500-mile max range, 10 MPG, 50-gallon tank capacity.
- **Full-trip fuel accounting**: Total gallons purchased across all stops equals `round(total_distance_miles / 10, 2)`, and `total_fuel_cost_usd` equals the exact sum of stop costs. Every mile driven is priced consistently.
- **Short routes (`<= 500 miles`)**: Selects the single cheapest station along the route corridor and purchases `total_distance_miles / 10` gallons there.
- **Multi-stop routes (`> 500 miles`)**:
  1. Anchors at the cheapest station near the origin (within 50 miles of start).
  2. Runs a lookahead minimum-cost refueling algorithm to the destination:
     - **Case A**: If a strictly cheaper station (or the destination) is reachable within tank range, buy only enough fuel to reach the first such station.
     - **Case B**: If the current station is the cheapest within reach, fill the tank to capacity (50 gallons) and drive to the lowest-priced reachable station ahead (preferring legs `>= 150 miles` when available to avoid tiny micro-stops).
  3. **Invariants guaranteed**: No consecutive leg (`start -> stop 1 -> ... -> finish`) exceeds 500 miles, and no single stop purchases more than 50 gallons.

## Measured Performance (Live OSRM)

| Route | Distance | Fuel Stops | Total Fuel Cost | External Calls | Internal Time | Total Time |
| --- | --- | --- | --- | --- | --- | --- |
| New York, NY -> Los Angeles, CA | 2,795.45 mi | 13 | $849.49 | 1 (0 cached) | 24.6 ms | 925 ms (29 ms cached) |
| Chicago, IL -> Miami, FL | 1,343.72 mi | 4 | $391.27 | 1 | 14.6 ms | 716 ms |
| Austin, TX -> Dallas, TX | 195.39 mi | 1 | $53.85 | 1 | 3.0 ms | 503 ms |

## Project Layout

```
config/
  settings.py                 # Django, DRF, cache, and vehicle configuration
  urls.py                     # Root URL routing
routing/
  models.py                   # FuelStation model with spatial & price indexes
  management/commands/
    load_fuel_stations.py     # Offline CSV cleaner, deduplicator, and geocoder
  services/
    geocoder.py               # Offline US city/ZIP/coord geocoder + USA validation
    osrm.py                   # Single-call OSRM client with Django cache
    spatial_index.py          # 0.5-deg in-memory grid + route corridor projection
    optimizer.py              # Lookahead minimum-cost refueling planner + GeoJSON
  views.py                    # REST API views + Leaflet map view
  templates/routing/map.html  # Interactive Leaflet route & fuel-stop map
  tests.py                    # Unit and integration test suite
data/
  fuel-prices-for-be-assessment.csv
  us_cities.csv.gz
  us_zips.csv.gz
postman_collection.json
LOOM_SCRIPT.md
```
