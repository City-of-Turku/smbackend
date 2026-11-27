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

from mobility_data.models import ContentType, MobileUnit

from .utils import import_command

DATA_PATH = f"{settings.BASE_DIR}/mobility_data/tests/data"


@pytest.mark.django_db
# Site locations are tested in test_accessibility_area_sites.py, Föli stops are not fetched here.
@patch(
    "mobility_data.importers.accessibility_area_sites.get_foli_stops", return_value=[]
)
def test_import_bus_stop_accessibility_areas(get_foli_stops):
    import_command(
        "import_wfs",
        "BusStopAccessibilityAreaWalking",
        data_file=f"{DATA_PATH}/bus_stop_accessibility_areas_walking.gml",
    )
    import_command(
        "import_wfs",
        "BusStopAccessibilityAreaCycling",
        data_file=f"{DATA_PATH}/bus_stop_accessibility_areas_cycling.gml",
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
    assert get_foli_stops.call_count == 2
    assert all(area.extra["site_id"] == area.name for area in walking_areas)
    assert all(area.extra["site_locations"] == [] for area in walking_areas)

    kauppatori_walking = walking_areas.filter(name="Kauppatori")
    assert sorted(area.extra["minuutit"] for area in kauppatori_walking) == [5, 10, 15]
    area = kauppatori_walking.get(extra__minuutit=5)
    assert area.extra["kulkumuoto"] == "Kävely 4,6 km/h"
    assert area.geometry.geom_type == "Polygon"
    assert area.geometry.srid == settings.DEFAULT_SRID

    area = cycling_areas.get(extra__minuutit=15)
    assert area.extra["kulkumuoto"] == "Pyöräily 15 km/h"

    # Re-importing one content type must not affect the other.
    import_command(
        "import_wfs",
        "BusStopAccessibilityAreaWalking",
        data_file=f"{DATA_PATH}/bus_stop_accessibility_areas_walking.gml",
    )
    assert MobileUnit.objects.filter(content_types=walking_type).count() == 6
    assert MobileUnit.objects.filter(content_types=cycling_type).count() == 3
