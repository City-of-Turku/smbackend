from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.gis.geos import Point, Polygon
from django.utils import timezone

from mobility_data.importers.accessibility_area_sites import (
    add_site_locations,
    edit_distance,
    get_name_stems,
    merge_site_configs,
    name_matches,
    SiteLocationError,
)
from mobility_data.importers.foli_stops import FoliStop
from mobility_data.importers.utils import get_municipality_name
from mobility_data.importers.wfs import MobilityData
from services.models import Unit

SITES_MODULE = "mobility_data.importers.accessibility_area_sites"

# Centers of the test sites in ETRS-TM35FIN (settings.DEFAULT_SRID).
HEPOKULTA = (238000, 6711000)
KASTU = (240000, 6713000)
KARHUNAUKIO = (242000, 6715000)
SKANSSI = (244000, 6709000)


def square(center, half_size):
    x, y = center
    return Polygon(
        (
            (x - half_size, y - half_size),
            (x + half_size, y - half_size),
            (x + half_size, y + half_size),
            (x - half_size, y + half_size),
            (x - half_size, y - half_size),
        ),
        srid=settings.DEFAULT_SRID,
    )


def area(name, center, half_size, minutes, kohde_id=None):
    obj = MobilityData()
    obj.name["fi"] = name
    obj.geometry = square(center, half_size)
    obj.extra = {"minuutit": minutes, "kulkumuoto": "kävely"}
    if kohde_id is not None:
        obj.extra["kohde_ID"] = kohde_id
    return obj


def create_unit(unit_id, name_fi, center, offset=(0, 0), name_sv=None, public=True):
    return Unit.objects.create(
        public=public,
        id=unit_id,
        name=name_fi,
        name_fi=name_fi,
        name_sv=name_sv or name_fi,
        name_en=name_fi,
        last_modified_time=timezone.now(),
        provider_type=1,
        location=Point(
            center[0] + offset[0], center[1] + offset[1], srid=settings.DEFAULT_SRID
        ),
    )


def to_wgs84(center, offset=(0, 0)):
    point = Point(
        center[0] + offset[0], center[1] + offset[1], srid=settings.DEFAULT_SRID
    )
    point.transform(4326)
    return point


def foli_stop(name, stop_code, center, offset=(0, 0)):
    point = to_wgs84(center, offset)
    return FoliStop(
        {
            "stop_name": name,
            "stop_lat": point.y,
            "stop_lon": point.x,
            "stop_code": stop_code,
            "wheelchair_boarding": 0,
        }
    )


def units_config(overrides=None):
    return {
        "content_type_name": "SchoolAndKindergartenAccessibilityArea",
        "site_locations": {"source": "units", "overrides": overrides},
    }


def stops_config():
    return {
        "content_type_name": "BusStopAccessibilityAreaWalking",
        "site_locations": {"source": "foli_stops"},
    }


def test_name_helpers():
    assert get_name_stems("Moikoisten päiväkoti") == ["moikoiste", "päiväkoti"]
    assert get_name_stems("Luolavuoren koulu, Ruiskadun yksikkö") == [
        "luolavuore",
        "koulu",
    ]
    assert get_name_stems("Port Arthurin päiväkoti") == ["port", "arthuri", "päiväkoti"]
    # Short words and type words are not required.
    stems = get_name_stems("Kärsämäen koulu ja päiväkoti")
    assert name_matches(stems, "kärsämäen koulu")
    assert not name_matches(stems, "kuloisten koulu ja päiväkoti")
    assert edit_distance("jakon bremerin katu", "jakob bremerin katu") == 1
    assert edit_distance("kauppatori", "kauppatori a1") == 3


