"""
Locations of the sites of accessibility areas, e.g. the bus stop or the school whose
accessibility areas (travel time zones) the WFS layer contains.

The WFS layers do not contain the location of the site, only its name (and for schools and
kindergartens an id that is sometimes missing). The site is located inside its smallest area,
so the site is matched by name to the service map units or Föli stops located inside that area.

Areas are grouped into sites by the Finnish name and location, as different sites can have the same
name (e.g. bus stops in different municipalities). The id of the site is stored in the extra field of
every area as "site_id". It is the name of the site, or for sites sharing a name, the name and the
municipality, e.g. "Asema (Kaarina)". If that is not unique either, a running number is added from
west to east, e.g. "Asema (Kaarina 1)". The frontend uses the site id as the name of the site in lists.

The locations are stored in the extra field of every area of the site as "site_locations",
a list of {"name", "lat", "lon"} dicts in WGS84 with "unit_id" or "stop_codes".
The list is empty if the site is not found, the importer logs a warning of those sites.

Configured in wfs_importer_config.yml:

  site_locations:
    source: units  # or foli_stops
    # Optional, for sites that can not be matched automatically. Keyed by the site id.
    overrides:
      Site id:
        unit_id: 1234  # or lat and lon (WGS84) and an optional name
    # Optional, other content types with the same sites, e.g. the cycling areas of the walking areas
    # of bus stops. They are always imported together, and their areas are grouped into sites in one pass,
    # so that the areas of a site get the same site id in all of the content types.
    shared_with:
      - OtherContentTypeName

If the locations can not be added (e.g. the Föli stops can not be fetched or the source is unknown),
SiteLocationError is raised and the content types are not imported, so that the previous areas are kept.
"""

import logging
from collections import defaultdict

from django.contrib.gis.geos import Point

from services.models import Unit

from .foli_stops import get_foli_stops
from .utils import get_municipality_name

logger = logging.getLogger("mobility_data")

SOURCE_UNITS = "units"
SOURCE_FOLI_STOPS = "foli_stops"
WGS84_SRID = 4326

# Words that tell the type of the site. Unit names can be in Finnish or Swedish, e.g. "Daghem Port Arthur".
SITE_TYPE_WORDS = {
    "school": ["koulu", "skola"],
    "kindergarten": ["päiväkoti", "päivähoito", "daghem"],
}
# Units located at a school or kindergarten that are not the site itself. Checked from the names of all languages.
EXCLUDED_UNIT_PREFIXES = ["pyöräpysäköinti", "cykelparkering", "bicycle parking"]
LANGUAGES = ["fi", "sv", "en"]
# Shorter words of a site name, e.g. "ja" of "Kärsämäen koulu ja päiväkoti", are not used in name matching.
MIN_MATCHED_WORD_LENGTH = 3


class SiteLocationError(Exception):
    pass


def normalize(name):
    return (name or "").strip().lower()


def get_site_type(name):
    name = normalize(name)
    for site_type, words in SITE_TYPE_WORDS.items():
        if any(word in name for word in words):
            return site_type
    return None


def get_word_stem(word):
    """Word without the genitive ending, e.g. "moikoisten" -> "moikoiste", so that it matches also "moikoinen"."""
    if len(word) > 4 and word.endswith("n"):
        return word[:-1]
    return word


def get_name_stems(name):
    """Stems of the words of the name. The unit part after a comma is ignored."""
    return [get_word_stem(word) for word in normalize(name).split(",")[0].split()]


def get_name_words(name):
    return normalize(name).replace("-", " ").replace("(", " ").split()


def stem_matches_word(stem, word):
    """E.g. "arthuri" (of "Arthurin") matches "arthur" of the Swedish name "Daghem Port Arthur"."""
    return word.startswith(stem) or (len(word) >= 4 and stem.startswith(word))


def name_matches(stems, name):
    """
    Whether every stem, except the type words (e.g. "koulu") and short words, matches a word of the name.
    """
    type_words = {word for words in SITE_TYPE_WORDS.values() for word in words}
    stems = [
        stem
        for stem in stems
        if stem not in type_words and len(stem) >= MIN_MATCHED_WORD_LENGTH
    ]
    words = get_name_words(name)
    return bool(stems) and all(
        any(stem_matches_word(stem, word) for word in words) for stem in stems
    )


def edit_distance(a, b):
    """Number of single character edits between two strings."""
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current = [i]
        for j, char_b in enumerate(b, start=1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (char_a != char_b),
                )
            )
        previous = current
    return previous[len(b)]


def to_wgs84(point):
    return point.transform(WGS84_SRID, clone=True)


def to_location(name, point, **ids):
    wgs84_point = to_wgs84(point)
    return {
        "name": name,
        **ids,
        "lat": round(wgs84_point.y, 6),
        "lon": round(wgs84_point.x, 6),
    }


def get_unit_names(unit):
    return [
        normalize(getattr(unit, f"name_{lang}", None))
        for lang in LANGUAGES
        if getattr(unit, f"name_{lang}", None)
    ]


def unit_to_location(unit):
    return to_location(unit.name_fi or unit.name, unit.location, unit_id=unit.id)


