import json
import logging

import requests
from django import db
from django.conf import settings
from django.contrib.gis.geos import GEOSGeometry, MultiPolygon, Polygon

from mobility_data.importers.utils import (
    get_or_create_content_type_from_config,
    log_imported_message,
    MobileUnitDataBase,
    save_to_database,
)

logger = logging.getLogger("mobility_data")

CONTENT_TYPE_NAME = "PaymentZone"
TIMEOUT = 30
MAX_PAGES = 50
# Keys of the extra data provided by the former direct WFS import. Keys
# missing from the API are stored as None to keep the data shape unchanged.
EXTRA_KEYS = [
    "Lisatieto",
    "maksullisuus_arki",
    "maksullisuus_lauantai",
    "maksullisuus_sunnuntai",
    "maksuvyohyke",
    "maksuvyohykehinta",
    "paatosdiaari",
    "paatospykala",
]


class PaymentZone(MobileUnitDataBase):
    def __init__(self, feature):
        super().__init__()
        geometry = GEOSGeometry(json.dumps(feature["geometry"]), srid=4326)
        if isinstance(geometry, Polygon):
            geometry = MultiPolygon(geometry, srid=4326)
        if not isinstance(geometry, MultiPolygon) or geometry.empty:
            raise ValueError(f"Invalid payment zone geometry: {feature}")
        geometry.transform(settings.DEFAULT_SRID)
        self.geometry = geometry
        extra = feature["properties"].get("extra") or {}
        self.extra = {key: extra.get(key) for key in EXTRA_KEYS}
        if not self.extra["maksuvyohyke"]:
            self.extra["maksuvyohyke"] = feature["properties"].get("code")


def fetch_features(url=None, session=None):
    """Fetch all payment zone features. Raises on any failure, so that a
    partial or broken response can never be used to replace existing data."""
    session = session or requests
    url = url or settings.PARKKIHUBI_PUBLIC_API_URL.rstrip("/") + "/payment_zone/"
    features = []
    seen_urls = set()
    while url:
        if url in seen_urls or len(seen_urls) >= MAX_PAGES:
            raise ValueError("Parkkihubi pagination does not terminate.")
        seen_urls.add(url)
        response = session.get(url, timeout=TIMEOUT)
        response.raise_for_status()
        data = response.json()
        if data["results"].get("type") != "FeatureCollection":
            raise ValueError("Unexpected Parkkihubi response format.")
        features.extend(data["results"]["features"])
        url = data.get("next")
    if len(features) != data["count"]:
        raise ValueError(
            f"Incomplete Parkkihubi response: {len(features)} of {data['count']}."
        )
    return features


@db.transaction.atomic
def import_payment_zones(url=None, session=None, logger=logger):
    features = fetch_features(url, session)
    if not features:
        raise ValueError("Parkkihubi returned no payment zones, keeping existing data.")
    objects = [PaymentZone(feature) for feature in features]
    content_type = get_or_create_content_type_from_config(CONTENT_TYPE_NAME)
    num_created, num_deleted = save_to_database(objects, content_type, logger)
    log_imported_message(logger, content_type, num_created, num_deleted)
    return num_created, num_deleted
