import logging

import yaml
from django.core.management import BaseCommand, CommandError

from mobility_data.importers.utils import get_root_dir
from mobility_data.importers.wfs import (
    import_wfs_feature,
    import_wfs_features_with_shared_sites,
)

logger = logging.getLogger("mobility_data")

CONFIG_FILE = f"{get_root_dir()}/mobility_data/importers/data/wfs_importer_config.yml"


def get_yaml_config(file):
    return yaml.safe_load(open(file, "r", encoding="utf-8"))


def get_configured_cotent_type_names(config=None):
    if not config:
        config = get_yaml_config(CONFIG_FILE)
    return [f["content_type_name"] for f in config["features"]]


class Command(BaseCommand):
    config = get_yaml_config(CONFIG_FILE)
    # Read all the defined content types from the config
    choices = get_configured_cotent_type_names(config)

    def add_arguments(self, parser):
        parser.add_argument(
            "--data-file",
            action="append",
            help=(
                "Input data file. With several content types, either one file for all of them, "
                "or one file for each content type in the same order, e.g. "
                "--data-file walking.gml --data-file cycling.gml."
            ),
        )
        parser.add_argument(
            "--config-file",
            nargs="?",
            help="YAML config file for features.",
        )
        parser.add_argument(
            "content_type_names", nargs="*", help=", ".join(self.choices)
        )

    def handle(self, *args, **options):
        if options["config_file"]:
            self.config = get_yaml_config(options["config_file"])

        data_files = options["data_file"] or []
        if isinstance(data_files, str):
            data_files = [data_files]
        content_type_names = options["content_type_names"]
        if len(data_files) > 1 and len(data_files) != len(content_type_names):
            logger.warning(
                "Give one data file, or one data file for each content type. Nothing imported."
            )
            return

        # Check if ContentTypes given as arguments exists.
        if options["content_type_names"]:
            for content_type_name in options["content_type_names"]:
                if content_type_name not in self.choices:
                    logger.warning(
                        f"ContentType {content_type_name} not found in config, discarding..."
                    )

        features_by_name = {
            feature["content_type_name"]: feature for feature in self.config["features"]
        }
        imported_names = set()
        cache = {}
        failed = []
        for feature in self.config["features"]:
            name = feature["content_type_name"]
            if name in imported_names or not (
                options["config_file"] or name in content_type_names
            ):
                continue
            shared_with = feature.get("site_locations", {}).get("shared_with")
            try:
                if shared_with:
                    group = self.get_shared_sites_group(
                        name, shared_with, features_by_name
                    )
                    imported_names.update(group)
                    not_requested = [
                        group_name
                        for group_name in group
                        if group_name not in content_type_names
                    ]
                    if not_requested and not options["config_file"]:
                        logger.info(
                            f"Importing also {', '.join(not_requested)}, as it has the same sites as {name}."
                        )
                    import_wfs_features_with_shared_sites(
                        [features_by_name[group_name] for group_name in group],
                        self.get_data_files(group, content_type_names, data_files),
                        cache,
                    )
                else:
                    imported_names.add(name)
                    import_wfs_feature(
                        feature,
                        self.get_data_file(name, content_type_names, data_files),
                        cache,
                    )
            except Exception as e:
                logger.exception(f"Discarding content_type {name}: {e}")
                failed.append(f"{name}: {e!r}")
        if failed:
            raise CommandError(
                "Importing WFS content types failed:\n" + "\n".join(failed)
            )

    def get_shared_sites_group(self, name, shared_with, features_by_name):
        """
        Content types with shared sites, in the order of the config. They are always imported together,
        so that the areas of a site get the same site id in all of them.
        """
        missing = [
            shared_name
            for shared_name in shared_with
            if shared_name not in features_by_name
        ]
        if missing:
            raise ValueError(
                f"'shared_with' content types not found in config: {missing}"
            )
        group = [name, *shared_with]
        return [
            feature_name for feature_name in features_by_name if feature_name in group
        ]

    def get_data_file(self, name, content_type_names, data_files):
        if len(data_files) == 1:
            return data_files[0]
        if data_files and name in content_type_names:
            return data_files[content_type_names.index(name)]
        return None

    def get_data_files(self, group, content_type_names, data_files):
        """
        Data files of content types with shared sites. If data files are given, every content type
        of the group needs its own file, as a single file can not contain the data of all of them.
        """
        if not data_files:
            return [None] * len(group)
        if len(data_files) == 1 or not all(
            name in content_type_names for name in group
        ):
            raise ValueError(
                f"{', '.join(group)} are imported together, give a data file for each of them."
            )
        return [
            self.get_data_file(name, content_type_names, data_files) for name in group
        ]