def find_site_unit(site_name, unit_id, area, largest_area):
    """
    Find the public service map unit of a school or kindergarten.
    1. The unit with the id of the data, if it is inside the largest area of the site. The id is not
       guaranteed to be a service map unit id, so a unit elsewhere is not used.
    2. A unit inside the smallest area with the same name.
    3. A unit inside the smallest area of the same type (school or kindergarten) whose name has a word
       beginning with the stem of every word of the site name except the type word, e.g. "Kastun päiväkoti"
       -> "Kastun päiväkoti (Pyörämäentie 4)", but "Turun normaalikoulu" does not match "Turun Steiner-koulu".
    Of several units, the one closest to the center of the area is used.
    """
    public_units = Unit.objects.filter(public=True, location__isnull=False)
    if unit_id:
        unit = public_units.filter(id=unit_id).first()
        if unit and largest_area.contains(unit.location):
            return unit
        if unit:
            logger.warning(
                f"Unit {unit_id} of '{site_name}' is outside the areas of the site, matching by name."
            )

    units = list(public_units.filter(location__within=area))
    if not units:
        return None
    center = area.centroid
    units.sort(key=lambda unit: unit.location.distance(center))

    site_name_normalized = normalize(site_name)
    for unit in units:
        if site_name_normalized in get_unit_names(unit):
            return unit

    site_type = get_site_type(site_name)
    if site_type is None:
        return None
    stems = get_name_stems(site_name)
    for unit in units:
        names = get_unit_names(unit)
        if any(
            name.startswith(prefix)
            for name in names
            for prefix in EXCLUDED_UNIT_PREFIXES
        ):
            continue
        if any(
            get_site_type(name) == site_type and name_matches(stems, name)
            for name in names
        ):
            return unit
    return None


def find_site_stops(site_name, area, stops):
    """
    Find the Föli stops of a bus stop inside its smallest area.
    1. Stops with the same name, usually one on each side of the street.
    2. Stops with the same name except for one character (e.g. "Jakon Bremerin katu" -> "Jakob Bremerin katu")
       or the first street of an intersection (e.g. "Markulantie x Raunistulan puistotie" -> "Markulantie").
    3. Platforms of a terminal (e.g. "Kauppatori A1", "Linja-autoasema, laituri 2") as one location
       in the middle of them, so that a terminal is not shown with a dozen markers.
    """
    site_name_normalized = normalize(site_name)
    # The bounding box is checked first, as a site is compared to all stops.
    min_x, min_y, max_x, max_y = area.extent
    prepared_area = area.prepared
    stops = [
        stop
        for stop in stops
        if min_x <= stop.geometry.x <= max_x
        and min_y <= stop.geometry.y <= max_y
        and prepared_area.contains(stop.geometry)
    ]

    def stop_name(stop):
        return normalize(stop.name["fi"])

    def stop_locations(matches):
        return [
            to_location(
                stop.name["fi"], stop.geometry, stop_codes=[stop.extra["stop_code"]]
            )
            for stop in matches
        ]

    matches = [stop for stop in stops if stop_name(stop) == site_name_normalized]
    if matches:
        return stop_locations(matches)

    intersection_street = site_name_normalized.split(" x ")[0]
    matches = [
        stop
        for stop in stops
        if (
            len(site_name_normalized) > 8
            and edit_distance(stop_name(stop), site_name_normalized) <= 1
        )
        or stop_name(stop) == intersection_street
    ]
    if matches:
        return stop_locations(matches)

    platforms = [
        stop
        for stop in stops
        if stop_name(stop).startswith(f"{site_name_normalized} ")
        or stop_name(stop).startswith(f"{site_name_normalized},")
    ]
    if platforms:
        center = Point(
            sum(stop.geometry.x for stop in platforms) / len(platforms),
            sum(stop.geometry.y for stop in platforms) / len(platforms),
            srid=platforms[0].geometry.srid,
        )
        return [
            to_location(
                site_name,
                center,
                stop_codes=sorted(stop.extra["stop_code"] for stop in platforms),
            )
        ]
    return []


def get_override_locations(site_id, site_name, override):
    if "unit_id" in override:
        unit = Unit.objects.filter(
            id=override["unit_id"], public=True, location__isnull=False
        ).first()
        if unit:
            return [unit_to_location(unit)]
        logger.warning(
            f"Unit {override['unit_id']} of the override of '{site_id}' not found."
        )
        return []
    if "lat" in override and "lon" in override:
        return [
            {
                "name": override.get("name", site_name),
                "lat": override["lat"],
                "lon": override["lon"],
            }
        ]
    logger.warning(
        f"Invalid override of '{site_id}', 'unit_id' or 'lat' and 'lon' required."
    )
    return []


def fetch_stops(cache):
    """
    Föli stops, fetched once per cache, so that the content types imported by the same command
    use the same stops. Raises SiteLocationError if the fetch fails, the failure is cached too.
    """
    if "foli_stops" not in cache:
        try:
            cache["foli_stops"] = get_foli_stops()
        except Exception as e:
            cache["foli_stops"] = None
            cache["foli_stops_error"] = e
    if cache["foli_stops"] is None:
        raise SiteLocationError(
            f"Could not fetch Föli stops for accessibility area sites: {cache['foli_stops_error']}"
        )
    return cache["foli_stops"]


