import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from rest_framework.authtoken.models import Token
from rest_framework.reverse import reverse

from maintenance.management.commands.utils import map_conditioned_to_condition
from maintenance.models import UnitMaintenance

URL_NAME = "maintenance:trigger_import"
TASK_PATH = "maintenance.api.views.TARGET_IMPORT_TASKS"


def _make_token(username, with_permission):
    user = get_user_model().objects.create_user(username=username, password="x")
    if with_permission:
        user.user_permissions.add(
            Permission.objects.get(codename="push_maintenance_data")
        )
    return Token.objects.create(user=user)


@pytest.fixture
def authorized_client(api_client):
    token = _make_token("pusher", True)
    api_client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return api_client


@pytest.fixture
def task_mocks(monkeypatch):
    from unittest.mock import MagicMock

    mocks = {
        UnitMaintenance.SKI_TRAIL: MagicMock(),
        UnitMaintenance.ICE_TRACK: MagicMock(),
    }
    monkeypatch.setattr(TASK_PATH, mocks)
    return mocks


@pytest.mark.django_db
def test_trigger_import_no_token(api_client, task_mocks):
    response = api_client.post(reverse(URL_NAME), {"target": "SKI_TRAIL"})
    assert response.status_code == 401
    for mock in task_mocks.values():
        mock.apply_async.assert_not_called()


@pytest.mark.django_db
def test_trigger_import_invalid_token(api_client, task_mocks):
    api_client.credentials(HTTP_AUTHORIZATION="Token invalid")
    response = api_client.post(reverse(URL_NAME), {"target": "SKI_TRAIL"})
    assert response.status_code == 401


@pytest.mark.django_db
def test_trigger_import_without_permission(api_client, task_mocks):
    token = _make_token("nopermission", False)
    api_client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    response = api_client.post(reverse(URL_NAME), {"target": "SKI_TRAIL"})
    assert response.status_code == 403
    for mock in task_mocks.values():
        mock.apply_async.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("target", ["SKI_TRAIL", "ICE_TRACK"])
def test_trigger_import_enqueues_task(authorized_client, task_mocks, target):
    response = authorized_client.post(reverse(URL_NAME), {"target": target})
    assert response.status_code == 202
    assert response.json() == {"target": target, "status": "queued"}
    for key, mock in task_mocks.items():
        if key == target:
            mock.apply_async.assert_called_once_with(
                headers={
                    "periodic_task_name": f"Triggered sports facilities import: {target}"
                }
            )
        else:
            mock.apply_async.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("payload", [{"target": "UNKNOWN"}, {}])
def test_trigger_import_invalid_target(authorized_client, task_mocks, payload):
    response = authorized_client.post(reverse(URL_NAME), payload)
    assert response.status_code == 400
    for mock in task_mocks.values():
        mock.apply_async.assert_not_called()


@pytest.mark.django_db
def test_trigger_import_dedupes_repeated_pings(authorized_client, task_mocks, settings):
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    cache.clear()
    first = authorized_client.post(reverse(URL_NAME), {"target": "ICE_TRACK"})
    second = authorized_client.post(reverse(URL_NAME), {"target": "ICE_TRACK"})
    assert first.json()["status"] == "queued"
    assert second.status_code == 202
    assert second.json()["status"] == "already_queued"
    task_mocks[UnitMaintenance.ICE_TRACK].apply_async.assert_called_once()
    cache.clear()


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, UnitMaintenance.UNUSABLE),
        (False, UnitMaintenance.UNUSABLE),
        (1, UnitMaintenance.USABLE),
        (True, UnitMaintenance.USABLE),
        (2, UnitMaintenance.FAIRLY_USABLE),
        (None, UnitMaintenance.UNDEFINED),
        (3, UnitMaintenance.UNDEFINED),
        ("1", UnitMaintenance.UNDEFINED),
    ],
)
def test_map_conditioned_to_condition(value, expected):
    assert map_conditioned_to_condition(value) == expected
