import json
import logging
from datetime import timedelta
from unittest.mock import patch

import pytest

from maintenance.models import SPORT_NAMES_UNIT_EXTRA_KEY, UnitMaintenance

from .utils import get_ski_trails_maintenance_history_mock_data


def test_parse_trilingual_name():
    from maintenance.management.commands.utils import parse_trilingual_name

    assert parse_trilingual_name(None) == ("", "", "")
    assert parse_trilingual_name("  ") == ("", "", "")
    assert parse_trilingual_name("Yksi") == ("Yksi", "Yksi", "Yksi")
    assert parse_trilingual_name("fi|sv") == ("fi", "sv", "fi")
    assert parse_trilingual_name("fi|sv|en") == ("fi", "sv", "en")


def test_sanitize_maintenance_condition_note():
    from maintenance.management.commands.utils import (
        sanitize_maintenance_condition_note,
    )

    assert sanitize_maintenance_condition_note(None) is None
    assert sanitize_maintenance_condition_note("") is None
    assert sanitize_maintenance_condition_note("null") is None
    assert sanitize_maintenance_condition_note("NULL") is None
    assert sanitize_maintenance_condition_note(" null ") is None
    assert (
        sanitize_maintenance_condition_note("null<attention>null</attention>") is None
    )
    assert sanitize_maintenance_condition_note("null<attention>3</attention>") is None
    assert (
        sanitize_maintenance_condition_note("Hiekkaa ladulla<attention>3</attention>")
        == "Hiekkaa ladulla"
    )
    assert sanitize_maintenance_condition_note("Latu ok") == "Latu ok"
    assert sanitize_maintenance_condition_note("annulloida") == "annulloida"


def test_merge_ski_trail_unit_description_condition_note_json_null():
    from maintenance.management.commands.utils import merge_ski_trail_unit_description

    out = merge_ski_trail_unit_description(
        None, condition_note="null<attention>null</attention>"
    )
    assert json.loads(out)["condition_note"] is None


def test_merge_ski_trail_unit_description_sanitizes_stored_note_without_overwrite():
    from maintenance.management.commands.utils import merge_ski_trail_unit_description

    existing = json.dumps(
        {
            "length": "1",
            "lights": "",
            "condition_note": "null<attention>null</attention>",
        }
    )
    out = merge_ski_trail_unit_description(existing, condition_note=None)
    data = json.loads(out)
    assert data["condition_note"] is None
    assert data["length"] == "1"


@pytest.mark.django_db(transaction=True)
@patch("maintenance.management.commands.utils.get_json_data")
def test_ski_maintenance_does_not_overwrite_trilingual_names(
    get_json_data_mock, unit_maintenance_geometries
):
    """Ski geometry import owns piped names; maintenance must not replace sv/en."""
    from django.utils import timezone

    from maintenance.management.commands.import_ski_trails_maintenance_history import (
        save_maintenance_history,
    )
    from maintenance.management.commands.utils import (
        apply_sport_facility_trilingual_names,
    )
    from services.models import Unit

    unit = Unit(id=100863, last_modified_time=timezone.now())
    apply_sport_facility_trilingual_names(unit, "FiOnly", "SvOnly", "EnOnly")
    unit.save()

    json_data = get_ski_trails_maintenance_history_mock_data()
    get_json_data_mock.return_value = json_data
    save_maintenance_history(get_json_data_mock.return_value)

    unit.refresh_from_db()
    assert unit.name_fi == "FiOnly"
    assert unit.name_sv == "SvOnly"
    assert unit.name_en == "EnOnly"
    assert unit.extra[SPORT_NAMES_UNIT_EXTRA_KEY] == {
        "fi": "FiOnly",
        "sv": "SvOnly",
        "en": "EnOnly",
    }


