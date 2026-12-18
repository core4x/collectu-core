"""
Set up the logging system.
"""
import os
import sys
import logging
from logging.handlers import TimedRotatingFileHandler
import socket
from typing import Any, Optional

# Internal imports.
import config
import data_layer
import models

_last_log_of: dict[str, models.Data] = {}
"""The last stored log of each module, with its id as key (see `last_log_of`)."""


def describe_configuration(configuration) -> str:
    """
    Names a module in log messages: its id, followed by its module name and the name the user gave it, if any.
    E.g. "'mu4ckw9ykcfmkdksdg' (inputs.general.user_input_1)" or "'mu4ckw9ykcfmkdksdg' (inputs.general.user_input_1,
    'Line 1')".

    The id alone tells the user little, but it is what other modules refer to. Never raises, since it is used while
    logging errors.

    :param configuration: The configuration of the module, or the dict it is made from.
    :returns: The description of the module.
    """
    if isinstance(configuration, dict):
        module_id, module_name, name = (configuration.get(key) for key in ("id", "module_name", "name"))
    else:
        module_id, module_name, name = (getattr(configuration, key, None) for key in ("id", "module_name", "name"))
    details = [str(module_name)] if module_name else []
    if name:
        details.append(f"'{name}'")
    return f"'{module_id}' ({', '.join(details)})" if details else f"'{module_id}'"


def describe_errors(errors: dict[str, list[str]], configuration: Any) -> str:
    """
    The errors of a refused configuration for a log message: one line per module, which names it as
    `describe_configuration` does.

    :param errors: The error messages with the module id (if it exists, otherwise '-') as key.
    :param configuration: The refused configuration as it was given, normally a list of dicts.
    :returns: The lines.
    """
    entries = {str(entry.get("id")): entry for entry in configuration if isinstance(entry, dict)} \
        if isinstance(configuration, list) else {}
    return "\n".join("{0}: {1}".format(describe_configuration(entries[str(module_id)])
                                       if str(module_id) in entries else module_id, messages)
                     for module_id, messages in errors.items())


class TracebackInfoFilter(logging.Filter):
    """
    Clear the exception (stacktrace/traceback) on log records.

    CAUTION: The order of the filtering matters. Console logging has to be the last added logger.
    Otherwise, the stacktrace is cleared before the log was written to the file.
    """

    def __init__(self):
        super().__init__()

    def filter(self, record) -> Optional[bool]:
        """
        Sets the stacktrace info to None.

        :param: The log record.
        :returns: Always True.
        """
        if not config.EXC_INFO:
            record._exc_info_hidden = record.exc_info
            record.exc_info = None
            # Clear the exception traceback text cache, if created.
            record.exc_text = None
        elif hasattr(record, "_exc_info_hidden"):
            record.exc_info = record._exc_info_hidden
            del record._exc_info_hidden
        return True


class LoggingTrigger(logging.Handler):
    """
    Custom logging handler, which gets triggered when a new logging message is generated.
    """

    def __init__(self, levels, *args, **kwargs):
        super(LoggingTrigger, self).__init__(*args, **kwargs)
        self.levels = levels
        """The logging levels of the messages, which shall be stored in the output modules."""

    def emit(self, record):
        """
        Store the record for the output modules and the mothership report.

        :param record: The log record.
        """
        # Store messages of given levels.
        if record.levelname in self.levels:
            # The message with its arguments filled in - third party loggers pass them separately
            # (logger.info("%s %s", a, b)), so record.msg alone is only the template.
            try:
                message = record.getMessage()
            except Exception:
                # Arguments that do not fit the template: the record is still stored, unformatted.
                message = str(record.msg)
            log_object = models.Data(measurement="Logs",
                                     fields={
                                         "level": str(record.levelname),
                                         "message": message,
                                         "name": str(record.name.rsplit('.')[-1]),
                                         "module": ".".join(
                                             (record.name.split("." + record.module, 1)[0],
                                              record.module)).replace(
                                             config.APP_NAME.lower() + ".", "", 1),
                                     },
                                     tags={
                                         "level": str(record.levelname),
                                         "hostname": socket.gethostname(),
                                         "name": str(record.name.rsplit('.')[-1]),
                                         "module": ".".join(
                                             (record.name.split("." + record.module, 1)[0],
                                              record.module)).replace(
                                             config.APP_NAME.lower() + ".", "", 1),
                                     })
            if record.exc_text:
                # Add the stacktrace.
                log_object.fields["stacktrace"] = str(record.exc_text)

            # A module logs under its id, so this is the last log of the module of that id.
            _last_log_of[str(record.name.rsplit('.')[-1])] = log_object

            # Store the latest logs in the manager list.
            data_layer.latest_logs.append(log_object)
            data_layer.latest_logs_changes.changed()


