import logging
from collections import Counter, defaultdict

from django.conf import settings
from django.contrib.gis.geos import LineString

from .utils import fetch_json, MobileUnitDataBase

URL = "https://data.foli.fi/gtfs/"
CONTENT_TYPE_NAME = "FoliRoute"
logger = logging.getLogger("mobility_data")

SOURCE_DATA_SRID = 4326
# Maximum deviation in meters (DEFAULT_SRID units) allowed when simplifying the
# route shapes. Reduces the number of points while keeping the lines on the streets.
SIMPLIFY_TOLERANCE = 2
# The trunk lines of Föli, i.e. the lines shown on the Turku guide map.
TRUNK_LINES = [
    "1",
    "1A",
    "2",
    "2Y",
    "3",
    "3A",
    "4",
    "5",
    "5A",
    "6",
    "6A",
    "8",
    "9",
    "9A",
    "10",
    "10A",
]


def get_dataset_url():
    """
    Returns the URL of the latest Föli GTFS dataset. The unversioned paths
    return only information about the available datasets.
    """
    json_data = fetch_json(URL)
    return f"{URL}v0/{json_data['latest']}/"


def format_color(color):
    return f"#{color.lower()}" if color else None


def none_safe_key(*values):
    # Optional GTFS fields can be missing, and None cannot be compared with
    # strings, so the values are compared as strings.
    return tuple(str(value) for value in values)


def get_most_common(counter):
    # Ties are resolved by the value so that the result does not depend on
    # the order of the source data.
    return min(counter.items(), key=lambda item: (-item[1], none_safe_key(item[0])))[0]


def get_shape_geometry(shape_data):
    points = [(point["lon"], point["lat"]) for point in shape_data]
    geometry = LineString(points, srid=SOURCE_DATA_SRID)
    geometry.transform(settings.DEFAULT_SRID)
    return geometry.simplify(SIMPLIFY_TOLERANCE, preserve_topology=True)


class FoliRoute(MobileUnitDataBase):
    def __init__(self, route_data, direction_id, shape_id, headsign, geometry):
        super().__init__()
        self.name["fi"] = route_data["route_short_name"]
        self.description["fi"] = route_data.get("route_long_name")
        self.geometry = geometry
        self.extra["route_id"] = route_data["route_id"]
        self.extra["route_short_name"] = route_data["route_short_name"]
        self.extra["route_long_name"] = route_data.get("route_long_name")
        self.extra["route_color"] = format_color(route_data.get("route_color"))
        self.extra["route_text_color"] = format_color(
            route_data.get("route_text_color")
        )
        self.extra["direction_id"] = direction_id
        self.extra["shape_id"] = shape_id
        self.extra["headsign"] = headsign


def get_trunk_routes(dataset_url):
    """Returns the trunk line routes of the dataset as a dict by route_id."""
    routes = {
        route["route_id"]: route
        for route in fetch_json(f"{dataset_url}routes")
        if route.get("route_short_name") in TRUNK_LINES
    }
    missing_lines = set(TRUNK_LINES) - {
        route["route_short_name"] for route in routes.values()
    }
    if missing_lines:
        logger.warning(f"Föli lines not found in the data: {sorted(missing_lines)}")
    return routes


def count_trip_shapes(trips, routes):
    """
    Counts the trips of the routes by shape. Returns the shape counts by
    (route_id, direction_id) and the headsign counts by
    (route_id, direction_id, shape_id).
    """
    shape_counts = defaultdict(Counter)
    headsigns = defaultdict(Counter)
    num_trips_without_shape = 0
    for trip in trips:
        if trip.get("route_id") not in routes:
            continue
        # direction_id, shape_id and trip_headsign are optional in GTFS.
        shape_id = trip.get("shape_id")
        if not shape_id:
            num_trips_without_shape += 1
            continue
        key = (trip["route_id"], trip.get("direction_id"))
        shape_counts[key][shape_id] += 1
        if trip.get("trip_headsign"):
            headsigns[(*key, shape_id)][trip["trip_headsign"]] += 1
    if num_trips_without_shape:
        logger.warning(f"Skipped {num_trips_without_shape} Föli trips without a shape")
    return shape_counts, headsigns


def get_foli_routes():
    """
    Returns one FoliRoute for every direction of the trunk lines. A route
    direction has many trips with differing shapes, the shape used by most of
    the trips is used as the geometry of the direction.
    """
    dataset_url = get_dataset_url()
    routes = get_trunk_routes(dataset_url)
    shape_counts, headsigns = count_trip_shapes(
        fetch_json(f"{dataset_url}trips/all"), routes
    )

    objects = []
    # Sorted as strings, as the direction can be missing.
    for (route_id, direction_id), counts in sorted(
        shape_counts.items(), key=lambda item: none_safe_key(*item[0])
    ):
        shape_id = get_most_common(counts)
        shape_headsigns = headsigns[(route_id, direction_id, shape_id)]
        headsign = get_most_common(shape_headsigns) if shape_headsigns else None
        shape_data = fetch_json(f"{dataset_url}shapes/{shape_id}")
        if len(shape_data) < 2:
            logger.warning(f"Skipping Föli shape {shape_id}, too few points")
            continue
        objects.append(
            FoliRoute(
                routes[route_id],
                direction_id,
                shape_id,
                headsign,
                get_shape_geometry(shape_data),
            )
        )
    return objects
