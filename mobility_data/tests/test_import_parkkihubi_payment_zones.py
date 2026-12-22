import pytest
from django.contrib.gis.geos import Point

from mobility_data.importers.parkkihubi_payment_zones import (
    fetch_features,
    import_payment_zones,
)
from mobility_data.models import ContentType, MobileUnit

URL = "https://parkkiopas.example/public/v1/payment_zone/"


def feature(number, price):
    ring = [[22.26, 60.45], [22.27, 60.45], [22.27, 60.46], [22.26, 60.45]]
    return {
        "type": "Feature",
        "geometry": {"type": "MultiPolygon", "coordinates": [[ring]]},
        "properties": {
            "code": str(number),
            "number": number,
            "name": f"Zone {number}",
            "extra": {"maksuvyohykehinta": price, "maksullisuus_arki": "9-18"},
        },
    }


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeSession:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url, timeout=None):
        return FakeResponse(self.pages[url])


def page(features, count, next_url=None):
    return {
        "count": count,
        "next": next_url,
        "previous": None,
        "results": {"type": "FeatureCollection", "features": features},
    }


@pytest.mark.django_db
def test_import_payment_zones_from_parkkihubi():
    session = FakeSession(
        {
            URL: page([feature(1, "3,0 €/h")], 2, URL + "?page=2"),
            URL + "?page=2": page([feature(2, "1,5 €/h")], 2),
        }
    )
    assert import_payment_zones(URL, session) == (2, 0)
    assert ContentType.objects.get().type_name == "PaymentZone"
    zones = MobileUnit.objects.order_by("extra__maksuvyohyke")
    assert [z.extra["maksuvyohykehinta"] for z in zones] == ["3,0 €/h", "1,5 €/h"]
    assert zones[0].extra["maksuvyohyke"] == "1"
    assert zones[0].extra["paatosdiaari"] is None
    assert zones[0].geometry.srid == 3067
    assert zones[0].geometry.contains(
        Point(22.2635, 60.4515, srid=4326).transform(3067, clone=True)
    )

    # Re-import is idempotent
    assert import_payment_zones(URL, session) == (0, 0)
    assert MobileUnit.objects.count() == 2


@pytest.mark.django_db
def test_incomplete_or_empty_response_keeps_existing_data():
    good = FakeSession({URL: page([feature(1, "3,0 €/h")], 1)})
    import_payment_zones(URL, good)

    incomplete = FakeSession({URL: page([feature(1, "3,0 €/h")], 2)})
    with pytest.raises(ValueError):
        import_payment_zones(URL, incomplete)
    empty = FakeSession({URL: page([], 0)})
    with pytest.raises(ValueError):
        import_payment_zones(URL, empty)
    assert MobileUnit.objects.count() == 1


def test_pagination_loop_is_rejected():
    session = FakeSession({URL: page([feature(1, "x")], 5, URL)})
    with pytest.raises(ValueError):
        fetch_features(URL, session)
