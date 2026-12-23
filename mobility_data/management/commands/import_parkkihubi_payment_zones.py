from django.core.management import BaseCommand, CommandError

from mobility_data.importers.parkkihubi_payment_zones import import_payment_zones


class Command(BaseCommand):
    help = "Import payment zones from the Parkkihubi Public API."

    def add_arguments(self, parser):
        parser.add_argument("--url", help="Override the payment_zone endpoint URL.")

    def handle(self, *args, **options):
        try:
            import_payment_zones(url=options["url"])
        except Exception as ex:
            raise CommandError(f"Payment zone import failed: {ex}") from ex
