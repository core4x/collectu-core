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


version: str = "unknown"
"""The version of the application."""

running = True
"""A flag which is set to false, if the app has to be stopped."""

settings: dict[str, str] = {}
"""The loaded content of the settings.ini file or environment variables set in another way. 
If these settings are changed, you have to call utils.initialization.update_env_variables. 
However, some environment variables are only loaded during start-up. So, better restart the complete app."""

registered_modules: dict[str, Any] = {}
"""All available modules with the module name as key."""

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