@pytest.mark.django_db
def test_site_unit_by_id_and_by_name():
    # Inside the largest area but outside the smallest one.
    create_unit(97, "Hepokullan koulu", HEPOKULTA, offset=(300, 0))
    create_unit(
        400142,
        "Pyöräpysäköinti Kastun päiväkoti",
        KASTU,
        name_sv="Cykelparkering Kastun päiväkoti",
    )
    create_unit(1400, "Kastun päiväkoti (Pyörämäentie 4)", KASTU, offset=(20, 20))
    # Closer to the center, but not public (removed from the service map).
    create_unit(1402, "Kastun päiväkoti", KASTU, offset=(5, 5), public=False)
    # Same name but outside the area.
    create_unit(1401, "Kastun päiväkoti", KASTU, offset=(3000, 0))
    create_unit(306, "Karhunaukion päiväkoti (Karhunaukio 1)", KARHUNAUKIO)
    create_unit(226, "Skanssin nuorisotila", SKANSSI)

    objects = [
        area("Hepokullan koulu", HEPOKULTA, 400, 10, kohde_id=97),
        area("Hepokullan koulu", HEPOKULTA, 200, 5, kohde_id=97),
        area("Kastun päiväkoti", KASTU, 300, 10, kohde_id=0),
        area("Karhunaukion koulu", KARHUNAUKIO, 300, 15, kohde_id=0),
        area("Skanssi", SKANSSI, 300, 10, kohde_id=0),
    ]
    with patch(f"{SITES_MODULE}.logger") as logger:
        add_site_locations(objects, units_config())

    # The id of the data is used if the unit is inside the largest area of the site.
    hepokulta = objects[0].extra["site_locations"]
    assert [location["unit_id"] for location in hepokulta] == [97]
    assert objects[1].extra["site_locations"] == hepokulta
    expected = to_wgs84(HEPOKULTA, offset=(300, 0))
    assert hepokulta[0]["lat"] == pytest.approx(expected.y, abs=1e-5)
    assert hepokulta[0]["lon"] == pytest.approx(expected.x, abs=1e-5)
    assert hepokulta[0]["name"] == "Hepokullan koulu"

    # Bicycle parking is skipped also by its Swedish name, and the unit outside the area and
    # the unit that is not public are not used.
    assert [location["unit_id"] for location in objects[2].extra["site_locations"]] == [
        1400
    ]

    # A kindergarten is not used for a school, and a youth center has no type.
    assert objects[3].extra["site_locations"] == []
    assert objects[4].extra["site_locations"] == []
    logger.warning.assert_called_once()
    assert "Karhunaukion koulu, Skanssi" in logger.warning.call_args[0][0]


@pytest.mark.django_db
def test_site_unit_id_and_name_mismatch():
    # The id of the data is another unit far away.
    create_unit(98, "Skanssin nuorisotila", SKANSSI)
    create_unit(1500, "Hepokullan koulu (Suikkilantie 1)", HEPOKULTA, offset=(20, 0))
    # Same first word but another school.
    create_unit(1600, "Turun Steiner-koulu", KARHUNAUKIO, offset=(10, 0))
    create_unit(1601, "Turun normaalikoulu (Kaskenkatu 3)", KARHUNAUKIO, offset=(50, 0))
    # Only the other school inside the area.
    create_unit(1700, "Turun Steiner-koulu (Kurjenmäki)", KASTU)
    create_unit(1800, "Daghem Port Arthur", SKANSSI, offset=(0, 4000))

    objects = [
        area("Hepokullan koulu", HEPOKULTA, 300, 10, kohde_id=98),
        area("Turun normaalikoulu", KARHUNAUKIO, 300, 10, kohde_id=0),
        area("Turun normaalikoulu, Kurjenmäen yksikkö", KASTU, 300, 10, kohde_id=0),
        area("Port Arthurin päiväkoti", (SKANSSI[0], SKANSSI[1] + 4000), 300, 10),
    ]
    with patch(f"{SITES_MODULE}.logger"):
        add_site_locations(objects, units_config())

    assert [obj.extra["site_locations"][0]["unit_id"] for obj in objects[:2]] == [
        1500,
        1601,
    ]
    assert objects[2].extra["site_locations"] == []
    assert objects[3].extra["site_locations"][0]["unit_id"] == 1800


