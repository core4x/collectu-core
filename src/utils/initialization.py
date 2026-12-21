"""
Gets executed at start-up and sets all (default) environment variables given in the config file.
Furthermore, all defined third party requirements are checked and installed.
"""
from configparser import ConfigParser
import io
import os
import re
import logging
import uuid
import socket
import importlib.metadata
import secrets
import string
import base64

# Internal imports.
import config
import data_layer
import utils.default_settings
import utils.files
import utils.hierarchy
import utils.plugin_interface

# Third party imports.
# requests is imported below in order to be able to install third-party requirements on start-up.

logger = logging.getLogger(config.APP_NAME.lower() + '.' + __name__)
"""The logger instance."""

APP_ID_PATH: str = os.path.join("..", "data", "app_id")
"""
Where the app id is kept: in the data directory, and nowhere else - the environment variable APP_ID names one instead.

Not in the settings file: a recreated container starts with a new one, while the data directory is what a container keeps
(the volume the compose file of the readme mounts). An app which loses its id registers at the hub a second time.
"""


def _remembered_app_id() -> str | None:
    """
    The app id this installation ran with before, as the data directory remembers it.

    :returns: The app id, or None if none is remembered. As it was written: an app id is whatever the app was given,
        not necessarily one this app generated.
    """
    try:
        with open(APP_ID_PATH, encoding=config.ENCODING) as file:
            value = file.read().strip()
        return value or None
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("Could not read the app id remembered in {0}: {1}".format(APP_ID_PATH, str(e)))
        return None


def _app_id() -> str:
    """
    The app id this installation runs with: the one the environment names (APP_ID), else the one the data directory
    remembers, else a new one.

    :returns: The app id.
    """
    if os.environ.get("APP_ID", False):
        return os.environ["APP_ID"]
    remembered = _remembered_app_id()
    if remembered:
        logger.info(f"Took the app_id this installation ran with before from {APP_ID_PATH}: {remembered}")
        return remembered
    logger.info(f"Welcome to {config.APP_NAME}.")
    generated = str(uuid.uuid4())
    logger.info(f"Auto-generated app_id: {generated}")
    return generated


def _remember_app_id(app_id: str) -> None:
    """
    Remember the app id this installation runs with in the data directory, wherever it came from - so that it is
    still known when the settings file or the environment variable that named it is gone.

    A failure is reported and nothing more: the app runs with its id either way.

    :param app_id: The app id.
    """
    if _remembered_app_id() == app_id:
        return
    try:
        os.makedirs(os.path.dirname(APP_ID_PATH), exist_ok=True)
        utils.files.write_text(APP_ID_PATH, app_id + "\n")
    except OSError as e:
        logger.warning("Could not remember the app id in {0}: {1}. In a container it is lost with the container "
                       "unless APP_ID is set or the data directory is a volume.".format(APP_ID_PATH, str(e)))


def _normalize_package_name(name: str) -> str:
    """
    Normalize a distribution name for comparison, following PEP 503.

    'ruamel.yaml', 'ruamel-yaml' and 'Ruamel_YAML' all name the same distribution, but
    requirements.txt and the installed metadata do not have to spell it the same way.

    :param name: The distribution name as written.
    :returns: The normalized name.
    """
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _read_pinned_requirements(path: str, into: dict[str, tuple[str, str]]):
    """
    Read the '=='-pinned requirements of a requirements file into the given dict.

    :param path: The requirements file to read.
    :param into: The dict to fill, keyed by normalized name with (name as written, version).
    """
    with open(path, "r") as requirements_file:
        for line in requirements_file.read().splitlines():
            line = line.split("#", 1)[0].strip()
            if "==" in line:
                package_name, version = line.split("==", 1)
                package_name = package_name.strip()
                into[_normalize_package_name(package_name)] = (package_name, version.strip())


