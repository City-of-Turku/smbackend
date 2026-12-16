"""
Note, namespace declaration:
xsi:schemaLocation="http://www.opengis.net/wfs
http://schemas.opengis.net/wfs/1.0.0/WFS-basic.xsd
http://www.tekla.com/schemas/GIS
https://turku.asiointi.fi/teklaogcweb/WFS.ashx?SERVICE=WFS&amp;VERSION=1.0.0
&amp;REQUEST=DescribeFeatureType&amp;typeName=GIS:Bussipysakkien_saavutettavuus_kavely "
has been removed from the test input data, as it causes GDAL
DataSource to fail when loading data.
"""

from unittest.mock import patch

import pytest
import yaml
from django.conf import settings
from django.core.management import CommandError

from mobility_data.importers import wfs
from mobility_data.management.commands.import_wfs import (
    Command,
    CONFIG_FILE,
    get_yaml_config,
)
from mobility_data.models import ContentType, MobileUnit

from .utils import import_command

DATA_PATH = f"{settings.BASE_DIR}/mobility_data/tests/data"
COMMAND_MODULE = "mobility_data.management.commands.import_wfs"


@pytest.mark.django_db
# Site locations are tested in test_accessibility_area_sites.py, Föli stops are not fetched here.
@patch(
    "mobility_data.importers.accessibility_area_sites.get_foli_stops", return_value=[]
)
def test_import_bus_stop_accessibility_areas(get_foli_stops):
    data_files = [
        f"{DATA_PATH}/bus_stop_accessibility_areas_walking.gml",
        f"{DATA_PATH}/bus_stop_accessibility_areas_cycling.gml",
    ]
    # Parsed as on the command line, one --data-file for each content type.
    import_command(
        "import_wfs",
        "--data-file",
        data_files[0],
        "--data-file",
        data_files[1],
        "BusStopAccessibilityAreaWalking",
        "BusStopAccessibilityAreaCycling",
    )

    assert ContentType.objects.all().count() == 2
    walking_type = ContentType.objects.get(type_name="BusStopAccessibilityAreaWalking")
    cycling_type = ContentType.objects.get(type_name="BusStopAccessibilityAreaCycling")
    walking_areas = MobileUnit.objects.filter(content_types=walking_type)
    cycling_areas = MobileUnit.objects.filter(content_types=cycling_type)
    assert walking_areas.count() == 6
    assert cycling_areas.count() == 3

    assert set(walking_areas.values_list("name", flat=True)) == {
        "Ylioppilaskylä",
        "Kauppatori",
    }
    assert set(cycling_areas.values_list("name", flat=True)) == {"Kauppatori"}

    # The WFS importer adds the site ids and locations. No stops are found, as none are patched in.
    # The content types share the sites, so their areas are grouped together and the stops fetched once.
    assert get_foli_stops.call_count == 1
    assert all(area.extra["site_id"] == area.name for area in walking_areas)
    assert all(area.extra["site_id"] == area.name for area in cycling_areas)
    assert all(area.extra["site_locations"] == [] for area in walking_areas)

    kauppatori_walking = walking_areas.filter(name="Kauppatori")
    assert sorted(area.extra["minuutit"] for area in kauppatori_walking) == [5, 10, 15]
    area = kauppatori_walking.get(extra__minuutit=5)
    assert area.extra["kulkumuoto"] == "Kävely 4,6 km/h"
    assert area.geometry.geom_type == "Polygon"
    assert area.geometry.srid == settings.DEFAULT_SRID

    area = cycling_areas.get(extra__minuutit=15)
    assert area.extra["kulkumuoto"] == "Pyöräily 15 km/h"

    previous_ids = set(
        MobileUnit.objects.filter(
            content_types__in=[walking_type, cycling_type]
        ).values_list("id", flat=True)
    )

    def current_ids():
        return set(
            MobileUnit.objects.filter(
                content_types__in=[walking_type, cycling_type]
            ).values_list("id", flat=True)
        )

    # The content types are imported together, so one data file is not enough.
    with pytest.raises(CommandError, match="BusStopAccessibilityAreaWalking"):
        import_command(
            "import_wfs",
            "BusStopAccessibilityAreaWalking",
            data_file=data_files[0],
        )
    assert current_ids() == previous_ids

    # If the Föli stops can not be fetched, nothing is imported and the previous areas are kept.
    get_foli_stops.side_effect = AssertionError("status code: 500")
    with pytest.raises(CommandError, match="status code: 500"):
        import_command(
            "import_wfs",
            "BusStopAccessibilityAreaWalking",
            "BusStopAccessibilityAreaCycling",
            data_file=data_files,
        )
    assert current_ids() == previous_ids

    # If saving the second content type fails, the first one is not saved either.
    get_foli_stops.side_effect = None
    save_wfs_objects = wfs.save_wfs_objects
    saved = []

    def fail_on_cycling(config, objects):
        saved.append(config["content_type_name"])
        if config["content_type_name"] == "BusStopAccessibilityAreaCycling":
            raise ValueError("saving failed")
        # The walking areas are saved again, with new ids, before the failure.
        MobileUnit.objects.filter(content_types=walking_type).delete()
        save_wfs_objects(config, objects)

    with patch.object(
        wfs, "save_wfs_objects", side_effect=fail_on_cycling
    ), pytest.raises(CommandError, match="saving failed"):
        import_command(
            "import_wfs",
            "BusStopAccessibilityAreaWalking",
            "BusStopAccessibilityAreaCycling",
            data_file=data_files,
        )
    assert saved == [
        "BusStopAccessibilityAreaWalking",
        "BusStopAccessibilityAreaCycling",
    ]
    assert current_ids() == previous_ids


