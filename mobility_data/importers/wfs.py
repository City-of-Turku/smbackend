import logging

import django.contrib.gis.gdal.geometries as gdalgeometries
from django import db
from django.conf import settings
from django.contrib.gis.gdal import DataSource
from django.contrib.gis.gdal.error import GDALException
from django.contrib.gis.geos import GEOSGeometry, MultiPolygon, Polygon
from munigeo.models import Municipality

from mobility_data.importers.accessibility_area_sites import (
    add_site_locations,
    merge_site_configs,
)
from mobility_data.importers.utils import (
    delete_mobile_units,
    get_or_create_content_type_from_config,
    get_street_name_translations,
    LANGUAGES,
    locates_in_turku,
    log_imported_message,
    MobileUnitDataBase,
    save_to_database,
    split_string_at_first_digit,
)

DEFAULT_SOURCE_DATA_SRID = 3877
DEFAULT_MAX_FEATURES = 10000
DEFAULT_WFS_TYPE = "string"
DEFAULT_WFS_VERSION = "1.0.0"
logger = logging.getLogger("mobility_data")

WFS_URL = (
    "{wfs_url}?service=WFS&version={wfs_version}&request=GetFeature&"
    "typeName={wfs_layer}&outputFormat=GML3&maxFeatures={max_features}"
)


@db.transaction.atomic
def delete_content_type_using_yaml_config(config):
    content_type_name = config["content_type_name"]
    delete_mobile_units(content_type_name)


class MobilityData(MobileUnitDataBase):
    def __init__(self):
        super().__init__()

    def add_feature(self, feature, config):
        municipality = None
        create_multipolygon = False
        if "create_multipolygon" in config:
            create_multipolygon = config["create_multipolygon"]

        if "include" in config:
            for attr, value in config["include"].items():
                if attr not in feature.fields:
                    return False
                # None value returns False as they are not the include value.
                if not feature[attr].as_string():
                    return False
                if value not in feature[attr].as_string():
                    return False
        if "exclude" in config:
            for attr, value in config["exclude"].items():
                if attr not in feature.fields:
                    return False
                # If value is None, continue as it is not possible do determine
                # if the value matches.
                if not feature[attr].as_string():
                    continue
                if value in feature[attr].as_string():
                    return False

        if "srid" in config:
            source_srid = config["srid"]
        else:
            source_srid = DEFAULT_SOURCE_DATA_SRID

        if config.get("locates_in_turku", False):
            if not locates_in_turku(feature.geom.wkt, source_srid):
                return False
        # If geometry contains multiple polygons and create_multipolygon attribute is True
        # create one multipolygon from the polygons.
        try:
            if (
                len(feature.geom.coords) > 1
                and create_multipolygon
                and isinstance(feature.geom, gdalgeometries.Polygon)
            ):
                polygons = []
                for coords in feature.geom.coords:
                    polygons.append(Polygon(coords, srid=source_srid))
                self.geometry = MultiPolygon(polygons, srid=source_srid)
            else:
                self.geometry = GEOSGeometry(feature.geom.wkt, srid=source_srid)
            self.geometry.transform(settings.DEFAULT_SRID)
        except GDALException as ex:
            logger.error(ex)
            return False
        if "municipality" in config:
            municipality = feature[config["municipality"]].as_string()
            if municipality:
                municipality_id = municipality.lower()
                self.municipality = Municipality.objects.filter(
                    id=municipality_id
                ).first()
        if "fields" in config:
            for attr, field in config["fields"].items():
                for lang, field_name in field.items():
                    # attr can have fallback definitons if None
                    if getattr(self, attr)[lang] is None:
                        getattr(self, attr)[lang] = feature[field_name].as_string()

        if "translate_fi_address_municipality_id" in config:
            municipality = Municipality.objects.filter(
                id=config["translate_fi_address_municipality_id"].lower()
            ).first()

        if "translate_fi_address_field" in config:
            address = feature[config["translate_fi_address_field"]].as_string()
            if not address[0].isdigit():
                street_name, street_number = split_string_at_first_digit(address)
            else:
                street_name = address
                street_number = ""
            muni = municipality if municipality else self.municipality
            translated_street_names = get_street_name_translations(
                street_name.strip(), muni
            )
            for lang in LANGUAGES:
                self.address[lang] = f"{translated_street_names[lang]} {street_number}"

        if "extra_fields" in config:
            for field, attr in config["extra_fields"].items():
                val = None

                if "wfs_field" in attr:
                    wfs_field = attr["wfs_field"]
                else:
                    logger.warning(f"No 'wfs_field' defined for {config}.")
                    return False

                if wfs_field in feature.fields:
                    if "wfs_type" in attr:
                        wfs_type = attr["wfs_type"]
                    else:
                        wfs_type = DEFAULT_WFS_TYPE
                    match wfs_type:
                        case "double":
                            val = feature[wfs_field].as_double()
                        case "int":
                            val = feature[wfs_field].as_int()
                        case "string":
                            val = feature[wfs_field].as_string()
                        case _:
                            logger.warning(
                                f"Unrecognizable 'wfs_type' {wfs_type}, using 'string'."
                            )
                            val = feature[wfs_field].as_string()
                self.extra[field] = val
        return True


