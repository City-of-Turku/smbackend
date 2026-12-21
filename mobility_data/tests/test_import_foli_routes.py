from unittest.mock import patch

import pytest
from django.contrib.gis.geos import LineString
from rest_framework.reverse import reverse

from mobility_data.importers.utils import (
    delete_mobile_units,
    get_or_create_content_type_from_config,
    save_to_database,
)
from mobility_data.models import ContentType, MobileUnit

from .utils import get_test_fixture_json_data

DATASET_URL = "https://data.foli.fi/gtfs/v0/20261216-205643/"


def get_fetch_json_side_effect(fixture_data):
    def fetch_json(url):
        if url == "https://data.foli.fi/gtfs/":
            return fixture_data["index"]
        path = url.removeprefix(DATASET_URL)
        if path == "routes":
            return fixture_data["routes"]
        if path == "trips/all":
            return fixture_data["trips"]
        if path.startswith("shapes/"):
            # Raises KeyError if a shape that is not needed is fetched.
            return fixture_data["shapes"][path.removeprefix("shapes/")]
        raise ValueError(f"Unexpected URL {url}")

    return fetch_json


def run_import(fetch_json_mock, fixture_data):
    """Runs the import with the fixture data, returns the results of the save."""
    from mobility_data.importers.foli_routes import CONTENT_TYPE_NAME, get_foli_routes

    fetch_json_mock.side_effect = get_fetch_json_side_effect(fixture_data)
    content_type = get_or_create_content_type_from_config(CONTENT_TYPE_NAME)
    num_created, num_deleted = save_to_database(get_foli_routes(), content_type)
    return content_type, num_created, num_deleted


def test_count_trip_shapes():
    from mobility_data.importers.foli_routes import count_trip_shapes

    routes = {"2": {"route_id": "2"}}
    trips = [
        {"route_id": "2", "direction_id": 0, "shape_id": "7", "trip_headsign": "A"},
        {"route_id": "2", "direction_id": 0, "shape_id": "7", "trip_headsign": "A"},
        {"route_id": "2", "direction_id": 0, "shape_id": "7", "trip_headsign": "B"},
        {"route_id": "2", "direction_id": 0, "shape_id": "8", "trip_headsign": "B"},
        {"route_id": "2", "direction_id": 1, "shape_id": "9"},
        # Missing direction_id.
        {"route_id": "2", "shape_id": "7", "trip_headsign": "A"},
        # Trips without a shape are skipped.
        {"route_id": "2", "direction_id": 0, "shape_id": None},
        {"route_id": "2", "direction_id": 0, "shape_id": ""},
        {"route_id": "2", "direction_id": 0},
        # Not a trunk route.
        {"route_id": "3", "direction_id": 0, "shape_id": "7", "trip_headsign": "A"},
    ]
    shape_counts, headsigns = count_trip_shapes(trips, routes)
    assert dict(shape_counts) == {
        ("2", 0): {"7": 3, "8": 1},
        ("2", 1): {"9": 1},
        ("2", None): {"7": 1},
    }
    assert dict(headsigns) == {
        ("2", 0, "7"): {"A": 2, "B": 1},
        ("2", 0, "8"): {"B": 1},
        ("2", None, "7"): {"A": 1},
    }