@pytest.mark.django_db
def test_sites_with_the_same_name():
    """
    Areas of different sites with the same name are separate sites, each with its own location,
    although the largest areas of both sites contain the other site.
    """
    stops = [
        foli_stop("Asema", "101", HEPOKULTA),
        foli_stop("Asema", "201", KASTU),
    ]
    objects = [
        area("Asema", KASTU, 2500, 10),
        area("Asema", HEPOKULTA, 2500, 10),
        area("Asema", HEPOKULTA, 300, 5),
        area("Asema", KASTU, 300, 5),
        area("Suikkilantie", SKANSSI, 300, 5),
    ]
    with patch(f"{SITES_MODULE}.get_foli_stops", return_value=stops):
        add_site_locations(objects, stops_config())

    # Hepokulta is west of Kastu, so it is the first one.
    assert [obj.extra["site_id"] for obj in objects] == [
        "Asema (2)",
        "Asema (1)",
        "Asema (1)",
        "Asema (2)",
        "Suikkilantie",
    ]
    assert [
        [location["stop_codes"] for location in obj.extra["site_locations"]]
        for obj in objects[:4]
    ] == [[["201"]], [["101"]], [["101"]], [["201"]]]


@pytest.mark.django_db
def test_site_ids_shared_by_content_types():
    """
    The cycling areas of two bus stops with the same name both contain the other stop, so alone they would
    be one site. Grouped with the walking areas in one pass, they get the same site ids as the walking areas.
    """
    stops = [
        foli_stop("Asema", "101", HEPOKULTA),
        foli_stop("Asema", "201", KASTU),
    ]

    cycling = [area("Asema", KASTU, 2500, 5), area("Asema", HEPOKULTA, 2500, 5)]
    with patch(f"{SITES_MODULE}.get_foli_stops", return_value=stops):
        add_site_locations(cycling, stops_config())
    assert [obj.extra["site_id"] for obj in cycling] == ["Asema", "Asema"]

    walking = [area("Asema", HEPOKULTA, 300, 5), area("Asema", KASTU, 300, 5)]
    cycling = [area("Asema", KASTU, 2500, 5), area("Asema", HEPOKULTA, 2500, 5)]
    configs = [
        {**stops_config(), "content_type_name": name}
        for name in (
            "BusStopAccessibilityAreaWalking",
            "BusStopAccessibilityAreaCycling",
        )
    ]
    with patch(f"{SITES_MODULE}.get_foli_stops", return_value=stops):
        add_site_locations(walking + cycling, merge_site_configs(configs))
    # Hepokulta is west of Kastu, so it is the first one.
    assert [obj.extra["site_id"] for obj in walking] == ["Asema (1)", "Asema (2)"]
    assert [obj.extra["site_id"] for obj in cycling] == ["Asema (2)", "Asema (1)"]
    assert [
        [location["stop_codes"] for location in obj.extra["site_locations"]]
        for obj in cycling
    ] == [[["201"]], [["101"]]]


def test_merge_site_configs():
    walking = {
        "content_type_name": "Walking",
        "site_locations": {
            "source": "foli_stops",
            "overrides": {"Asema": {"lat": 60.45, "lon": 22.3}},
        },
    }
    cycling = {
        "content_type_name": "Cycling",
        "site_locations": {
            "source": "foli_stops",
            "overrides": {"Kohmo": {"lat": 60.5, "lon": 22.2}},
            "shared_with": ["Walking"],
        },
    }
    assert merge_site_configs([walking, cycling]) == {
        "content_type_name": "Walking, Cycling",
        "site_locations": {
            "source": "foli_stops",
            "overrides": {
                "Asema": {"lat": 60.45, "lon": 22.3},
                "Kohmo": {"lat": 60.5, "lon": 22.2},
            },
        },
    }
    units = {**cycling, "site_locations": {"source": "units"}}
    with pytest.raises(SiteLocationError, match="same site_locations source"):
        merge_site_configs([walking, units])


