import hashlib
import json
import logging
import time

from django.core.cache import cache

from maintenance.models import (
    SPORT_NAMES_UNIT_EXTRA_KEY,
    UnitMaintenance,
    UnitMaintenanceGeometry,
)

logger = logging.getLogger("maintenance")

UNIT_MAINTENANCE_CACHE_TIMEOUT = 60 * 15
TARGETS = [UnitMaintenance.SKI_TRAIL, UnitMaintenance.ICE_TRACK]
# Unit fields shown in the unit_maintenance list (see UnitInfoSerializer)
UNIT_TRANSLATED_FIELDS = ["name", "street_address", "description"]
_VERSION_KEY = "maintenance:unit_maintenance_version:{target}"


def _get_version(target):
    return cache.get(_VERSION_KEY.format(target=target), 0)


def get_unit_maintenance_cache_prefix(target=None):
    """
    key_prefix for the cached unit_maintenance list. It contains the version of
    the requested target (or the versions of all targets when no target is
    given), so bumping a target's version invalidates only the cached responses
    that can contain that target's data.
    """
    target = (target or "").upper()
    if target in TARGETS:
        return f"unit_maintenance:{target}:{_get_version(target)}"
    if target:
        return f"unit_maintenance:{target}"
    versions = "-".join(str(_get_version(t)) for t in TARGETS)
    return f"unit_maintenance:ALL:{versions}"


def bump_unit_maintenance_cache_version(target):
    # A timestamp never repeats, so an evicted counter can't revive stale pages
    cache.set(_VERSION_KEY.format(target=target), time.time_ns(), None)


def get_unit_maintenance_fingerprint(target):
    """
    Hash of the data the unit_maintenance list exposes for the target, excluding
    last_imported_time which changes on every import.
    """
    digest = hashlib.sha256()
    unit_fields = [
        f"unit__{field}{suffix}"
        for field in UNIT_TRANSLATED_FIELDS
        for suffix in ("", "_fi", "_sv", "_en")
    ] + ["unit__address_zip", "unit__extra"]
    rows = UnitMaintenance.objects.filter(target=target).values_list(
        "id", "unit_id", "condition", "maintained_at", *unit_fields
    )
    for row in rows.order_by("id"):
        *fields, extra = row
        sport_names = (extra or {}).get(SPORT_NAMES_UNIT_EXTRA_KEY)
        digest.update(
            json.dumps([*fields, sport_names], sort_keys=True, default=str).encode()
        )
    geometries = (
        UnitMaintenanceGeometry.objects.filter(unit_maintenance__target=target)
        .order_by("id")
        .values_list("id", "geometry_id", "unit_maintenance_id")
    )
    for geometry in geometries:
        digest.update(json.dumps(geometry).encode())
    return digest.hexdigest()


def invalidate_if_changed(target, fingerprint_before):
    """
    Invalidate the cached unit_maintenance responses of the target if its data
    differs from fingerprint_before. Returns True if the cache was invalidated.
    Cache problems are logged and never fail the import.
    """
    try:
        if get_unit_maintenance_fingerprint(target) == fingerprint_before:
            return False
        bump_unit_maintenance_cache_version(target)
        logger.info(f"Invalidated cached unit_maintenance data for {target}")
        return True
    except Exception as exp:
        logger.error(f"Unable to invalidate unit_maintenance cache: {exp}")
        return False
