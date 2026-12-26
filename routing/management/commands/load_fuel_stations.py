from __future__ import annotations

import csv
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from routing.models import FuelStation
from routing.services.geocoder import US_STATES, get_gazetteer
from routing.services.spatial_index import get_spatial_index


class Command(BaseCommand):
    help = (
        "Load, clean, deduplicate, and offline-geocode US fuel stations from "
        "fuel-prices-for-be-assessment.csv into SQLite."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--csv",
            type=str,
            default=str(settings.FUEL_CSV_PATH),
            help="Path to the fuel prices CSV file.",
        )

    def handle(self, *args, **options) -> None:
        t0 = time.perf_counter()
        csv_path = Path(options["csv"])
        if not csv_path.exists():
            self.stderr.write(self.style.ERROR(f"CSV file not found: {csv_path}"))
            return

        gazetteer = get_gazetteer()
        gazetteer.ensure_loaded()

        total_rows = 0
        non_us_rows = 0
        invalid_rows = 0
        deduped = {}

        with csv_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                total_rows += 1
                try:
                    opis_id = int(row["OPIS Truckstop ID"].strip())
                    price = float(row["Retail Price"].strip())
                except (KeyError, ValueError, AttributeError):
                    invalid_rows += 1
                    continue

                if price <= 0:
                    invalid_rows += 1
                    continue

                state = (row.get("State") or "").strip().upper()
                if state not in US_STATES:
                    non_us_rows += 1
                    continue

                city = (row.get("City") or "").strip()
                name = (row.get("Truckstop Name") or "").strip()
                address = (row.get("Address") or "").strip()
                rack_raw = (row.get("Rack ID") or "").strip()
                rack_id = int(rack_raw) if rack_raw.isdigit() else None

                existing = deduped.get(opis_id)
                if existing is None or price < existing["retail_price"]:
                    deduped[opis_id] = {
                        "opis_id": opis_id,
                        "name": name,
                        "address": address,
                        "city": city,
                        "state": state,
                        "rack_id": rack_id,
                        "retail_price": price,
                    }

        stations_to_create = []
        unmatched = []
        for rec in deduped.values():
            coords = gazetteer.lookup_city_state(rec["city"], rec["state"])
            if coords is None:
                unmatched.append((rec["opis_id"], rec["city"], rec["state"]))
                continue
            lat, lon = coords
            stations_to_create.append(
                FuelStation(
                    opis_id=rec["opis_id"],
                    name=rec["name"],
                    address=rec["address"],
                    city=rec["city"],
                    state=rec["state"],
                    rack_id=rec["rack_id"],
                    retail_price=rec["retail_price"],
                    latitude=lat,
                    longitude=lon,
                )
            )

        with transaction.atomic():
            FuelStation.objects.all().delete()
            FuelStation.objects.bulk_create(stations_to_create, batch_size=1000)

        get_spatial_index().reload()
        elapsed = time.perf_counter() - t0
        us_unique = len(deduped)
        loaded = len(stations_to_create)
        pct = (loaded / us_unique * 100.0) if us_unique else 0.0

        self.stdout.write(
            self.style.SUCCESS(
                f"Loaded {loaded}/{us_unique} unique US fuel stations ({pct:.2f}% geocoded) "
                f"from {total_rows} CSV rows (skipped {non_us_rows} non-US rows, "
                f"{invalid_rows} invalid rows, {len(unmatched)} unmatched) in {elapsed:.2f}s."
            )
        )
