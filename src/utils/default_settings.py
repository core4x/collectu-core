"""
The settings of the app, with the values a new installation starts with.

The settings file itself is not part of the repository, but the installation's own: it is created from these settings by
the installation (create_settings.py) or on the first start, and every start adds the ones it lacks (see
utils/initialization.py). So a setting a new version brings is added here - and to the table of margo/generate.py.
"""
from typing import NamedTuple


class Setting(NamedTuple):
    """
    A setting as it is written into the settings file.
    """
    name: str
    """The name, in lower case. The environment variable of the same name in upper case overrides it."""
    default: str
    """The value a new installation starts with. An installation which has the setting keeps its own."""
    description: str
    """The comment above it."""
    if_deleted: str | None = None
    """The value an existing settings file gets instead of the default: what the app does without the setting. For the
    settings which permit something, so that nobody who deleted the line has it permitted again."""


DEFAULT_SETTINGS: tuple[Setting, ...] = (
    Setting("enterprise", "", "the enterprise. only needed if this app does not report to the hub."),
    Setting("site", "", "the site, e.g. the plant or location."),
    Setting("area", "", "the area within the site."),
    Setting("work_center", "", "the work center, e.g. a production line or cell."),
    Setting("work_unit", "", "the work unit, e.g. the machine."),
    Setting("equipment_module", "", "the equipment module, e.g. a functional unit of the machine."),
    Setting("app_description", "", "the control module aka app_description. if not given, the hostname is used."),
    Setting("config", "configuration.yml", "the filepath to the configuration file."),
    Setting("auto_start", "1", "load configuration file on start-up."),
    Setting("auto_install", "1", "automatically install third party requirements.", if_deleted="0"),
    Setting("package_installer", "uv",
            "what installs third party requirements - uv (with pip as its fallback) or pip (pip alone)."),
    Setting("initial_download", "1", "automatically download modules from hub during first start."),
    Setting("auto_download", "1", "automatically download modules if they do not exist locally.", if_deleted="0"),
    Setting("api", "1", "start the api."),
    Setting("api_host", "0.0.0.0", "host address of the api."),
    Setting("api_port", "8181", "port of the api."),
    Setting("api_authentication", "1", "is authentication required."),
    Setting("local_admin_username", "admin", "local admin username."),
    Setting("local_admin_password", "", "local admin password."),
    Setting("local_viewer_username", "viewer",
            "local viewer username. a second local account, which may only read and use the input forms."),
    Setting("local_viewer_password", "", "local viewer password. the local viewer exists only once a password is set."),
    Setting("mcp", "0", "start the mcp server."),
    Setting("frontend", "1", "serve the frontend."),
    Setting("motherships", "[]", "the host addresses of the motherships to report to."),
    Setting("hub_api_access_token", "", "the api access token of the hub."),
    Setting("report_to_hub", "1", "use hub as mothership. a hub profile is required."),
    Setting("custom_module_folder", "", "your custom module folder located in modules."),
    Setting("opentelemetry", "auto",
            "export the metrics and logs of this app with opentelemetry (otlp/http) = auto once an endpoint is "
            "named (OTEL_EXPORTER_OTLP_ENDPOINT, or HTTP_OTEL_EXPORTER_OTLP_ENDPOINT on a margo device), 1 as well,"
            " 0 never."),
    Setting("opentelemetry_log_level", "INFO", "the level from which on log records are exported with opentelemetry."),
    Setting("allowed_commands", "restart,start,stop,update,load,save",
            "comma-separated list of the allowed commands that will be executed if they are provided by the "
            "motherships or the hub.", if_deleted=""),
)
"""In the order in which they are written into a new settings file."""