@pytest.mark.django_db
# Patched where it is used, the module may already be imported by other importers.
@patch("mobility_data.importers.foli_routes.fetch_json")
def test_import_foli_routes(fetch_json_mock):
    from mobility_data.importers.foli_routes import (
        CONTENT_TYPE_NAME,
        get_foli_routes,
        SOURCE_DATA_SRID,
    )

    fixture_data = get_test_fixture_json_data("foli_routes.json")
    content_type, num_created, num_deleted = run_import(fetch_json_mock, fixture_data)
    # Line 100 is not a trunk line, line 1A has two directions.
    assert num_created == 2
    assert num_deleted == 0
    assert ContentType.objects.count() == 1
    assert ContentType.objects.first().type_name == CONTENT_TYPE_NAME
    assert MobileUnit.objects.count() == 2
    fetched_urls = [call.args[0] for call in fetch_json_mock.call_args_list]
    assert f"{DATASET_URL}shapes/99" not in fetched_urls
    assert f"{DATASET_URL}shapes/200" not in fetched_urls

    direction_0 = MobileUnit.objects.get(extra__direction_id=0)
    assert direction_0.name == "1A"
    assert direction_0.description == "Linja-autoasema-Keskusta-Satama"
    assert direction_0.content_types.first() == content_type
    assert direction_0.extra["route_id"] == "2"
    assert direction_0.extra["route_short_name"] == "1A"
    assert direction_0.extra["route_color"] == "#0bbbef"
    assert direction_0.extra["route_text_color"] == "#000000"
    # The shape and headsign used by most of the trips.
    assert direction_0.extra["shape_id"] == "7"
    assert direction_0.extra["headsign"] == "Satama"
    # Shapes 8 and 9 have the same number of trips, the smaller id is chosen.
    direction_1 = MobileUnit.objects.get(extra__direction_id=1)
    assert direction_1.extra["shape_id"] == "8"
    assert direction_1.extra["headsign"] == "Linja-autoasema"

    geometry = direction_0.geometry
    assert isinstance(geometry, LineString)
    assert geometry.srid == 3067
    shape_points = fixture_data["shapes"]["7"]
    # The geometry is simplified, the start and end points are preserved.
    assert 2 <= geometry.num_points < len(shape_points)
    geometry.transform(SOURCE_DATA_SRID)
    assert geometry.coords[0] == pytest.approx(
        (shape_points[0]["lon"], shape_points[0]["lat"])
    )
    assert geometry.coords[-1] == pytest.approx(
        (shape_points[-1]["lon"], shape_points[-1]["lat"])
    )

    # Test that duplicates are not created and the ids are preserved.
    objects = get_foli_routes()
    num_created, num_deleted = save_to_database(objects, content_type)
    assert num_created == 0
    assert num_deleted == 0
    assert MobileUnit.objects.count() == 2
    assert direction_0.id == MobileUnit.objects.get(extra__direction_id=0).id

    # Test that obsolete mobile units are deleted.
    fixture_data["trips"] = [
        trip for trip in fixture_data["trips"] if trip["direction_id"] == 0
    ]
    fetch_json_mock.side_effect = get_fetch_json_side_effect(fixture_data)
    objects = get_foli_routes()
    num_created, num_deleted = save_to_database(objects, content_type)
    assert num_created == 0
    assert num_deleted == 1
    assert MobileUnit.objects.count() == 1

    delete_mobile_units(content_type)
    assert (
        MobileUnit.objects.filter(content_types__type_name=CONTENT_TYPE_NAME).count()
        == 0
    )


@pytest.mark.django_db
@patch("mobility_data.importers.foli_routes.fetch_json")
def test_import_foli_routes_missing_optional_fields(fetch_json_mock):
    fixture_data = get_test_fixture_json_data("foli_routes.json")
    trip = fixture_data["trips"][0]
    fixture_data["trips"] += [
        # direction_id, shape_id and trip_headsign are optional in GTFS.
        {**trip, "trip_id": "1", "direction_id": None, "trip_headsign": None},
        {**trip, "trip_id": "2", "direction_id": None, "trip_headsign": "Satama"},
        {**trip, "trip_id": "3", "shape_id": None},
        {**trip, "trip_id": "4", "shape_id": ""},
    ]
    del fixture_data["trips"][1]["direction_id"]
    _, num_created, _ = run_import(fetch_json_mock, fixture_data)
    # The trips without a direction form their own direction, the trips
    # without a shape are skipped.
    assert num_created == 3
    fetched_urls = [call.args[0] for call in fetch_json_mock.call_args_list]
    assert f"{DATASET_URL}shapes/None" not in fetched_urls
    assert f"{DATASET_URL}shapes/" not in fetched_urls
    without_direction = MobileUnit.objects.get(extra__direction_id=None)
    # Shape 99 of the trip without direction_id key has fewer trips than shape 7.
    assert without_direction.extra["shape_id"] == "7"
    # The missing headsign is not counted, the given headsign is used.
    assert without_direction.extra["headsign"] == "Satama"


@pytest.mark.django_db
@patch("mobility_data.importers.foli_routes.fetch_json")
def test_foli_routes_api(fetch_json_mock, api_client):
    from mobility_data.importers.foli_routes import CONTENT_TYPE_NAME

    fixture_data = get_test_fixture_json_data("foli_routes.json")
    run_import(fetch_json_mock, fixture_data)
    # The parameters used by the mobility platform in servicemap-ui.
    url = (
        reverse("mobility_data:mobile_units-list")
        + f"?type_name={CONTENT_TYPE_NAME}&srid=4326&latlon=true"
        + "&only=name,description,geometry_coords,extra"
    )
    response = api_client.get(url)
    assert response.status_code == 200
    results = response.json()["results"]
    assert len(results) == 2
    result = next(r for r in results if r["extra"]["direction_id"] == 0)
    assert set(result.keys()) == {
        "id",
        "name",
        "description",
        "geometry_coords",
        "extra",
    }
    assert result["name"] == "1A"
    assert result["description"] == "Linja-autoasema-Keskusta-Satama"
    assert result["extra"]["route_color"] == "#0bbbef"
    # The coordinates are a list of (lat, lon) pairs usable by Leaflet polylines.
    coords = result["geometry_coords"]
    assert len(coords) >= 2
    shape_points = fixture_data["shapes"]["7"]
    assert coords[0] == pytest.approx([shape_points[0]["lat"], shape_points[0]["lon"]])
    assert coords[-1] == pytest.approx(
        [shape_points[-1]["lat"], shape_points[-1]["lon"]]
    )
