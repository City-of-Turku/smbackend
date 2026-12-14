import json
import logging
import re
import zoneinfo
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

import numpy as np
import polyline
import requests
from django import db
from django.conf import settings
from django.contrib.gis.gdal import DataSource
from django.contrib.gis.geos import LineString, Point
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from munigeo.models import AdministrativeDivision, AdministrativeDivisionGeometry
from munigeo.utils import get_default_srid

from maintenance.models import (
    DEFAULT_SRID,
    GeometryHistory,
    MaintenanceUnit,
    MaintenanceWork,
    SPORT_NAMES_UNIT_EXTRA_KEY,
    UnitMaintenance,
)
from services.models import Unit

from .constants import (
    CONTRACTS,
    EVENT_MAPPINGS,
    EVENTS,
    INFRAROAD,
    KUNTEC,
    KUNTEC_KEY,
    REQUEST_TIMEOUT,
    ROUTES,
    TIMESTAMP_FORMATS,
    TOKEN,
    UNITS,
    URLS,
    VEHICLES,
    WORKS,
    YIT,
)

logger = logging.getLogger("maintenance")

SPORTS_FACILITY_UNIT_ID_OFFSET = 100000

# In seconds
MAX_WORK_LENGTH = 60
VALID_LINESTRING_MAX_POINT_DISTANCE = 0.01
BULK_CREATE_BATCH_SIZE = 1000
WORKS_ITERATOR_CHUNK_SIZE = 2000


def get_turku_boundary():
    """
    Returns the Turku boundary as a GEOS PreparedGeometry, or None if the
    boundary is not found. Prepared geometries build a spatial index over the
    polygon once, making repeated covers() checks much faster than against the
    plain (large, multi-part) boundary polygon.
    """
    try:
        division_turku = AdministrativeDivision.objects.get(name="Turku")
        adm_geom = AdministrativeDivisionGeometry.objects.get(division=division_turku)
    except (
        AdministrativeDivision.DoesNotExist,
        AdministrativeDivisionGeometry.DoesNotExist,
    ):
        return None
    turku_boundary = adm_geom.boundary
    turku_boundary.transform(DEFAULT_SRID)
    return turku_boundary.prepared


def map_conditioned_to_condition(conditioned):
    """
    Map the 'conditioned' feed value to a UnitMaintenance condition.
    0/False = UNUSABLE, 1/True = USABLE, 2 = FAIRLY_USABLE, anything else
    (including null) = UNDEFINED.
    """
    if isinstance(conditioned, float) and conditioned.is_integer():
        conditioned = int(conditioned)
    if not isinstance(conditioned, int):
        return UnitMaintenance.UNDEFINED
    return {
        0: UnitMaintenance.UNUSABLE,
        1: UnitMaintenance.USABLE,
        2: UnitMaintenance.FAIRLY_USABLE,
    }.get(conditioned, UnitMaintenance.UNDEFINED)


def is_paikannuspalvelu_url(url):
    host = urlparse(url).hostname or ""
    return host == "paikannuspalvelu.fi" or host.endswith(".paikannuspalvelu.fi")


def get_paikannuspalvelu_headers():
    """
    Paikannuspalvelu requires the client to identify itself with a User-Agent
    "<app> (<contact>)" and a Referer. Both are derived from SERVICEMAP_BASE_URL.
    """
    base_url = settings.SERVICEMAP_BASE_URL
    if not base_url:
        return {"User-Agent": "Palvelukartta"}
    return {"User-Agent": f"Palvelukartta ({base_url})", "Referer": f"{base_url}/"}


SECRET_QUERY_PARAM_PARTS = ("key", "token", "secret", "password", "authorization")
SECRET_HEADER_NAMES = ("authorization", "cookie", "set-cookie", "proxy-authorization")
LOGGED_BODY_MAX_LENGTH = 2000


def _is_secret_name(name, header=False):
    name = name.lower()
    if header:
        return name in SECRET_HEADER_NAMES or any(
            part in name for part in ("token", "secret", "api-key", "apikey")
        )
    return any(part in name for part in SECRET_QUERY_PARAM_PARTS)


