from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from maintenance.cache import (
    bump_unit_maintenance_cache_version,
    get_unit_maintenance_cache_prefix,
    get_unit_maintenance_fingerprint,
    invalidate_if_changed,
)
from maintenance.models import UnitMaintenance


@pytest.fixture(autouse=True)
def locmem_cache(settings):
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    cache.clear()
    yield
    cache.clear()


def test_bump_invalidates_only_affected_prefixes():
    ski = get_unit_maintenance_cache_prefix("SKI_TRAIL")
    ice = get_unit_maintenance_cache_prefix("ice_track")
    all_targets = get_unit_maintenance_cache_prefix(None)
    other = get_unit_maintenance_cache_prefix("SOMETHING")
    bump_unit_maintenance_cache_version("ICE_TRACK")
    assert get_unit_maintenance_cache_prefix("SKI_TRAIL") == ski
    assert get_unit_maintenance_cache_prefix("ice_track") != ice
    assert get_unit_maintenance_cache_prefix(None) != all_targets
    assert get_unit_maintenance_cache_prefix("SOMETHING") == other


@pytest.mark.django_db
def test_invalidate_only_when_data_changed():
    um = UnitMaintenance.objects.create(
        target=UnitMaintenance.ICE_TRACK,
        condition=UnitMaintenance.USABLE,
        last_imported_time=timezone.now(),
    )
    before = get_unit_maintenance_fingerprint(UnitMaintenance.ICE_TRACK)
    prefix = get_unit_maintenance_cache_prefix("ICE_TRACK")

    # Re-import without data changes only touches last_imported_time
    um.last_imported_time = timezone.now()
    um.save()
    assert invalidate_if_changed(UnitMaintenance.ICE_TRACK, before) is False
    assert get_unit_maintenance_cache_prefix("ICE_TRACK") == prefix

    um.condition = UnitMaintenance.UNUSABLE
    um.save()
    assert invalidate_if_changed(UnitMaintenance.ICE_TRACK, before) is True
    assert get_unit_maintenance_cache_prefix("ICE_TRACK") != prefix


@pytest.mark.django_db
def test_task_invalidates_cache_only_for_changed_target():
    from maintenance import tasks

    UnitMaintenance.objects.create(
        target=UnitMaintenance.SKI_TRAIL,
        condition=UnitMaintenance.USABLE,
        last_imported_time=datetime(2026, 1, 1, tzinfo=dt_timezone.utc),
    )
    ski = get_unit_maintenance_cache_prefix("SKI_TRAIL")
    ice = get_unit_maintenance_cache_prefix("ICE_TRACK")

    def change_ski_data(*args, **kwargs):
        UnitMaintenance.objects.update(condition=UnitMaintenance.UNUSABLE)
        return '{"created": 0, "updated": 1}'

    with patch.object(tasks.management, "call_command", side_effect=change_ski_data):
        result = tasks.import_ski_trails_maintenance_history()
    assert result["cache_invalidated"] is True
    assert get_unit_maintenance_cache_prefix("SKI_TRAIL") != ski
    assert get_unit_maintenance_cache_prefix("ICE_TRACK") == ice

    with patch.object(tasks.management, "call_command", return_value='{"created": 0}'):
        result = tasks.import_ice_tracks_maintenance_history()
    assert result["cache_invalidated"] is False
    assert get_unit_maintenance_cache_prefix("ICE_TRACK") == ice
