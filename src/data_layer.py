"""
The data layer holds the state of the app as a whole. The pipeline it runs, with its modules, is a `pipeline.Pipeline`
of its own, which is handed to whoever needs it.
"""
from typing import Any, Deque, TYPE_CHECKING
import collections
import datetime

# Internal imports.
import config
from changes import Changes
if TYPE_CHECKING:
    import models


def module_name(name: Any) -> Any:
    """
    The way a module name is written in this app, however it was given: module names are not case sensitive, so
    'Inputs.OPCUA.Client_1' names 'inputs.opcua.client_1'. The hub writes them in lower case as well.

    :param name: The module name. Anything which is no text is returned as it is.
    :returns: The module name in lower case.
    """
    return name.lower() if isinstance(name, str) else name


class ModuleRegistry(dict):
    """
    The module classes by their module name, e.g. 'inputs.opcua.client_1.variable'. A name is stored the way
    `module_name` writes it, and found however its case is written.
    """

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.update(*args, **kwargs)

    def __getitem__(self, name):
        return super().__getitem__(module_name(name))

    def __setitem__(self, name, module_class):
        super().__setitem__(module_name(name), module_class)

    def __delitem__(self, name):
        super().__delitem__(module_name(name))

    def __contains__(self, name) -> bool:
        return super().__contains__(module_name(name))

    def get(self, name, default=None):
        return super().get(module_name(name), default)

    def pop(self, name, *default):
        return super().pop(module_name(name), *default)

    def setdefault(self, name, default=None):
        return super().setdefault(module_name(name), default)

    def update(self, *args, **kwargs):
        for name, module_class in dict(*args, **kwargs).items():
            self[name] = module_class

    def copy(self) -> "ModuleRegistry":
        return ModuleRegistry(self)


version: str = "unknown"
"""The version of the application."""

running = True
"""A flag which is set to false, if the app has to be stopped."""

settings: dict[str, str] = {}
"""The loaded content of the settings.ini file or environment variables set in another way. 
If these settings are changed, you have to call utils.initialization.update_env_variables. 
However, some environment variables are only loaded during start-up. So, better restart the complete app."""

registered_modules: ModuleRegistry = ModuleRegistry()
"""All available modules with the module name as key - in lower case, and found however its case is written."""

mothership_data: dict[str, "models.MothershipData"] = {}
"""The received mothership data with the app_id as key."""

mothership_tasks: dict[str, list[dict[str, str | list]]] = {}
"""The todos for the single apps, with the app id as key, and the tasks in a list."""

latest_logs: Deque["models.Data"] = collections.deque(maxlen=config.NUMBER_OF_BUFFERED_LOGS)
"""Deque containing the latest (maxlen) captured logs."""

latest_logs_changes: Changes = Changes()
"""Counts the logs added to latest_logs, and wakes whoever waits for the next one."""

last_mothership_sending_error_log: dict[str, datetime.datetime] = {}
"""A dictionary with the receiving address as key and the timestamp as value of the last error logging 
if the sending process to the mothership api failed."""

last_mothership_receiving_error_log: dict[str, datetime.datetime] = {}
"""A dictionary with the receiving address as key and the timestamp as value of the last error logging 
if the task receiving process failed."""

mcp_app = None
"""The model context protocol (mcp) application instance."""