def group_sites(objects):
    """
    Group the areas into sites by the Finnish name and location. The site is inside all of its areas,
    so the areas are added from the smallest to the largest to the site of the same name whose smallest
    area is inside the area. Of several such sites, the one closest to the center of the area is used.
    Returns a list of (site id, site name, areas), areas sorted from the smallest to the largest.
    """
    areas_by_name = defaultdict(list)
    for obj in objects:
        if obj.name["fi"]:
            areas_by_name[obj.name["fi"]].append(obj)

    sites = []
    for site_name, areas in areas_by_name.items():
        clusters = []
        for area in sorted(areas, key=lambda area: area.geometry.area):
            candidates = [
                cluster
                for cluster in clusters
                if area.geometry.contains(cluster["point"])
            ]
            if candidates:
                center = area.geometry.centroid
                cluster = min(
                    candidates, key=lambda cluster: cluster["point"].distance(center)
                )
            else:
                cluster = {"point": area.geometry.point_on_surface, "areas": []}
                clusters.append(cluster)
            cluster["areas"].append(area)

        if len(clusters) == 1:
            sites.append((site_name, site_name, clusters[0]["areas"]))
            continue
        for site_id, cluster in zip(get_site_ids(site_name, clusters), clusters):
            sites.append((site_id, site_name, cluster["areas"]))
    return sites


def get_site_ids(site_name, clusters):
    """
    Ids of the sites sharing a name, e.g. "Asema (Kaarina)". Sites in the same (or an unknown)
    municipality are numbered from west to east, e.g. "Asema (Kaarina 1)" or "Asema (1)".
    """
    municipalities = [get_municipality_name(cluster["point"]) for cluster in clusters]
    clusters_by_municipality = defaultdict(list)
    for index, municipality in enumerate(municipalities):
        clusters_by_municipality[municipality].append(index)

    site_ids = [None] * len(clusters)
    for municipality, indexes in clusters_by_municipality.items():
        if len(indexes) == 1:
            site_ids[indexes[0]] = f"{site_name} ({municipality or 1})"
            continue
        indexes.sort(
            key=lambda index: (clusters[index]["point"].x, clusters[index]["point"].y)
        )
        for number, index in enumerate(indexes, start=1):
            prefix = f"{municipality} " if municipality else ""
            site_ids[index] = f"{site_name} ({prefix}{number})"
    return site_ids


def merge_site_configs(configs):
    """
    Combine the configs of content types with shared sites, so that their areas can be grouped into sites
    in one pass. The content types must use the same source, the overrides of all of them are used.
    """
    sources = {config["site_locations"].get("source") for config in configs}
    names = ", ".join(config["content_type_name"] for config in configs)
    if len(sources) != 1:
        raise SiteLocationError(
            f"{names}: content types with shared sites must have the same site_locations source."
        )
    overrides = {}
    for config in configs:
        overrides.update(config["site_locations"].get("overrides") or {})
    return {
        "content_type_name": names,
        "site_locations": {"source": sources.pop(), "overrides": overrides},
    }


def add_site_locations(objects, config, cache=None):
    """
    Add the site ids and locations to the extra field of the accessibility areas (MobilityData objects of
    the WFS importer). The objects can be of several content types with shared sites, with the config
    combined by merge_site_configs. The cache is shared by the content types imported by the same command.
    Raises SiteLocationError if the locations can not be added.
    """
    if cache is None:
        cache = {}
    site_config = config["site_locations"]
    source = site_config.get("source")
    if source not in (SOURCE_UNITS, SOURCE_FOLI_STOPS):
        raise SiteLocationError(
            f"{config['content_type_name']}: unknown site_locations source '{source}'."
        )
    overrides = site_config.get("overrides") or {}

    stops = fetch_stops(cache) if source == SOURCE_FOLI_STOPS else None

    sites = group_sites(objects)
    not_found = []
    for site_id, site_name, areas in sites:
        smallest_area = areas[0].geometry
        largest_area = areas[-1].geometry

        if site_id in overrides:
            locations = get_override_locations(site_id, site_name, overrides[site_id])
        elif source == SOURCE_UNITS:
            unit_id = next(
                (
                    area.extra.get("kohde_ID")
                    for area in areas
                    if area.extra.get("kohde_ID")
                ),
                None,
            )
            unit = find_site_unit(site_name, unit_id, smallest_area, largest_area)
            locations = [unit_to_location(unit)] if unit else []
        else:
            locations = find_site_stops(site_name, smallest_area, stops)

        if not locations:
            not_found.append(site_id)
        for area in areas:
            area.extra["site_id"] = site_id
            area.extra["site_locations"] = locations

    if not_found:
        logger.warning(
            f"{config['content_type_name']}: location not found for {len(not_found)} of {len(sites)} sites: "
            f"{', '.join(sorted(not_found))}. Add them to 'overrides' in the config if needed."
        )