@pytest.mark.django_db(transaction=True)
@patch("maintenance.management.commands.utils.get_json_data")
def test_import_ski_trails_maintenance_history(
    get_json_data_mock, unit_maintenance_geometries, units
):
    from maintenance.management.commands.import_ski_trails_maintenance_history import (
        save_maintenance_history,
    )

    json_data = get_ski_trails_maintenance_history_mock_data()
    get_json_data_mock.return_value = json_data
    save_maintenance_history(get_json_data_mock.return_value)
    # Mock data: 5 features total
    #  - missing date (days_ago=1, no date field) → skipped
    #  - invalid date format (days_ago=1) → skipped
    #  - invalid location_id → skipped (geometry not found)
    #  - geometry_id 863, days_ago=2 → UnitMaintenance with maintained_at set
    #  - geometry_id 864, days_ago=30 (API cap) → UnitMaintenance with maintained_at=None
    assert len(json_data["features"]) == 5
    assert UnitMaintenance.objects.count() == 2

    # --- geometry_id 863: recent real maintenance ---
    um_863 = UnitMaintenance.objects.get(geometries__geometry_id=863)
    unit_maintenance_geometry = unit_maintenance_geometries.get(geometry_id=863)
    assert unit_maintenance_geometry.unit_maintenance == um_863
    assert um_863.geometries.count() == 1
    assert um_863.geometries.first().geometry_id == 863

    # geometry_id 863 -> unit_id 100863
    assert um_863.unit.id == 100863
    assert um_863.unit.name == "Oriketo-Räntämäki"
    assert um_863.unit.name_fi == "Oriketo-Räntämäki"
    assert um_863.unit.name_sv == "Oriketo-Räntämäki"
    assert um_863.unit.name_en == "Oriketo-Räntämäki"
    assert um_863.unit.extra[SPORT_NAMES_UNIT_EXTRA_KEY] == {
        "fi": "Oriketo-Räntämäki",
        "sv": "Oriketo-Räntämäki",
        "en": "Oriketo-Räntämäki",
    }
    desc = json.loads(um_863.unit.description)
    assert desc == {
        "length": "1,5",
        "lights": "6-22",
        "condition_note": "Latu ok",
        "condition_attention": 2,
    }
    assert um_863.target == UnitMaintenance.SKI_TRAIL
    # Condition should be USABLE since mock data has 'conditioned': 1
    assert um_863.condition == UnitMaintenance.USABLE
    # days_ago=2 → real date, maintained_at should be set
    assert um_863.maintained_at is not None

    # --- geometry_id 864: days_ago=30 (API cap) → maintained_at must be None ---
    um_864 = UnitMaintenance.objects.get(geometries__geometry_id=864)
    assert um_864.target == UnitMaintenance.SKI_TRAIL
    # Mock data has 'conditioned': 2, but no recent maintenance overrides it
    assert um_864.condition == UnitMaintenance.UNUSABLE
    assert um_864.maintained_at is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "days_ago,conditioned,expected",
    [
        (30, 2, UnitMaintenance.UNUSABLE),
        (30, 1, UnitMaintenance.UNUSABLE),
        (2, 2, UnitMaintenance.FAIRLY_USABLE),
        (2, 1, UnitMaintenance.USABLE),
        (2, 0, UnitMaintenance.UNUSABLE),
        (2, None, UnitMaintenance.UNDEFINED),
        (2, 5, UnitMaintenance.UNDEFINED),
    ],
)
def test_ski_maintenance_condition_mapping(
    unit_maintenance_geometries, units, days_ago, conditioned, expected
):
    from maintenance.management.commands.import_ski_trails_maintenance_history import (
        save_maintenance_history,
    )

    properties = {
        "date": "2024-08-26 11:56",
        "location_id": 863,
        "name": "Oriketo-Räntämäki",
        "days_ago": days_ago,
        "conditioned": conditioned,
    }
    save_maintenance_history(
        {"features": [{"type": "Feature", "properties": properties}]}
    )
    assert (
        UnitMaintenance.objects.get(geometries__geometry_id=863).condition == expected
    )


@pytest.mark.django_db(transaction=True)
def test_ski_trails_import_summary_and_errors():
    from maintenance.management.commands.import_ski_trails_maintenance_history import (
        save_maintenance_history,
    )

    summary = save_maintenance_history({"features": []})
    assert summary["created"] == 0 and summary["deleted"] == 0
    for invalid in ({}, {"features": None}, []):
        with pytest.raises(ValueError):
            save_maintenance_history(invalid)