def mask_url_secrets(url):
    """Mask secret query parameters (e.g. data_key) of the url for logging."""
    parts = urlsplit(url)
    query = [
        (k, "***" if _is_secret_name(k) else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(parts._replace(query=urlencode(query, safe="*")))


def mask_headers(headers):
    return {
        k: "***" if _is_secret_name(k, header=True) else v
        for k, v in dict(headers or {}).items()
    }


def log_http_exchange(response):
    """
    Log the request that was sent and the response received. Non-2xx responses are
    logged as warnings and include a truncated body.
    """
    request = response.request
    ok = response.ok
    message = (
        f"HTTP request: {request.method} {mask_url_secrets(request.url)} "
        f"request_headers={mask_headers(request.headers)} | "
        f"HTTP response: status={response.status_code} reason={response.reason!r} "
        f"elapsed={response.elapsed.total_seconds():.2f}s "
        f"final_url={mask_url_secrets(response.url)} "
        f"redirects={[r.status_code for r in response.history]} "
        f"response_headers={mask_headers(response.headers)}"
    )
    if not ok:
        message += f" body={response.text[:LOGGED_BODY_MAX_LENGTH]!r}"
    logger.log(logging.DEBUG if ok else logging.WARNING, message)


def get_json_data(url, raise_on_error=False):
    """
    Fetch JSON from the url. By default failures are logged and an empty dict is
    returned. With raise_on_error=True a network error, a non-2xx response or
    an invalid JSON body raises, so that e.g. a Celery task fails visibly.
    """
    headers = {}
    if url.startswith(URLS[INFRAROAD][WORKS].split("=")[0] + "="):
        headers.update(URLS[INFRAROAD][TOKEN])
    if is_paikannuspalvelu_url(url):
        headers.update(get_paikannuspalvelu_headers())
    log_http = is_paikannuspalvelu_url(url)
    try:
        response = requests.get(url, headers=headers or None, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exp:
        if log_http:
            logger.error(
                f"HTTP request failed: GET {mask_url_secrets(url)} "
                f"request_headers={mask_headers(headers)} error={exp!r}"
            )
        raise
    if log_http:
        log_http_exchange(response)
    if raise_on_error:
        response.raise_for_status()
        return response.json()
    if response.status_code != 200:
        logger.warning(
            f"Fetching Maintenance Unit {url} status code: {response.status_code} response: {response.content}"
        )
        return {}
    return response.json()


def get_features_or_raise(json_data):
    """
    Return the features list of a GeoJSON response. A response that is not an
    object with a list 'features' is treated as an error; an empty list is valid.
    """
    if not isinstance(json_data, dict) or not isinstance(
        json_data.get("features"), list
    ):
        raise ValueError("Maintenance history response has no 'features' list")
    return json_data["features"]


def check_linestring_validity(
    linestring, threshold=VALID_LINESTRING_MAX_POINT_DISTANCE
):
    """
    The LineString is considered invalid if distance between two points is
    greater than VALID_LINESTRING_MAX_POINT_DISTANCE.
    The lower the threshold value the more serve the validating will be.
    """
    prev_coord = None
    for coord in linestring.coords:
        if prev_coord:
            p1 = Point(coord, srid=DEFAULT_SRID)
            p2 = Point(prev_coord, srid=DEFAULT_SRID)
            if p1.distance(p2) > threshold:
                return False
        prev_coord = coord
    return True


def add_geometry_history_objects(objects, points, elem, provider):
    """
    A GeometryHistory instance is added to objects that is passed by reference.
    Returns number of discarded linestring.
    """
    geometry = LineString(points, srid=DEFAULT_SRID)
    if check_linestring_validity(geometry, 0.005):
        objects.append(
            GeometryHistory(
                provider=provider,
                coordinates=geometry.coords,
                timestamp=elem.timestamp,
                events=elem.events,
                geometry=geometry,
            )
        )
        return 0
    else:
        return 1


def get_valid_linestrings(linestring, threshold=VALID_LINESTRING_MAX_POINT_DISTANCE):
    prev_coord = None
    coords = []
    geometries = []
    for coord in linestring.coords:
        if prev_coord:
            p1 = Point(coord, srid=DEFAULT_SRID)
            p2 = Point(prev_coord, srid=DEFAULT_SRID)
            if p1.distance(p2) > threshold:
                if len(coords) > 1:
                    geometries.append(LineString(coords, srid=DEFAULT_SRID))
                    coords = [prev_coord]
                else:
                    coords = []

        coords.append(coord)
        prev_coord = coord

    if len(coords) > 1:
        geometry = LineString(coords, srid=DEFAULT_SRID)
        if check_linestring_validity(geometry, threshold):
            geometries.append(geometry)
    return geometries


def get_linestrings_from_points(objects, queryset, provider):
    """
    Point data is generated into LineStrings. This is done by iterating the
    point data for every MaintenanceUnit for the given provider.
    """
    unit_ids = (
        queryset.order_by("maintenance_unit_id")
        .values_list("maintenance_unit_id", flat=True)
        .distinct("maintenance_unit_id")
    )
    discarded_linestrings = 0
    discarded_points = 0
    for unit_id in unit_ids:
        # Temporary store points to list for LineString creation
        points = []
        qs = queryset.filter(maintenance_unit_id=unit_id).order_by(
            "events", "timestamp"
        )
        prev_timestamp = None
        current_events = None
        prev_geometry = None

        for elem in qs:
            if not current_events:
                current_events = elem.events
            if prev_timestamp and prev_geometry:
                delta_time = abs(elem.timestamp - prev_timestamp)
                # If delta_time is bigger than the MAX_WORK_LENGTH, then we can assume
                # that the work should not be in the same linestring/point or the events
                # has changed.
                if (
                    delta_time.seconds > MAX_WORK_LENGTH
                    or current_events != elem.events
                ):
                    if len(points) > 1:
                        discarded_linestrings += add_geometry_history_objects(
                            objects, points, elem, provider
                        )
                    else:
                        discarded_points += 1
                    current_events = elem.events
                    points = []
            prev_geometry = elem.geometry
            points.append(elem.geometry)
            prev_timestamp = elem.timestamp
        if len(points) > 1:
            discarded_linestrings += add_geometry_history_objects(
                objects, points, elem, provider
            )
    return discarded_linestrings, discarded_points


@db.transaction.atomic
def precalculate_geometry_history(provider):
    """
    Function that populates the GeometryHistory model for a provider.
    LineString geometries in MaintenanceWorks will be added as they are.
    """
    GeometryHistory.objects.filter(provider=provider).delete()
    objects = []
    queryset = MaintenanceWork.objects.filter(
        maintenance_unit__provider=provider
    ).order_by("timestamp")
    elements_to_remove = []
    # Add works that are linestrings,
    discarded_linestrings = 0
    discarded_points = 0
    for elem in queryset:
        if isinstance(elem.geometry, LineString):
            if check_linestring_validity(elem.geometry):
                objects.append(
                    GeometryHistory(
                        provider=provider,
                        coordinates=elem.geometry.coords,
                        timestamp=elem.timestamp,
                        events=elem.events,
                        geometry=elem.geometry,
                    )
                )
            else:
                discarded_linestrings += 1
            elements_to_remove.append(elem.id)

    # Remove the linestring elements, as they are not needed when generating
    # linestrings from point data
    queryset = queryset.exclude(id__in=elements_to_remove)
    results = get_linestrings_from_points(objects, queryset, provider)
    discarded_linestrings += results[0]
    discarded_points += results[1]
    GeometryHistory.objects.bulk_create(objects)
    logger.info(f"Discarded {discarded_points} points in linestring generation")
    logger.info(f"Discarded {discarded_linestrings} invalid LineStrings")
    logger.info(f"Created {len(objects)} HistoryGeometry rows for provider: {provider}")


def get_linestring_in_boundary(linestring, boundary):
    """
    Returns a linestring from the input linestring where all the coordinates
    are inside the boundary. If linestring creation is not possible return False.
    """
    # Fast path: the whole linestring is inside the boundary (the common case).
    if boundary.covers(linestring):
        return linestring
    coords = [
        coord
        for coord in linestring.coords
        if boundary.covers(Point(coord, srid=DEFAULT_SRID))
    ]
    if len(coords) > 1:
        linestring = LineString(coords, srid=DEFAULT_SRID)
        return linestring
    else:
        return False


def handle_unit(filter, objs_to_delete):
    """
    objs_to_delete is a set of ids; the id of a matching existing unit is
    removed from it so that it is kept.
    """
    existing = MaintenanceUnit.objects.filter(**filter).first()
    if existing is None:
        MaintenanceUnit.objects.create(**filter)
        return 1
    # Keep the first element and if duplicates leave them for deletion.
    objs_to_delete.discard(existing.id)
    return 0


def _to_aware_datetime(value):
    """
    Normalize a timestamp (datetime or ISO 8601 string from an API) to an aware
    datetime, interpreting naive values in the default timezone like Django does.
    """
    if isinstance(value, str):
        parsed = parse_datetime(value)
        if parsed is None:
            raise ValueError(f"Invalid timestamp: {value}")
        value = parsed
    if timezone.is_naive(value):
        value = timezone.make_aware(value)
    return value


def _work_key(maintenance_unit_id, timestamp, geometry, events, original_event_names):
    # Normalize to UTC: comparing aware datetimes across timezones is unreliable
    # for ambiguous local times (PEP 495, e.g. the DST fall-back hour), where
    # a Europe/Helsinki value never equals the same instant read from the DB.
    return (
        maintenance_unit_id,
        timestamp.astimezone(dt_timezone.utc),
        bytes(geometry.wkb) if geometry is not None else None,
        tuple(events),
        tuple(original_event_names),
    )


class MaintenanceWorkSync:
    """
    Syncs a provider's MaintenanceWorks with imported data using one query to
    load the existing works, and bulk operations to write the changes.

    Existing works that match an imported work are kept, new ones are created
    and existing works not present in the import are deleted. If the database
    contains duplicates of a work, the first one is kept and the rest deleted.
    """

    def __init__(self, provider):
        self._to_delete = set()
        # Work key -> id of the existing work to keep, or None for a work that
        # is queued for creation (so duplicates within the import are skipped).
        self._existing = {}
        self._to_create = []
        rows = (
            MaintenanceWork.objects.filter(maintenance_unit__provider=provider)
            # Rows go into a dict, so skip the default -timestamp ordering.
            .order_by()
            .values_list(
                "id",
                "maintenance_unit_id",
                "timestamp",
                "geometry",
                "events",
                "original_event_names",
            )
            .iterator(chunk_size=WORKS_ITERATOR_CHUNK_SIZE)
        )
        for id, unit_id, timestamp, geometry, events, original_event_names in rows:
            self._to_delete.add(id)
            key = _work_key(unit_id, timestamp, geometry, events, original_event_names)
            self._existing.setdefault(key, id)

    def add(self, maintenance_unit, timestamp, geometry, events, original_event_names):
        timestamp = _to_aware_datetime(timestamp)
        key = _work_key(
            maintenance_unit.id, timestamp, geometry, events, original_event_names
        )
        if key in self._existing:
            # Keep the matching existing work (discarding None is a no-op).
            self._to_delete.discard(self._existing[key])
        else:
            self._existing[key] = None
            self._to_create.append(
                MaintenanceWork(
                    maintenance_unit=maintenance_unit,
                    timestamp=timestamp,
                    geometry=geometry,
                    events=events,
                    original_event_names=original_event_names,
                )
            )

    def save(self):
        """
        Writes the changes, returns (number of created, number of deleted) works.
        """
        MaintenanceWork.objects.filter(id__in=self._to_delete).delete()
        MaintenanceWork.objects.bulk_create(
            self._to_create, batch_size=BULK_CREATE_BATCH_SIZE
        )
        return len(self._to_create), len(self._to_delete)


@db.transaction.atomic
def create_yit_maintenance_works(access_token, history_size):
    contract = get_yit_contract(access_token)
    list_of_events = get_yit_event_types(access_token)
    event_name_mappings = create_dict_from_yit_events(list_of_events)
    routes = get_yit_routes(access_token, contract, history_size)
    works = MaintenanceWorkSync(YIT)
    units_by_unit_id = {
        unit.unit_id: unit for unit in MaintenanceUnit.objects.filter(provider=YIT)
    }
    turku_boundary = get_turku_boundary()
    if turku_boundary is None:
        logger.warning(
            "Turku administrative boundary not found; YIT works are not clipped to city boundary."
        )
    for route in routes:
        if len(route["geography"]["features"]) > 1:
            logger.warning(
                f"Route contains multiple features. {route['geography']['features']}"
            )
        coordinates = route["geography"]["features"][0]["geometry"]["coordinates"]

        if is_nested_coordinates(coordinates) and len(coordinates) > 1:
            geometry = LineString(coordinates, srid=DEFAULT_SRID)
        else:
            # Remove other data, contains faulty linestrings.
            continue
        # Create linestring that is inside the boundary of Turku
        # and discard parts of the geometry if they are outside the boundary.
        if turku_boundary is not None:
            geometry = get_linestring_in_boundary(geometry, turku_boundary)
            if not geometry:
                continue
        events = []
        original_event_names = []
        operations = route["operations"]
        for operation in operations:
            event_name = event_name_mappings[operation].lower()
            if event_name in EVENT_MAPPINGS:
                for e in EVENT_MAPPINGS[event_name]:
                    # If mapping value is None, the event is not used.
                    if e:
                        if e not in events:
                            events.append(e)
                        original_event_names.append(event_name_mappings[operation])
            else:
                logger.warning(
                    f"Found unmapped event: {event_name_mappings[operation]}"
                )

        # If no events found discard the work
        if len(events) == 0:
            continue
        if len(route["geography"]["features"]) > 1:
            logger.warning(
                f"Route contains multiple features. {route['geography']['features']}"
            )
        # unit_id is a CharField, so compare as strings like the DB lookup did.
        unit_id = str(route["vehicleType"])
        unit = units_by_unit_id.get(unit_id)
        if unit is None:
            logger.warning(f"Maintenance unit: {unit_id}, not found.")
            continue
        works.add(unit, route["startTime"], geometry, events, original_event_names)

    return works.save()


@db.transaction.atomic
def create_kuntec_maintenance_works(history_size):
    now = datetime.now()
    start = (now - timedelta(days=history_size)).strftime(TIMESTAMP_FORMATS[KUNTEC])
    end = now.strftime(TIMESTAMP_FORMATS[KUNTEC])
    works = MaintenanceWorkSync(KUNTEC)
    turku_boundary = get_turku_boundary()
    if turku_boundary is None:
        logger.warning(
            "Turku administrative boundary not found; Kuntec works are not clipped to city boundary."
        )
    for unit in MaintenanceUnit.objects.filter(provider=KUNTEC):
        url = URLS[KUNTEC][WORKS].format(
            key=KUNTEC_KEY, start=start, end=end, unit_id=unit.unit_id
        )
        json_data = get_json_data(url)
        if "data" in json_data:
            for unit_data in json_data["data"]["units"]:
                for route in unit_data["routes"]:
                    events = []
                    original_event_names = []
                    # Routes of type 'stop' are discarded.
                    if route["type"] == "route":
                        # Check for mapped events to include as works.
                        for name in unit.names:
                            event_name = name.lower()
                            if event_name in EVENT_MAPPINGS:
                                for e in EVENT_MAPPINGS[event_name]:
                                    # If mapping value is None, the event is not used.
                                    if e:
                                        if e not in events:
                                            events.append(e)
                                        original_event_names.append(name)
                            else:
                                logger.warning(f"Found unmapped event: {event_name}")
                    # If route has mapped event(s) and contains a polyline add work.
                    if len(events) > 0 and "polyline" in route:
                        coords = polyline.decode(route["polyline"], geojson=True)
                        if len(coords) > 1:
                            geometry = LineString(coords, srid=DEFAULT_SRID)
                        else:
                            continue
                        # Create linestring that is inside the boundary of Turku
                        # and discard parts of the geometry if they are outside the boundary.
                        if turku_boundary is not None:
                            geometry = get_linestring_in_boundary(
                                geometry, turku_boundary
                            )
                            if not geometry:
                                continue
                        works.add(
                            unit,
                            route["start"]["time"],
                            geometry,
                            events,
                            original_event_names,
                        )

    return works.save()


@db.transaction.atomic
def create_maintenance_works(provider, history_size, fetch_size):
    turku_boundary = get_turku_boundary()

    import_from_date_time = datetime.now() - timedelta(days=history_size)
    import_from_date_time = import_from_date_time.replace(
        tzinfo=zoneinfo.ZoneInfo("Europe/Helsinki")
    )
    works = MaintenanceWorkSync(provider)
    for unit in MaintenanceUnit.objects.filter(provider=provider):
        json_data = get_json_data(
            URLS[provider][WORKS].format(
                id=unit.unit_id,
                history_size=fetch_size,
                start=import_from_date_time.strftime("%Y-%m-%dT%H:%M"),
                end=datetime.now().strftime("%Y-%m-%dT%H:%M"),
            )
        )
        if provider == INFRAROAD:
            json_data = transform_infraroad_routa(json_data)
        elif "location_history" in json_data:
            json_data = json_data["location_history"]
        else:
            logger.warning(f"Location history not found for unit: {unit.unit_id}")
            continue
        for work in json_data:
            timestamp = datetime.strptime(
                work["timestamp"], TIMESTAMP_FORMATS[provider]
            ).replace(tzinfo=zoneinfo.ZoneInfo("Europe/Helsinki"))
            # Discard events older than import_from_date_time as they will
            # never be displayed
            if timestamp < import_from_date_time:
                continue
            coords = work["coords"]
            coords = [float(c) for c in re.sub(r"[()]", "", coords).split(" ")]
            point = Point(coords[0], coords[1], srid=DEFAULT_SRID)
            # discard events outside Turku when boundary data exists
            if turku_boundary is not None and not turku_boundary.covers(point):
                continue

            events = []
            original_event_names = []
            for event in work["events"]:
                event_name = event.lower()
                if event_name in EVENT_MAPPINGS:
                    for e in EVENT_MAPPINGS[event_name]:
                        # If mapping value is None, the event is not used.
                        if e:
                            if e not in events:
                                events.append(e)
                            original_event_names.append(event)
                else:
                    logger.warning(f"Found unmapped event: {event}")
            # If no events found discard the work
            if len(events) == 0:
                continue
            works.add(unit, timestamp, point, events, original_event_names)

    return works.save()


@db.transaction.atomic
def create_maintenance_units(provider):
    num_created = 0
    objs_to_delete = set(
        MaintenanceUnit.objects.filter(provider=provider).values_list("id", flat=True)
    )
    # Infraroad is not dependant on individual units, so use one unit for everything
    if provider == INFRAROAD:
        contract_number = re.search(r"contract=(\d+)", URLS[INFRAROAD][WORKS])
        unit_data = [
            {
                "id": contract_number.group(1) if contract_number else provider,
                "last_location": {"events": ["infraroad"]},
            }
        ]
    else:
        unit_data = get_json_data(URLS[provider][UNITS])
    for unit in unit_data:
        # The names of the unit is derived from the events.
        names = [n for n in unit["last_location"]["events"]]
        filter = {
            "unit_id": unit["id"],
            "names": names,
            "provider": provider,
        }
        num_created += handle_unit(filter, objs_to_delete)

    MaintenanceUnit.objects.filter(id__in=objs_to_delete).delete()
    return num_created, len(objs_to_delete)


def get_yit_contract(access_token):
    response = requests.get(
        URLS[YIT][CONTRACTS],
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=REQUEST_TIMEOUT,
    )
    assert (
        response.status_code == 200
    ), "Fetcing YIT Contract {} failed, status code: {}".format(
        URLS[YIT][CONTRACTS], response.status_code
    )
    return response.json()[0].get("id", None)


def get_yit_event_types(access_token):
    response = requests.get(
        URLS[YIT][EVENTS],
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=REQUEST_TIMEOUT,
    )
    assert (
        response.status_code == 200
    ), " Fetching YIT event types {} failed, status code: {}".format(
        URLS[YIT][EVENTS], response.status_code
    )
    return response.json()


def create_dict_from_yit_events(list_of_events):
    events = {}
    for event in list_of_events:
        events[event["id"]] = event["operationName"]
    return events


@db.transaction.atomic
def create_kuntec_maintenance_units():
    json_data = get_json_data(URLS[KUNTEC][UNITS])
    no_io_din = 0
    num_created = 0
    objs_to_delete = set(
        MaintenanceUnit.objects.filter(provider=KUNTEC).values_list("id", flat=True)
    )
    for unit in json_data["data"]["units"]:
        names = []
        if "io_din" in unit:
            on_states = 0
            # example io_din field: {'no': 3, 'label': 'Muu työ', 'state': 0}
            for io in unit["io_din"]:
                on_states += 1
                names.append(io["label"])
        # If names, we have a unit with at least one io_din with State On.
        if len(names) > 0:
            filter = {
                "unit_id": unit["unit_id"],
                "names": names,
                "provider": KUNTEC,
            }
            num_created += handle_unit(filter, objs_to_delete)
        else:
            no_io_din += 1
    MaintenanceUnit.objects.filter(id__in=objs_to_delete).delete()
    logger.info(f"Discarding {no_io_din} Kuntec units that do not have a io_din data.")
    return num_created, len(objs_to_delete)


def get_yit_vehicles(access_token):
    response = requests.get(
        URLS[YIT][VEHICLES],
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=REQUEST_TIMEOUT,
    )
    assert (
        response.status_code == 200
    ), " Fetching YIT vehicles {} failed, status code: {}".format(
        URLS[YIT][VEHICLES], response.status_code
    )
    return response.json()


@db.transaction.atomic
def create_yit_maintenance_units(access_token):
    vehicles = get_yit_vehicles(access_token)
    num_created = 0
    objs_to_delete = set(
        MaintenanceUnit.objects.filter(provider=YIT).values_list("id", flat=True)
    )
    for unit in vehicles:
        names = [unit["vehicleTypeName"]]
        filter = {
            "unit_id": unit["id"],
            "names": names,
            "provider": YIT,
        }
        num_created += handle_unit(filter, objs_to_delete)

    MaintenanceUnit.objects.filter(id__in=objs_to_delete).delete()
    return num_created, len(objs_to_delete)


def get_yit_routes(access_token, contract, history_size):
    now = datetime.now()
    end = now.replace(tzinfo=zoneinfo.ZoneInfo("Europe/Helsinki")).strftime(
        TIMESTAMP_FORMATS[YIT]
    )
    start = (
        (now - timedelta(days=history_size))
        .replace(tzinfo=zoneinfo.ZoneInfo("Europe/Helsinki"))
        .strftime(TIMESTAMP_FORMATS[YIT])
    )
    params = {
        "contract": contract,
        "start": start,
        "end": end,
    }
    response = requests.get(
        URLS[YIT][ROUTES],
        headers={"Authorization": f"Bearer {access_token}"},
        params=params,
        timeout=REQUEST_TIMEOUT,
    )
    assert (
        response.status_code == 200
    ), "Fetching YIT routes {}, failed, status code: {}".format(
        URLS[YIT][ROUTES], response.status_code
    )
    return response.json()


def get_yit_access_token():
    """
    Note the IP address of the host calling Autori API (hosts YIT data) must be
    given for whitelistning.
    """
    assert settings.YIT_SCOPE, "YIT_SCOPE not defined in environment."
    assert settings.YIT_CLIENT_ID, "YIT_CLIENT_ID not defined in environment."
    assert settings.YIT_CLIENT_SECRET, "YIT_CLIENT_SECRET not defined in environment."
    data = {
        "grant_type": "client_credentials",
        "scope": settings.YIT_SCOPE,
        "client_id": settings.YIT_CLIENT_ID,
        "client_secret": settings.YIT_CLIENT_SECRET,
    }
    response = requests.post(URLS[YIT][TOKEN], data=data, timeout=REQUEST_TIMEOUT)
    assert (
        response.status_code == 200
    ), "Fetchin oauth2 token from YIT {} failed, status code: {}".format(
        URLS[YIT][TOKEN], response.status_code
    )
    access_token = response.json().get("access_token", None)
    return access_token


def is_nested_coordinates(coordinates):
    return bool(np.array(coordinates).ndim > 1)


def get_data_layer(url):
    if is_paikannuspalvelu_url(url):
        # GDAL cannot send the required identifying headers, so fetch the data here
        response = requests.get(
            url, headers=get_paikannuspalvelu_headers(), timeout=REQUEST_TIMEOUT
        )
        response.raise_for_status()
        ds = DataSource(response.text)
    else:
        ds = DataSource(url)
    assert len(ds) == 1
    return ds[0]


def get_unit_maintenance_instance(filter):
    is_created = False
    queryset = UnitMaintenance.objects.filter(**filter)

    if queryset.count() == 0:
        unit_maintenance = UnitMaintenance(**filter)
        is_created = True
    else:
        unit_maintenance = UnitMaintenance.objects.filter(**filter).first()
        if queryset.count() > 1:
            logger.warning(f"Found duplicate UnitMaintenance {filter}")

    return unit_maintenance, is_created


# Infraroad swithced from Fluentprogress to Routa as API provider
# Using current info, transforming that data into a list that existing functions can use
def transform_infraroad_routa(work):
    events = []
    for street in work:
        for geom in street["geometry"]:
            for task in street["tasks"]:
                timestamp = datetime.fromtimestamp(task["time"]).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                coords = f"({geom['x']} {geom['y']})"
                event_name = task["name"]

                events.append(
                    {"timestamp": timestamp, "coords": coords, "events": [event_name]}
                )
    return events


def _nonempty_str(value):
    return value is not None and str(value).strip() != ""


_NULL_WORD_IN_CONDITION_NOTE = re.compile(r"\bnull\b", re.IGNORECASE)
# The API appends an "<attention>N</attention>" marker to the user-entered note.
_ATTENTION_TAG_IN_CONDITION_NOTE = re.compile(
    r"<attention>.*?</attention>", re.IGNORECASE | re.DOTALL
)


_ATTENTION_CODE_IN_CONDITION_NOTE = re.compile(
    r"<attention>\s*(.*?)\s*</attention>", re.IGNORECASE | re.DOTALL
)
# Highest valid attention code per target. 0 = no attention.
# Ski: 1 = little snow, 2 = icy, 3 = sand on the trail.
# Ice: 1 = sand on the ice, 2 = water on the ice.
SKI_TRAIL_MAX_ATTENTION_CODE = 3
ICE_TRACK_MAX_ATTENTION_CODE = 2


def parse_condition_attention(value, max_code):
    """
    Extract the numeric code of the "<attention>N</attention>" marker the API appends
    to condition_note. Returns 0 when there is no marker or the code is empty/null.
    Unknown or out-of-range codes are logged and treated as 0.
    """
    if value is None:
        return 0
    match = _ATTENTION_CODE_IN_CONDITION_NOTE.search(str(value))
    if not match:
        return 0
    raw = match.group(1)
    if raw == "" or raw.lower() == "null":
        return 0
    try:
        code = int(raw)
    except ValueError:
        code = None
    if code is None or not 0 <= code <= max_code:
        logger.warning(f"Ignoring unknown condition attention code {raw!r}")
        return 0
    return code


def sanitize_maintenance_condition_note(value):
    """
    Normalize API/legacy condition_note for JSON: None becomes JSON null.
    Treats missing/blank, JSON null, the literal \"null\", and strings containing
    the word \"null\" (e.g. model garbage like null<attention>null</attention>) as absent.
    """
    if value is None:
        return None
    s = _ATTENTION_TAG_IN_CONDITION_NOTE.sub("", str(value)).strip()
    if not s:
        return None
    if s.lower() == "null":
        return None
    if _NULL_WORD_IN_CONDITION_NOTE.search(s):
        return None
    return s


def _bootstrap_sports_facility_name_without_translations(raw):
    """
    Display name when the source has no reliable per-language strings (e.g. ski
    maintenance). Uses the segment before the first '|' so piped placeholders are
    not stored verbatim on the unit.
    """
    if not _nonempty_str(raw):
        return ""
    text = str(raw).strip()
    first = text.split("|", 1)[0].strip()
    return first or text


def parse_trilingual_name(raw):
    """
    Parse finnish|swedish|english from the source name field.
    If there is no '|', use the same string for all languages.
    With two segments (fi|sv), English falls back to Finnish.
    """
    if raw is None:
        return "", "", ""
    text = str(raw).strip()
    if not text:
        return "", "", ""
    parts = [p.strip() for p in text.split("|")]
    if len(parts) == 1:
        n = parts[0]
        return n, n, n
    if len(parts) == 2:
        fi, sv = parts[0], parts[1]
        return fi, sv, fi
    return parts[0], parts[1], parts[2]


def apply_sport_facility_trilingual_names(unit, name_fi, name_sv, name_en):
    """Set unit.name, name_fi/sv/en (DB), and extra sport_names for sports imports."""
    sf = name_fi or ""
    sv = name_sv if name_sv else sf
    sen = name_en if name_en else sf
    unit.name = sf
    unit.name_fi = sf
    unit.name_sv = sv
    unit.name_en = sen
    extra = dict(unit.extra) if unit.extra else {}
    extra[SPORT_NAMES_UNIT_EXTRA_KEY] = {"fi": sf, "sv": sv, "en": sen}
    unit.extra = extra


def _services_unit_description_json_string(payload: dict) -> str:
    """
    Value for services_unit.description: a single JSON object as a Unicode string
    (json.dumps), never a Python dict.
    """
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _is_ski_trail_description_json(obj):
    return (
        isinstance(obj, dict)
        and "length" in obj
        and "lights" in obj
        and "condition_note" in obj
        and "description" not in obj
    )


def _is_ice_track_description_json(obj):
    return isinstance(obj, dict) and "condition_note" in obj and "description" in obj


def _ski_json_str(value):
    return "" if value is None else str(value)


def _add_condition_attention(payload, cur):
    attention = cur.get("condition_attention")
    if isinstance(attention, int) and not isinstance(attention, bool) and attention > 0:
        payload["condition_attention"] = attention


def merge_ski_trail_unit_description(
    existing_text,
    length=None,
    lights=None,
    condition_note=None,
    condition_attention=None,
) -> str:
    """
    Returns stringified JSON for services_unit.description:
    {"length":"","lights":"","condition_note":<str or JSON null>[,"condition_attention":N]}
    condition_attention is an int code (see parse_condition_attention), omitted when 0.
    None for length/lights/condition_note/condition_attention means leave the previous value when
    merging from API; condition_note is normalized (faulty \"null\" values -> JSON null).
    """
    cur = None
    if existing_text:
        try:
            parsed = json.loads(existing_text)
            if _is_ski_trail_description_json(parsed):
                cur = parsed
        except (json.JSONDecodeError, TypeError):
            pass
    if cur is None:
        cur = {"length": "", "lights": "", "condition_note": ""}
    if length is not None:
        cur["length"] = _ski_json_str(length)
    if lights is not None:
        cur["lights"] = _ski_json_str(lights)
    if condition_note is not None:
        cur["condition_note"] = condition_note
    if condition_attention is not None:
        cur["condition_attention"] = condition_attention
    cn_out = (
        sanitize_maintenance_condition_note(condition_note)
        if condition_note is not None
        else sanitize_maintenance_condition_note(cur.get("condition_note"))
    )
    payload = {
        "length": _ski_json_str(cur.get("length", "")),
        "lights": _ski_json_str(cur.get("lights", "")),
        "condition_note": cn_out,
    }
    _add_condition_attention(payload, cur)
    return _services_unit_description_json_string(payload)


def merge_ice_track_unit_description(
    existing_text, condition_note=None, description=None, condition_attention=None
) -> str:
    """
    Returns stringified JSON for services_unit.description:
    {"condition_note":<str or JSON null>,"description":"<html from API>"
     [,"condition_attention":N]} (int code, omitted when 0)
    None means leave previous value when existing JSON is ice-shaped.
    Non-JSON existing text is treated as legacy HTML and wrapped in description.
    condition_note is normalized like merge_ski_trail_unit_description.
    """
    cur = None
    if existing_text is not None and str(existing_text).strip():
        try:
            parsed = json.loads(existing_text)
            if _is_ice_track_description_json(parsed):
                cur = parsed
            else:
                # Other JSON shape or unknown structure — preserve raw text in description
                cur = {"condition_note": "", "description": str(existing_text)}
        except (json.JSONDecodeError, TypeError):
            cur = {"condition_note": "", "description": str(existing_text)}
    if cur is None:
        cur = {"condition_note": "", "description": ""}
    if condition_note is not None:
        cur["condition_note"] = condition_note
    if description is not None:
        cur["description"] = str(description)
    if condition_attention is not None:
        cur["condition_attention"] = condition_attention
    cn_out = (
        sanitize_maintenance_condition_note(condition_note)
        if condition_note is not None
        else sanitize_maintenance_condition_note(cur.get("condition_note"))
    )
    payload = {
        "condition_note": cn_out,
        "description": (
            "" if cur.get("description") is None else str(cur.get("description", ""))
        ),
    }
    _add_condition_attention(payload, cur)
    return _services_unit_description_json_string(payload)


def maintenance_import_property_value(properties, key):
    """
    Value for merging into description JSON: None if key absent (do not overwrite),
    otherwise string (empty string if API sent null).
    """
    if key not in properties:
        return None
    v = properties[key]
    if v is None:
        return ""
    return str(v)


def get_unit_maintenance_description_source(unit):
    """
    Current description text for merge_* helpers.
    With django-modeltranslation, the same JSON should live in description_fi/sv/en;
    read the first non-empty language column.
    """
    for lang_code, _ in settings.LANGUAGES:
        fname = f"description_{lang_code}"
        if hasattr(unit, fname):
            val = getattr(unit, fname, None)
            if val is not None and str(val).strip():
                return str(val)
    val = getattr(unit, "description", None)
    if val is not None and str(val).strip():
        return str(val)
    return None


def apply_maintenance_unit_description_json(unit, json_string: str) -> None:
    """
    Persist stringified JSON on Unit.description for all configured languages.
    Saving only ``description`` / partial update_fields leaves description_sv/en
    stale when modeltranslation is enabled.
    """
    unit.last_modified_time = timezone.now()
    update_fields = ["last_modified_time"]
    for lang_code, _ in settings.LANGUAGES:
        fname = f"description_{lang_code}"
        if hasattr(unit, fname):
            setattr(unit, fname, json_string)
            update_fields.append(fname)
    if len(update_fields) == 1:
        unit.description = json_string
        update_fields.append("description")
    unit.save(update_fields=update_fields)


def get_or_create_sports_facility_unit(
    geometry_id,
    name,
    description=None,
    address=None,
    zip_code=None,
    geometry=None,
    update_translation_names=True,
):
    """
    Get or create a Unit record for a sports facility (ski trail or ice track).

    Uses geometry_id with an offset to generate a unique Unit ID.
    Sports facilities use Unit IDs starting from 100000 to avoid conflicts.

    Args:
        geometry_id: The geometry_id from UnitMaintenanceGeometry (used as base for Unit ID)
        name: Name of the facility (optionally finnish|swedish|english)
        description: Deprecated, ignored; use merge_*_unit_description on the unit.
        address: Optional street address
        zip_code: Optional postal code
        geometry: Optional geometry object (will be transformed to PROJECTION_SRID)
        update_translation_names: If False (ski maintenance import), do not change
            names on an existing unit; new units get a single bootstrap name (first
            segment before ``|``). Geometry imports should pass True to apply piped names.

    Returns:
        Unit instance
    """

    # Use geometry_id + offset to generate unique Unit ID
    # Offset ensures we don't conflict with regular Unit IDs
    unit_id = SPORTS_FACILITY_UNIT_ID_OFFSET + geometry_id

    try:
        unit = Unit.objects.get(id=unit_id)
        unit_created = False
    except Unit.DoesNotExist:
        if not _nonempty_str(name):
            return None
        unit = Unit(id=unit_id)
        unit_created = True

    # Names: geometry / ice imports use piped translations; ski maintenance must not
    # overwrite existing name_fi/sv/en (see update_translation_names).
    if unit_created:
        if update_translation_names:
            name_fi, name_sv, name_en = parse_trilingual_name(name)
            if not name_fi:
                fallback = str(name).strip()
                name_fi = name_sv = name_en = fallback
            apply_sport_facility_trilingual_names(unit, name_fi, name_sv, name_en)
        else:
            bootstrap = _bootstrap_sports_facility_name_without_translations(name)
            if bootstrap:
                apply_sport_facility_trilingual_names(
                    unit, bootstrap, bootstrap, bootstrap
                )
    elif update_translation_names and _nonempty_str(name):
        name_fi, name_sv, name_en = parse_trilingual_name(name)
        if not name_fi:
            fallback = str(name).strip()
            name_fi = name_sv = name_en = fallback
        apply_sport_facility_trilingual_names(unit, name_fi, name_sv, name_en)
    if address:
        unit.street_address = address
    if zip_code:
        unit.address_zip = zip_code

    # Set geometry if provided (transform from DEFAULT_SRID to PROJECTION_SRID)
    if geometry:
        projection_srid = get_default_srid()

        # Clone and transform geometry
        geom = geometry.clone()
        if geom.srid != projection_srid:
            geom.transform(projection_srid)

        # For Point geometries, set location; for LineString, set geometry
        if isinstance(geometry, Point):
            unit.location = geom
        else:
            unit.geometry = geom

    unit.last_modified_time = timezone.now()
    unit.save()

    label = unit.name or f"id {unit_id}"
    if unit_created:
        logger.info(
            f"Created Unit {unit_id} for sports facility '{label}' (geometry_id: {geometry_id})"
        )
    else:
        logger.debug(
            f"Updated Unit {unit_id} for sports facility '{label}' (geometry_id: {geometry_id})"
        )

    return unit