def last_log_of(name: str) -> Optional[models.Data]:
    """
    The last log stored for a module.

    :param name: The id of the module, which is the last part of the name of its logger.

    :returns: The log, or None if it has logged nothing stored since it was created.
    """
    return _last_log_of.get(name)


def forget(*names: str):
    """
    Forget the last log of modules, which are removed or created anew.

    :param names: The ids of the modules.
    """
    for name in names:
        _last_log_of.pop(name, None)


def start(logger: logging.Logger):
    """
    Setting of all logging settings.

    :param logger: The logger of main.py.
    """
    try:
        # The main level for all loggers.
        logger.setLevel(logging.DEBUG)
        # This includes also submodules. BasicConfig applies to all scripts (also imported modules).
        """
        logging.basicConfig(level=logging.WARNING,
                            format='%(levelname)s - %(processName)s - %(threadName)s - '
                                   '%(name)s:%(lineno)d - %(message)s')
        """

        # ===========================
        # FILE LOGGING
        # ===========================
        # Set the path to the file.
        log_directory = os.path.join(os.path.dirname(__file__), '..', '..', 'logs')
        # A checkout has this folder, but a container volume or a copied-out src tree may not,
        # and the handler does not create it - the whole logging setup then failed and exited.
        os.makedirs(log_directory, exist_ok=True)
        file = os.path.join(log_directory, 'Logs.log')
        # Create file handler which creates every day a new file (after five files are created, they are overwritten).
        file_logging = TimedRotatingFileHandler(filename=file,
                                                when="d",
                                                interval=1,
                                                backupCount=5)
        file_logging.setLevel(logging.WARNING)
        formatter_file = logging.Formatter(
            '%(asctime)s - %(levelname)s - %(processName)s - %(threadName)s - %(pathname)s:%(lineno)d - %(name)s - %(message)s')
        file_logging.setFormatter(formatter_file)
        logger.addHandler(file_logging)

        # ===========================
        # OUTPUT MODULE LOGGING
        # ===========================
        # Instantiate the output module logging handler.
        output_module_logging = LoggingTrigger(levels=["INFO", "WARNING", "ERROR", "CRITICAL"])
        if config.DEBUG:
            output_module_logging.levels.append("DEBUG")
        logger.addHandler(output_module_logging)

        # ===========================
        # CONSOLE LOGGING
        # ===========================
        # On Windows the console stream may use a legacy encoding (e.g. cp1252) that cannot represent
        # all characters appearing in log messages. Replace unencodable characters instead of raising.
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(errors="backslashreplace")
            except (ValueError, OSError):
                pass
        console_logging = logging.StreamHandler(sys.stdout)
        console_logging.addFilter(TracebackInfoFilter())
        if config.DEBUG:
            console_logging.setLevel(logging.DEBUG)
        else:
            console_logging.setLevel(logging.INFO)

        # Alternatives, should the console output ever need more or less context:
        # '%(levelname)s - %(processName)s - %(threadName)s - %(name)s:%(lineno)d: %(message)s'  (everything)
        # '%(levelname)s - %(name)s:%(lineno)d: %(message)s'                                     (shortest)
        # '%(levelname)s - %(pathname)s:%(lineno)d: %(message)s'                                 (clickable path)
        # '%(levelname)s - %(processName)s - %(pathname)s:%(lineno)d - %(name)s - %(message)s'   (with process)
        console_format = '%(asctime)s - %(levelname)s - %(pathname)s:%(lineno)d - %(name)s - %(message)s'
        formatter_console = logging.Formatter(console_format)
        console_logging.setFormatter(formatter_console)
        logger.addHandler(console_logging)
        logger.info("Successfully created logger.")
    except Exception as e:
        logger.critical("Failed to set up the logging system: {0}".format(str(e)),
                        exc_info=config.EXC_INFO)
        sys.exit(1)


def adopt(*names: str, level: int = logging.WARNING):
    """
    Have the loggers of a package the app runs on - uvicorn's, fastmcp's - log through the handlers of the app, from the
    given level on: into the log file, the reports and the console, like the app's own records.

    Those are the handlers of the root logger (see start), and a record reaches them by propagating. These loggers used
    to be handed the handlers of a logger of the app instead, and not to propagate - but no logger of the app has
    handlers of its own, so their records only reached Python's last resort on stderr: the traceback of a route that
    raised showed on the console of the machine, and nowhere else.

    A handler the package brought along is removed - fastmcp prints to stderr with rich - or each of its records would
    be written twice.

    :param names: The names of the loggers.
    :param level: The level from which on their records are logged.
    """
    for name in names:
        package_logger = logging.getLogger(name)
        package_logger.handlers.clear()
        package_logger.setLevel(level)
        package_logger.propagate = True
