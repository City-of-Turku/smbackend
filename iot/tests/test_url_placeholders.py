from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from iot.models import get_next_minute, IoTDataSource

HELSINKI = ZoneInfo("Europe/Helsinki")


@pytest.mark.parametrize(
    "now,expected",
    [
        (datetime(2026, 12, 2, 9, 32, 15, tzinfo=HELSINKI), (2, 12, 9, 33)),
        (datetime(2026, 12, 2, 9, 32, 0, tzinfo=HELSINKI), (2, 12, 9, 33)),
        (datetime(2026, 12, 2, 9, 59, 59, tzinfo=HELSINKI), (2, 12, 10, 0)),
        (datetime(2026, 12, 31, 23, 59, 30, tzinfo=HELSINKI), (1, 1, 0, 0)),
    ],
)
def test_next_minute(now, expected):
    result = get_next_minute(now)
    assert (result.day, result.month, result.hour, result.minute) == expected


def test_get_url_replaces_placeholders():
    source = IoTDataSource(
        url="https://x.fi/?startDate={start_date}&startTime={start_time}"
        "&endDate={end_date}&a=1"
    )
    now = datetime(2026, 12, 2, 9, 32, 15, tzinfo=HELSINKI)
    assert (
        source.get_url(now)
        == "https://x.fi/?startDate=2.12.2026&startTime=9%3A33&endDate=1.1.2027&a=1"
    )


def test_get_url_without_placeholders_unchanged():
    source = IoTDataSource(url="https://x.fi/?a=1")
    assert source.get_url() == "https://x.fi/?a=1"