@patch("maintenance.management.commands.utils.requests.get")
def test_get_json_data_raise_on_error(get_mock):
    import requests

    from maintenance.management.commands.utils import get_json_data

    response = requests.Response()
    response.status_code = 403
    get_mock.return_value = response
    assert get_json_data("http://example.com") == {}
    with pytest.raises(requests.HTTPError):
        get_json_data("http://example.com", raise_on_error=True)


@patch("maintenance.management.commands.utils.requests.get")
def test_get_json_data_sends_paikannuspalvelu_headers(get_mock, settings, caplog):
    import requests

    from maintenance.management.commands.utils import get_json_data

    settings.SERVICEMAP_BASE_URL = "https://example.turku.fi"
    response = requests.Response()
    response.status_code = 200
    response.reason = "OK"
    response._content = b'{"features": []}'
    response.url = "https://api.paikannuspalvelu.fi/v1/public/track/?data_key=secret"
    response.elapsed = timedelta(milliseconds=5)
    response.request = requests.Request("GET", response.url).prepare()
    get_mock.return_value = response
    with caplog.at_level(logging.DEBUG, logger="maintenance"):
        get_json_data("https://api.paikannuspalvelu.fi/v1/public/track/")
    assert "HTTP request: GET" in caplog.text and "secret" not in caplog.text
    get_json_data("https://example.com/other")
    assert get_mock.call_count == 2
    assert get_mock.call_args_list[0].kwargs["headers"] == {
        "User-Agent": "Palvelukartta (https://example.turku.fi)",
        "Referer": "https://example.turku.fi/",
    }
    assert get_mock.call_args_list[1].kwargs["headers"] is None


def test_mask_url_secrets_and_headers():
    from maintenance.management.commands.utils import mask_headers, mask_url_secrets

    masked = mask_url_secrets(
        "https://api.paikannuspalvelu.fi/v1/x/?data_key=abc123&format=geojson"
    )
    assert "abc123" not in masked and "format=geojson" in masked
    assert mask_headers({"Authorization": "x", "Referer": "r"}) == {
        "Authorization": "***",
        "Referer": "r",
    }


def test_parse_condition_attention():
    from maintenance.management.commands.utils import parse_condition_attention

    assert parse_condition_attention(None, 3) == 0
    assert parse_condition_attention("Latu ok", 3) == 0
    assert parse_condition_attention("null<attention>null</attention>", 3) == 0
    assert parse_condition_attention("Latu<attention>0</attention>", 3) == 0
    assert parse_condition_attention("Hiekkaa<attention>3</attention>", 3) == 3
    assert parse_condition_attention("<attention> 2 </attention>", 3) == 2
    # Out-of-range or non-numeric codes are ignored
    assert parse_condition_attention("x<attention>4</attention>", 3) == 0
    assert parse_condition_attention("x<attention>-1</attention>", 3) == 0
    assert parse_condition_attention("x<attention>abc</attention>", 3) == 0


def test_merge_descriptions_condition_attention():
    from maintenance.management.commands.utils import (
        merge_ice_track_unit_description,
        merge_ski_trail_unit_description,
    )

    ski = json.loads(
        merge_ski_trail_unit_description(
            None, condition_note="Jäinen<attention>2</attention>", condition_attention=2
        )
    )
    assert ski["condition_attention"] == 2
    assert ski["condition_note"] == "Jäinen"
    # Not provided: previous value is kept; 0 removes the key
    kept = json.loads(merge_ski_trail_unit_description(json.dumps(ski)))
    assert kept["condition_attention"] == 2
    cleared = json.loads(
        merge_ski_trail_unit_description(
            json.dumps(ski), condition_note="Ok", condition_attention=0
        )
    )
    assert "condition_attention" not in cleared

    ice = json.loads(
        merge_ice_track_unit_description(
            None, condition_note="Vettä<attention>2</attention>", condition_attention=2
        )
    )
    assert ice == {
        "condition_note": "Vettä",
        "description": "",
        "condition_attention": 2,
    }