def test_unknown_source():
    objects = [area("Suikkilantie", HEPOKULTA, 300, 5)]
    config = {**stops_config(), "site_locations": {"source": "foli_stop"}}
    with pytest.raises(SiteLocationError, match="unknown site_locations source"):
        add_site_locations(objects, config)
    assert "site_id" not in objects[0].extra


@pytest.mark.django_db
def test_site_ids_by_municipality(administrative_division_geometry):
    """Sites sharing a name are identified by the municipality, and overrides use the site id."""
    # Cached by point, other tests use the same points without municipalities.
    get_municipality_name.cache_clear()
    outside_turku = (250000, 6705000)
    stops = [
        foli_stop("Asema", "101", HEPOKULTA),
        foli_stop("Asema", "201", KASTU),
        foli_stop("Asema", "301", outside_turku),
    ]
    objects = [
        area("Asema", HEPOKULTA, 300, 5),
        area("Asema", KASTU, 300, 5),
        area("Asema", outside_turku, 300, 5),
    ]
    overrides = {"Asema (Turku 2)": {"lat": 60.45, "lon": 22.3}}
    config = {
        **stops_config(),
        "site_locations": {"source": "foli_stops", "overrides": overrides},
    }
    with patch(f"{SITES_MODULE}.get_foli_stops", return_value=stops):
        add_site_locations(objects, config)

    assert [obj.extra["site_id"] for obj in objects] == [
        "Asema (Turku 1)",
        "Asema (Turku 2)",
        "Asema (1)",
    ]
    assert objects[0].extra["site_locations"][0]["stop_codes"] == ["101"]
    # The override is used only for the site of its id, with the name of the site.
    assert objects[1].extra["site_locations"] == [
        {"name": "Asema", "lat": 60.45, "lon": 22.3}
    ]
    assert objects[2].extra["site_locations"][0]["stop_codes"] == ["301"]


@pytest.mark.django_db
def test_stops_fetched_once_per_cache():
    cache = {}
    with patch(f"{SITES_MODULE}.get_foli_stops", return_value=[]) as get_stops:
        add_site_locations(
            [area("Suikkilantie", HEPOKULTA, 300, 5)], stops_config(), cache
        )
        add_site_locations(
            [area("Suikkilantie", HEPOKULTA, 300, 5)], stops_config(), cache
        )
    get_stops.assert_called_once()


@pytest.mark.django_db
def test_site_unit_overrides():
    create_unit(306, "Karhunaukion päiväkoti (Karhunaukio 1)", KARHUNAUKIO)
    objects = [
        area("Karhunaukion koulu", KARHUNAUKIO, 300, 15, kohde_id=0),
        area("Skanssi", SKANSSI, 300, 10, kohde_id=0),
    ]
    overrides = {
        "Karhunaukion koulu": {"unit_id": 306},
        "Skanssi": {"lat": 60.43, "lon": 22.33, "name": "Skanssin koulu"},
    }
    add_site_locations(objects, units_config(overrides))

    assert objects[0].extra["site_locations"][0]["unit_id"] == 306
    assert objects[1].extra["site_locations"] == [
        {"name": "Skanssin koulu", "lat": 60.43, "lon": 22.33}
    ]


@pytest.mark.django_db
def test_site_unit_overrides_not_found():
    # Inside the areas, but the overrides are used instead.
    create_unit(306, "Karhunaukion koulu", KARHUNAUKIO)
    create_unit(226, "Skanssin koulu", SKANSSI)
    objects = [
        area("Karhunaukion koulu", KARHUNAUKIO, 300, 15, kohde_id=0),
        area("Skanssin koulu", SKANSSI, 300, 10, kohde_id=0),
    ]
    overrides = {
        "Karhunaukion koulu": {"unit_id": 99999},
        "Skanssin koulu": {"lat": 60.43},
    }
    with patch(f"{SITES_MODULE}.logger") as logger:
        add_site_locations(objects, units_config(overrides))

    assert objects[0].extra["site_locations"] == []
    assert objects[1].extra["site_locations"] == []
    messages = [call[0][0] for call in logger.warning.call_args_list]
    assert any("Unit 99999" in message for message in messages)
    assert any(
        "Invalid override of 'Skanssin koulu'" in message for message in messages
    )