def check_installed_app_packages():
    """
    Compares the installed app packages with the ones listed in the requirements.txt file.
    If a package is missing, an exception is raised. If a version differs, a critical log message is printed.
    """
    # Get all installed packages.
    installed_packages = {_normalize_package_name(pkg.metadata['Name']): pkg.version
                          for pkg in importlib.metadata.distributions() if pkg.metadata['Name']}

    # Get all required packages from requirements.txt, keyed by normalized name.
    required_packages: dict[str, tuple[str, str]] = {}

    # If we have an interface module, we check those requirements as well.
    if os.path.exists("interface/requirements.txt"):
        # If MCP server is enabled.
        if bool(int(os.environ.get('MCP', '0'))):
            _read_pinned_requirements("interface/requirements-mcp.txt", required_packages)
        _read_pinned_requirements("interface/requirements.txt", required_packages)

    # The main requirements (overwrite the one of the interface).
    _read_pinned_requirements("requirements.txt", required_packages)

    auto_install = bool(int(os.environ.get('AUTO_INSTALL', '0')))

    # Compare the installed and required packages.
    for normalized_name, (package_name, version) in sorted(required_packages.items()):
        installed_version = installed_packages.get(normalized_name)
        if installed_version == version:
            continue

        required_package_str = f"{package_name}=={version}"
        if installed_version is None:
            if auto_install:
                logger.error("Missing package installation: {0}. Attempting to install..."
                             .format(required_package_str))
                utils.plugin_interface.install_plugin_requirement(package=required_package_str)
            else:
                logger.critical("Missing package installation: {0}. AUTO_INSTALL is disabled, skipping installation."
                                .format(required_package_str))
        else:
            logger.error("Package version {0} differs from the one defined in requirements.txt: {1}."
                         .format(installed_version, required_package_str))
            if auto_install:
                utils.plugin_interface.install_plugin_requirement(package=required_package_str)
            else:
                logger.critical("Wrong package version: {0}. AUTO_INSTALL is disabled, skipping upgrade."
                                .format(required_package_str))


def reports_to_hub() -> bool:
    """
    The setting REPORT_TO_HUB: whether this app reports to the hub and takes tasks from it. If not, it does not contact
    the hub on its own at all.

    :returns: False if the setting turns it off (0, false, no or off). It is on by default.
    """
    return os.environ.get("REPORT_TO_HUB", "").strip().lower() not in ("0", "false", "no", "off")


def needs_hub_username() -> bool:
    """
    :returns: Whether the hub has to be asked whom the api access token belongs to: the app reports to the hub, has a
        token, and does not know the username yet.
    """
    return bool(reports_to_hub() and os.environ.get("HUB_API_ACCESS_TOKEN") and not os.environ.get("HUB_USERNAME"))


def _write_settings_file(path: str, parser: ConfigParser):
    """
    Write the settings back into the settings file. If that fails, the existing file is kept.

    Caution: the parser turns the name of every setting into lower case.

    :param path: The path of the settings file.
    :param parser: The settings.
    :raises OSError: If the file can not be written.
    """
    content = io.StringIO()
    parser.write(content)
    utils.files.write_text(path, content.getvalue())


def _settings_parser() -> ConfigParser:
    """
    A parser of the settings file, which takes every value as it is written: a password may contain a '%', which would
    start a reference to another setting otherwise, and '%off' would be an error.

    :returns: The parser. A comment is a setting without a value, so it is kept when the settings are written back.
    """
    return ConfigParser(comment_prefixes='/', allow_no_value=True, interpolation=None)


def _read_settings_file(path: str) -> ConfigParser:
    """
    Read the settings file.

    :param path: The path of the settings file.
    :returns: The settings.
    :raises FileNotFoundError: If the file does not exist.
    :raises configparser.Error: If the file is not a valid settings file.
    """
    parser = _settings_parser()
    with open(path, encoding=config.ENCODING) as settings_file:
        parser.read_file(settings_file)
    return parser


