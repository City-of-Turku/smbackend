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
from django.conf import settings
from django.core.management import CommandError

from mobility_data.importers import wfs
from mobility_data.management.commands.import_wfs import Command
from mobility_data.models import ContentType, MobileUnit

from .utils import import_command

DATA_PATH = f"{settings.BASE_DIR}/mobility_data/tests/data"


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