@pytest.mark.django_db
def test_site_unit_id_not_found():
    create_unit(1500, "Hepokullan koulu", HEPOKULTA, offset=(20, 0))
    objects = [
        # The unit of the id does not exist, the unit is found by the name.
        area("Hepokullan koulu", HEPOKULTA, 300, 10, kohde_id=99999),
        # No units inside the area.
        area("Kastun koulu", KASTU, 300, 10, kohde_id=0),
        # Areas without a name are not grouped into sites.
        area("", SKANSSI, 300, 10),
    ]
    with patch(f"{SITES_MODULE}.logger"):
        add_site_locations(objects, units_config())

    assert objects[0].extra["site_locations"][0]["unit_id"] == 1500
    assert objects[1].extra["site_locations"] == []
    assert "site_id" not in objects[2].extra


@pytest.mark.django_db
def test_site_stops():
    stops = [
        foli_stop("Suikkilantie", "101", HEPOKULTA, offset=(-30, 0)),
        foli_stop("Suikkilantie", "102", HEPOKULTA, offset=(30, 0)),
        # Same name but outside the area of the site.
        foli_stop("Suikkilantie", "103", HEPOKULTA, offset=(3000, 0)),
        foli_stop("Jakob Bremerin katu", "201", KASTU),
        foli_stop("Kauppatori A1", "301", KARHUNAUKIO, offset=(-100, 0)),
        foli_stop("Kauppatori B2", "302", KARHUNAUKIO, offset=(100, 0)),
        foli_stop("Kauppahalli", "303", KARHUNAUKIO, offset=(0, 100)),
        foli_stop("Pikisaari", "401", SKANSSI),
    ]
    objects = [
        area("Suikkilantie", HEPOKULTA, 300, 5),
        area("Jakon Bremerin katu", KASTU, 300, 5),
        area("Kauppatori", KARHUNAUKIO, 300, 5),
        area("Logomo", SKANSSI, 300, 5),
    ]
    with patch(f"{SITES_MODULE}.get_foli_stops", return_value=stops):
        add_site_locations(objects, stops_config())

    assert [
        location["stop_codes"] for location in objects[0].extra["site_locations"]
    ] == [["101"], ["102"]]
    assert objects[1].extra["site_locations"][0]["name"] == "Jakob Bremerin katu"

    # Platforms of a terminal are one location in the middle of them.
    [terminal] = objects[2].extra["site_locations"]
    assert terminal["name"] == "Kauppatori"
    assert terminal["stop_codes"] == ["301", "302"]
    expected = to_wgs84(KARHUNAUKIO)
    assert terminal["lat"] == pytest.approx(expected.y, abs=1e-5)
    assert terminal["lon"] == pytest.approx(expected.x, abs=1e-5)

    assert objects[3].extra["site_locations"] == []


@pytest.mark.django_db
def test_site_stops_fetch_fails():
    cache = {}
    objects = [area("Suikkilantie", HEPOKULTA, 300, 5)]
    with patch(
        f"{SITES_MODULE}.get_foli_stops", side_effect=AssertionError("status code: 500")
    ) as get_stops:
        with pytest.raises(SiteLocationError, match="status code: 500"):
            add_site_locations(objects, stops_config(), cache)
        # The failure is cached, the stops are not fetched again for the other content type.
        with pytest.raises(SiteLocationError):
            add_site_locations(objects, stops_config(), cache)
    get_stops.assert_called_once()
    assert "site_locations" not in objects[0].extra
