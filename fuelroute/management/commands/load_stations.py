"""Load data/stations.csv (built by prepare_data, committed to the repo) into the database."""
import csv

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from fuelroute.models import FuelStation


class Command(BaseCommand):
    help = "Load geocoded fuel stations from data/stations.csv (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument("--csv", default=str(settings.DATA_DIR / "stations.csv"))

    @transaction.atomic
    def handle(self, *args, **opts):
        with open(opts["csv"], newline="", encoding="utf-8") as fh:
            stations = [
                FuelStation(
                    opis_id=int(r["opis_id"]), name=r["name"], address=r["address"], city=r["city"],
                    state=r["state"], rack_id=int(r["rack_id"]) if r["rack_id"] else None, price=r["price"],
                    latitude=float(r["lat"]), longitude=float(r["lon"]), geocode_source=r["geocode_source"],
                )
                for r in csv.DictReader(fh)
            ]
        FuelStation.objects.all().delete()
        FuelStation.objects.bulk_create(stations, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(f"Loaded {len(stations):,} fuel stations."))