def complete_settings_file(path: str) -> ConfigParser:
    """
    Read the settings file, and add the settings it lacks with their defaults: all of them on the first start, and
    after an update the ones the new version brought. What the file has is not changed. A setting which permits
    something stays off if its line is missing in an existing file (see `Setting.if_deleted`).

    If the file can not be written, the added settings apply to this run of the app all the same.

    :param path: The path of the settings file, which may not exist yet.
    :returns: The settings.
    :raises configparser.Error: If the file is not a valid settings file. It is left as it is.
    """
    try:
        parser = _read_settings_file(path)
    except FileNotFoundError:
        parser = _settings_parser()
    missing = [setting for setting in utils.default_settings.DEFAULT_SETTINGS
               if not parser.has_option("env", setting.name)]
    if missing:
        is_new = not parser.has_section("env")
        values = {setting.name: setting.default if is_new or setting.if_deleted is None else setting.if_deleted
                  for setting in missing}
        parser.read_string("[env]\n" + "".join(f"# {setting.description}\n{setting.name} = {values[setting.name]}\n"
                                               for setting in missing))
        names = ", ".join(setting.name for setting in missing)
        try:
            _write_settings_file(path, parser)
            logger.info("Added the settings which {0} did not have: {1}.".format(config.SETTINGS_FILENAME, names))
        except OSError as e:
            logger.warning("Could not write the settings which {0} does not have. The defaults are used for: {1}. "
                           "Error was: {2}"
                           .format(config.SETTINGS_FILENAME, names, str(e)))
    return parser