def get_data_source(config, max_features):
    wfs_url = config.get("wfs_url", settings.TURKU_WFS_URL)
    wfs_version = config.get("wfs_version", DEFAULT_WFS_VERSION)
    url = WFS_URL.format(
        wfs_url=wfs_url,
        wfs_version=wfs_version,
        wfs_layer=config["wfs_layer"],
        max_features=max_features,
    )
    ds = DataSource(url)
    return ds


def is_valid_config(config):
    if "content_type_name" not in config:
        logger.warning(f"Discarding feature {config}, 'content_type_name' is required.")
        return False
    if "wfs_layer" not in config:
        logger.warning(f"Dicarding feature {config}, no wfs_layer defined.")
        return False
    return True


def read_wfs_objects(config, data_file=None):
    if "max_features" in config:
        max_features = config["max_features"]
    else:
        max_features = DEFAULT_MAX_FEATURES
    objects = []
    if data_file:
        ds = DataSource(data_file)
    else:
        ds = get_data_source(config, max_features)
    assert len(ds) == 1
    layer = ds[0]
    if not data_file and len(layer) >= max_features:
        logger.warning(
            f"{config['content_type_name']}: WFS returned {len(layer)} features, "
            f"which reaches max_features ({max_features}). The data is probably "
            "truncated, increase 'max_features' in the config."
        )
    for feature in layer:
        try:
            object = MobilityData()
            if object.add_feature(feature, config):
                objects.append(object)
        except Exception as e:
            logger.warning(f"Discarding feature {feature}, cause: {e}")
    return objects


def save_wfs_objects(config, objects):
    content_type = get_or_create_content_type_from_config(config["content_type_name"])
    num_created, num_deleted = save_to_database(objects, content_type)
    log_imported_message(logger, content_type, num_created, num_deleted)


def import_wfs_feature(config, data_file=None, cache=None):
    """
    Import the features of a content type. The cache is shared by the content types
    imported by the same command, e.g. the Föli stops of the accessibility area sites.
    """
    if not is_valid_config(config):
        return False
    objects = read_wfs_objects(config, data_file)
    if "site_locations" in config:
        add_site_locations(objects, config, cache)
    save_wfs_objects(config, objects)


def import_wfs_features_with_shared_sites(configs, data_files, cache=None):
    """
    Import content types with shared sites ('shared_with' in 'site_locations'), e.g. the walking and cycling
    areas of bus stops. Their areas are grouped into sites in one pass, so that a site gets the same id in all
    of them, and they are saved in one transaction. A data file of None reads the content type from the WFS.
    """
    if not all(is_valid_config(config) for config in configs):
        return False
    objects_by_config = [
        read_wfs_objects(config, data_file)
        for config, data_file in zip(configs, data_files)
    ]
    add_site_locations(
        [obj for objects in objects_by_config for obj in objects],
        merge_site_configs(configs),
        cache,
    )
    with db.transaction.atomic():
        for config, objects in zip(configs, objects_by_config):
            save_wfs_objects(config, objects)
