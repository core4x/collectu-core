"""
Reading a configuration - a list of modules as json or yaml - and checking it, without running anything: each module
is deserialized with the configuration class of its module, and the configuration as a whole is checked (see
`models.validations.validate_configuration`).
"""
import os
import re
import json
import logging
import dataclasses
from collections import defaultdict
from typing import Any

# Internal imports.
import config
import data_layer
import models
import utils.hub_connection
import utils.secrets
from models.validations import ValidationError

logger = logging.getLogger(config.APP_NAME.lower() + '.' + __name__)

# Third-party imports (optional).
try:
    import yaml
except ImportError as e:
    yaml = None
    logger.error("Optional yaml package not installed! Some features may not be supported.")

_SURROGATE = re.compile("[\ud800-\udfff]")
"""A utf-16 surrogate: half of a character outside the basic multilingual plane, such as an emoji."""


def _join_surrogates(value: Any) -> Any:
    """
    Join the surrogate pairs in the strings of a deserialized configuration into the characters they encode.

    A string holding surrogates can not be encoded as utf-8, so the api fails to return a configuration containing one.
    A surrogate without its other half is replaced with U+FFFD.

    :param value: The deserialized configuration, or a part of it.

    :returns: The value, with every string in it repaired.
    """
    if isinstance(value, str):
        if _SURROGATE.search(value):
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return value
    if isinstance(value, list):
        return [_join_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {_join_surrogates(key): _join_surrogates(item) for key, item in value.items()}
    return value


def parse_configuration(content: str) -> Any:
    """
    Deserialize a configuration given as json or yaml.

    Json is tried first. Most configurations arrive as the output of `json.dumps`, which escapes a character outside the
    basic multilingual plane, such as an emoji, as a surrogate pair: "\\ud83d\\udfe2". PyYAML decodes each half of the
    pair on its own and leaves two lone surrogates in the string. The api then fails to serialize the configuration, and
    `yaml.dump` writes the halves into the configuration file as "\\uD83D\\uDFE2", so they come back on every load.
    The json parser joins the pair. PyYAML (yaml 1.1) also misreads some json, such as the number `1e3` as a string.

    Strings are repaired after parsing either way, so that a file which was written with lone surrogates loads
    correctly as well.

    :param content: The configuration as json or yaml.

    :returns: The deserialized configuration.

    :raises Exception: If the content is neither valid json nor valid yaml.
    """
    try:
        return _join_surrogates(json.loads(content))
    except (ValueError, TypeError):
        pass
    if not yaml:
        logger.warning("Yaml package is not installed, so a configuration can only be read as json.")
        raise Exception("Content seems not to be a valid json.")
    return _join_surrogates(_load_yaml(content))


def _load_yaml(content: str) -> Any:
    """
    Read yaml holding plain values only: a tag naming python code (e.g. `!!python/name:os.system`) is refused.

    The loader written in C is several times faster, but refuses the halves of a surrogate pair (see
    `parse_configuration`), and not every installation has it. So the loader written in Python has the last word.

    :param content: The yaml.
    :returns: The deserialized content.
    :raises yaml.YAMLError: If the content is no valid yaml.
    """
    try:
        return yaml.load(content, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except yaml.YAMLError:
        return yaml.safe_load(content)


def deserialize(cls, data: dict):
    """
    Deserializes the given data using the dataclass model.

    :param cls: The dataclass to use for deserialization.
    :param data: The data to deserialize.
    :return: The deserialized data.
    """
    valid_keys = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data) - valid_keys
    for key in unknown:
        details = []
        module_name = data.get('module_name')
        name = data.get('name')
        if module_name:
            details.append(str(module_name))
        if name:
            details.append(f"'{name}'")
        logger.warning(f"Unknown key '{key}' in configuration for module '{data.get('id', '-')}' ({', '.join(details)}) - ignoring.")
    return cls(**{k: v for k, v in data.items() if k in valid_keys})


def validate(content: str, downloads: list[dict] | None = None) -> tuple[list, list, dict[str, list[str]]]:
    """
    Deserializes the given stream using the configuration model.
    Possible validation errors are included in the returned error dictionary.
    The deserialized configuration will not be executed!

    A module which is not installed in the requested version is downloaded from the hub (if auto_download is
    enabled) - replacing the installed version of it. Unless a list is given as downloads: then nothing is
    downloaded, and what would be is appended to it ({id, module_name, version, installed_version}).
    A module installed in another version is then validated with that version, and one which is not installed
    at all is reported as an error, since its parameters can not be validated.

    :param content: The content of the configuration as yaml or json.
    :param downloads: If given, nothing is downloaded, and the modules which would be are appended to it.

    :returns: The configuration as deserialized configuration,
              as list of dicts, where the default attributes are not included (except the panel),
              and a dict of error messages with the module id (if it exists, otherwise '-') as key.
    """
    configuration = []
    errors = defaultdict(list)
    try:
        configuration_dict = parse_configuration(content)

        # If the file was empty, we create a default value.
        if not configuration_dict:
            configuration_dict = []

        # A configuration downloaded from the hub carries a placeholder wherever the hub
        # removed a secret before publishing it. The credential is simply not there, so it is
        # reported here rather than at connect time, where it surfaces as a failed login.
        for module_id, key in utils.secrets.placeholders(configuration_dict):
            errors[module_id].append("The parameter '{0}' holds no value. It was removed by "
                                     "the hub because it is secret. Please enter "
                                     "the value, or supply it at runtime with a dynamic variable "
                                     "such as ${{env.MY_PASSWORD}}.".format(key))

        for module_configuration in configuration_dict:
            try:
                # The editor only shows a module on the panel named in its configuration, so a module
                # without one (or with an empty one) would run, but be invisible. Unlike the other defaults,
                # the panel is therefore written into the configuration as well (the default of models.Module).
                if not module_configuration.get("panel"):
                    module_configuration["panel"] = models.Module.panel
                # Get the correct dataclass in accordance to the module_name.
                if not isinstance(module_configuration.get("module_name"), str):
                    errors[module_configuration.get("id", "-")].append("The module has no module_name.")
                    continue
                # Module names are not case sensitive. Written into the configuration in lower case, as they are
                # registered, so every module name compared later on is written the same way.
                module_name = data_layer.module_name(module_configuration["module_name"])
                module_configuration["module_name"] = module_name
                version = module_configuration.get("version", None)
                module = data_layer.registered_modules.get(module_name, None)
                not_found = False
                if module is None:
                    logger.info("Module '{0}' does not exist locally.".format(module_name))
                    not_found = True
                elif getattr(module, "version", None) != version:
                    logger.info("Module '{0}' with version '{1}' does not exist locally. "
                                "Your current version is: {2}."
                                .format(module_name, str(version), str(getattr(module, "version", "unknown"))))
                    not_found = True
                if not_found:
                    if not bool(int(os.environ.get('AUTO_DOWNLOAD', '0'))):
                        logger.error("Could not automatically search and download '{0}', "
                                     "since auto_download is disabled in your settings.ini file"
                                     .format(module_name))
                        errors[module_configuration.get("id", "-")].append(f"Unknown module_name '{module_name}' "
                                                                           f"or version '{version}'.")
                        continue
                    elif downloads is not None:
                        # Only validating: what starting would download is reported instead.
                        downloads.append({"id": module_configuration.get("id", "-"),
                                          "module_name": module_name,
                                          "version": version,
                                          "installed_version": getattr(module, "version", None)})
                        if module is None:
                            errors[module_configuration.get("id", "-")].append(
                                f"The module '{module_name}' is not installed, so its parameters can not be "
                                f"validated. Starting the configuration downloads version '{version}' of it "
                                f"from the hub.")
                            continue
                    # Try to fetch the module from hub.
                    elif not utils.hub_connection.download_module(module_name=module_name, version=version):
                        errors[module_configuration.get("id", "-")].append(
                            f"Unknown module_name '{module_name}', version '{version}', "
                            f"or communication with the hub has failed for other reasons. Please check the logs.")
                        continue
                    else:
                        module = data_layer.registered_modules.get(module_name, None)
                # Deserialize the module configuration using the according dataclass
                # and add it to the configuration list.
                module_schema = getattr(module, "Configuration", None)
                if module_schema is not None:
                    configuration.append(deserialize(module_schema, module_configuration))
                else:
                    errors[module_configuration.get("id", "-")].append(
                        "Invalid module. Could not find the configuration class. Please make sure the used "
                        "module contains a configuration definition.")
            except ValidationError as e:
                errors[module_configuration.get("id", "-")].extend(e.args[0])
            except (ValueError, TypeError) as e:
                # E.g. unexpected keywords in the configuration.
                errors[module_configuration.get("id", "-")].append(f"Invalid configuration: {e}")
            except Exception as e:
                errors[module_configuration.get("id", "-")].append(f"Something unexpected went wrong while trying "
                                                                   f"to deserialize configuration: {e}")

        # Configuration level validations.
        for module_id, error_list in models.validations.validate_configuration(configuration).items():
            errors[module_id].extend(error_list)

        # Pop the modules from the configuration list, for which an error occurred.
        configuration = [module_config for module_config in configuration if module_config.id not in errors]

    except Exception as e:
        configuration = []
        configuration_dict = []
        errors = {"-": ["Failed to validate configuration: {0}".format(str(e))]}
    # Make a 'normal' dict from the defaultdict().
    errors = dict(errors.items())
    return configuration, configuration_dict, errors