def load_and_process_settings_file() -> bool:
    """
    Load the ini file and set the environment variables (if not already defined by e.g. docker-compose).

    :return: True if a password or an app description was generated, as on the first start, false otherwise.
    """
    try:
        settings_path = "../" + config.SETTINGS_FILENAME
        parser = complete_settings_file(settings_path)

        updated: bool = False
        """Indicates if the config was updated e.g. when auto-generating a local_admin_password."""

        # Set the environment variables if not already defined.
        for name, value in parser.items('env'):
            if name.lower() == "app_id":
                # Not taken from the settings file: the environment or the data directory names it (see APP_ID_PATH).
                continue
            elif name.lower() == "local_admin_password" and not os.environ.get(name.upper(), False):
                if not bool(value.strip()):
                    value = ''.join(secrets.choice(string.ascii_letters + string.digits + "!$&*+-<>?@_") for _ in range(16))
                    parser.set('env', name.lower(), value)
                    updated = True
                    # The value itself is deliberately not logged. Log records are mirrored into
                    # data_layer.latest_logs and reported to the hub and every configured
                    # mothership, which would put the admin password on the wire and into a
                    # remote log. It is written to the settings file just below.
                    logger.info("Auto-generated a local_admin_password. "
                                "You find it as 'local_admin_password' in your {0}."
                                .format(config.SETTINGS_FILENAME))
                os.environ[name.upper()] = value
                data_layer.settings[name.upper()] = str(value)
            # If no app_description is set, we generate one.
            elif name.lower() == "app_description" and not os.environ.get(name.upper(), False):
                if not bool(value.strip()):
                    value = socket.gethostname()
                    parser.set('env', name.lower(), value)
                    updated = True
                    logger.info(f"Auto-generated app_description: {value}")
                os.environ[name.upper()] = value
                data_layer.settings[name.upper()] = str(value)
            # Set in settings but not in env.
            elif not os.environ.get(name.upper(), False) and not name.startswith("#"):
                # We do not set empty hub_api_access_token values, as it would appear in frontend settings empty and overwrite existing ones if saved.
                if name.lower() == "hub_api_access_token" and not bool(value.strip()):
                    continue
                os.environ[name.upper()] = str(value)
                data_layer.settings[name.upper()] = str(value)
            # Set in env.
            elif os.environ.get(name.upper(), False):
                # Already set environment variables.
                data_layer.settings[name.upper()] = os.environ.get(name.upper())

        # Whichever named it - the environment or this start: the data directory remembers it.
        app_id = _app_id()
        os.environ["APP_ID"] = app_id
        data_layer.settings["APP_ID"] = app_id
        _remember_app_id(app_id)

        # Safe GIT_ACCESS_TOKEN (base64-encoded) as file.
        # Guarded on its own, so a malformed token cannot abort the rest of the initialization
        # below - the api access token in particular.
        git_access_token = os.environ.get("GIT_ACCESS_TOKEN", False)
        if git_access_token:
            try:
                decoded_token = base64.b64decode(git_access_token).decode("utf-8")
                token_path = "../git_access_token.txt"
                with open(token_path, 'w') as file:
                    file.write(decoded_token)
                # The file is an ssh private key, and ssh refuses a key others can read.
                try:
                    os.chmod(token_path, 0o600)
                except OSError as e:
                    logger.warning("Could not restrict the permissions of {0}: {1}".format(token_path, str(e)))
                logger.info("Successfully updated git_access_token.txt file with your git token.")
            except Exception as e:
                logger.error("Could not store the GIT_ACCESS_TOKEN: {0}".format(str(e)), exc_info=config.EXC_INFO)

        # Load the api_access_token.txt file if it exists.
        api_access_token_path = '../api_access_token.txt'
        try:
            if os.path.exists(api_access_token_path):
                with open(api_access_token_path, 'r') as file:
                    if os.environ.get("HUB_API_ACCESS_TOKEN", False):
                        logger.warning("Existing HUB_API_ACCESS_TOKEN is overwritten by {0}"
                                       .format(api_access_token_path))
                    os.environ["HUB_API_ACCESS_TOKEN"] = file.read().strip()
                    logger.info("Read HUB_API_ACCESS_TOKEN from file ({0}).".format(api_access_token_path))
            else:
                if not os.environ.get("HUB_API_ACCESS_TOKEN", False):
                    logger.warning("API access token file 'api_access_token.txt' does not exist...")
        except Exception as e:
            logger.error("Something went wrong loading API access token: {0}".format(str(e)), exc_info=config.EXC_INFO)

        if needs_hub_username():
            # Third party imports.
            try:
                import requests
                # Bound under its own name, not as `utils.resilient_session`. An
                # `import utils.x` here would make `utils` a local of this whole function,
                # and every other `utils.` in it - the hierarchy refresh below among them -
                # would raise UnboundLocalError on the path where this branch is skipped.
                from utils import resilient_session
            except ImportError:
                logger.error("Could not get your current username. "
                                "Authentication with hub '{0}' failed. Requests package is not installed. Retrying later..."
                                .format(config.HUB_TEST_TOKEN_ADDRESS))
            else:
                session = resilient_session.create_resilient_session()
                session.headers = {"Authorization": f"Bearer {os.environ.get('HUB_API_ACCESS_TOKEN')}"}
                try:
                    response = session.get(url=config.HUB_TEST_TOKEN_ADDRESS, timeout=(5, 5))
                    response.raise_for_status()
                    username = response.json().get("username")
                    logger.info("Your authentication token belongs to {0}.".format(username))
                    os.environ["HUB_USERNAME"] = username
                except Exception as e:
                    logger.error("Could not get your current username. "
                                "Authentication with hub '{0}' failed. You may be using an invalid api access token: {1}. "
                                "Please check or create an api access token on your hub profile."
                                .format(config.HUB_TEST_TOKEN_ADDRESS, str(e)), exc_info=config.EXC_INFO)

        # Write updated settings.ini file.
        if updated:
            _write_settings_file(settings_path, parser)

        # Everything the path is built from is now set, including the hub username if it
        # could be resolved above. If it could not, main.py keeps retrying and refreshes
        # again once it arrives.
        utils.hierarchy.refresh()

        logger.info(f"Successfully initialized app using {config.SETTINGS_FILENAME}.")
        return updated
    except Exception as e:
        logger.error("Could not initialize application: {0}".format(str(e)))
        return False


def update_env_variables():
    """
    Sets the environment variables and the settings.ini to the current values in data_layer.settings.
    """
    try:
        settings_path = "../" + config.SETTINGS_FILENAME
        parser = _read_settings_file(settings_path)

        for key, value in data_layer.settings.items():
            os.environ[key] = value
            if key == "APP_ID":
                # Kept in the data directory, never in the settings file (see APP_ID_PATH).
                _remember_app_id(value)
                continue
            parser.set('env', key.lower(), value)

        _write_settings_file(settings_path, parser)

        # A hierarchy level may have just been edited. The derived path is not one of the
        # settings above - it is not the operator's to set - so it has to be rebuilt here.
        utils.hierarchy.refresh()

        logger.info(f"Successfully updated environment variables and {config.SETTINGS_FILENAME}.")
    except Exception as e:
        logger.error("Could not update and write settings: {0}".format(str(e)))