def test_data_file_arguments():
    """A content type name after a single --data-file is not taken as a data file."""
    parser = Command().create_parser("manage.py", "import_wfs")
    options = parser.parse_args(["--data-file", "a.gml", "SpeedLimitZone"])
    assert options.data_file == ["a.gml"]
    assert options.content_type_names == ["SpeedLimitZone"]

    options = parser.parse_args(
        ["--data-file", "a.gml", "--data-file", "b.gml", "Walking", "Cycling"]
    )
    assert options.data_file == ["a.gml", "b.gml"]
    assert options.content_type_names == ["Walking", "Cycling"]


@pytest.mark.django_db
@patch(
    "mobility_data.importers.accessibility_area_sites.get_foli_stops", return_value=[]
)
def test_import_wfs_feature_with_site_locations(get_foli_stops):
    """A content type with site locations, but without shared sites, is imported alone."""
    config = next(
        feature
        for feature in get_yaml_config(CONFIG_FILE)["features"]
        if feature["content_type_name"] == "BusStopAccessibilityAreaWalking"
    )
    del config["site_locations"]["shared_with"]
    wfs.import_wfs_feature(
        config, f"{DATA_PATH}/bus_stop_accessibility_areas_walking.gml"
    )

    areas = MobileUnit.objects.filter(
        content_types__type_name="BusStopAccessibilityAreaWalking"
    )
    assert areas.count() == 6
    assert all(area.extra["site_id"] == area.name for area in areas)
    get_foli_stops.assert_called_once()


@pytest.mark.django_db
def test_import_wfs_invalid_arguments():
    data_files = [
        f"{DATA_PATH}/bus_stop_accessibility_areas_walking.gml",
        f"{DATA_PATH}/bus_stop_accessibility_areas_cycling.gml",
    ]
    # Two data files for one content type.
    with patch(f"{COMMAND_MODULE}.logger") as logger:
        import_command(
            "import_wfs", "BusStopAccessibilityAreaWalking", data_file=data_files
        )
    assert "Nothing imported" in logger.warning.call_args[0][0]

    # A content type that is not in the config.
    with patch(f"{COMMAND_MODULE}.logger") as logger:
        import_command("import_wfs", "UnknownContentType")
    assert "UnknownContentType not found" in logger.warning.call_args[0][0]
    assert not ContentType.objects.exists()


@pytest.mark.django_db
def test_import_wfs_invalid_config_file(tmp_path):
    def stops(*shared_with):
        return {"source": "foli_stops", "shared_with": list(shared_with)}

    config_file = tmp_path / "config.yml"
    config_file.write_text(
        yaml.safe_dump(
            {
                "features": [
                    # No wfs_layer, the content types are discarded.
                    {"content_type_name": "NoLayer"},
                    {
                        "content_type_name": "SharedNoLayer",
                        "wfs_layer": "GIS:Layer",
                        "site_locations": stops("SharedNoLayer2"),
                    },
                    {
                        "content_type_name": "SharedNoLayer2",
                        "site_locations": stops("SharedNoLayer"),
                    },
                    # The content type it shares the sites with is not in the config.
                    {
                        "content_type_name": "SharedMissing",
                        "wfs_layer": "GIS:Layer",
                        "site_locations": stops("Missing"),
                    },
                ]
            }
        )
    )
    with patch(f"{COMMAND_MODULE}.logger"), patch.object(
        wfs, "logger"
    ) as wfs_logger, pytest.raises(CommandError) as error:
        import_command("import_wfs", config_file=str(config_file))

    # Only the content type with the missing shared content type fails.
    assert str(error.value) == (
        "Importing WFS content types failed:\n"
        "SharedMissing: ValueError(\"'shared_with' content types not found in config: ['Missing']\")"
    )
    messages = [call[0][0] for call in wfs_logger.warning.call_args_list]
    assert len(messages) == 2
    assert all("no wfs_layer defined" in message for message in messages)
    assert not ContentType.objects.exists()

    with patch.object(wfs, "logger") as wfs_logger:
        assert not wfs.is_valid_config({"wfs_layer": "GIS:Layer"})
    assert "'content_type_name' is required" in wfs_logger.warning.call_args[0][0]


def test_data_files_of_content_types():
    command = Command()
    # No data files, the content types are read from the WFS.
    assert command.get_data_files(["Walking", "Cycling"], [], []) == [None, None]
    # One data file is used for all content types.
    assert command.get_data_file("Walking", [], ["a.gml"]) == "a.gml"
    # A content type that was not given has no data file.
    assert (
        command.get_data_file("Other", ["Walking", "Cycling"], ["a.gml", "b.gml"])
        is None
    )
