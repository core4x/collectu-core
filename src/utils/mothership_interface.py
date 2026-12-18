"""
The mothership functionality provides an interface to other apps,
which allow to check the current status or remote control of this app.
"""
import os
from typing import List, Dict, Any, Optional, Tuple, TYPE_CHECKING
import json
from threading import Thread
from datetime import datetime, timezone
import time
import logging
import pathlib
import platform
import shutil
import importlib.metadata

# Internal imports.
import utils.config_store
import config
import data_layer
import metrics
import models
import utils.updater
import utils.hierarchy
import utils.logging
import utils.security
import utils.resilient_session
import utils.plugin_interface
import configuration_library
if TYPE_CHECKING:
    from pipeline import Pipeline

# Third party imports.
import requests

logger = logging.getLogger(config.APP_NAME.lower() + '.' + __name__)
"""The logger instance."""


def _allowed_commands() -> List[str]:
    """
    The commands a mothership is permitted to execute on this app.

    An unset or empty ALLOWED_COMMANDS permits none: a command runs only where the owner of the app granted it. The
    settings.ini this app ships with grants all six (restart, start, stop, update, load, save).

    :return: The allowed command names, empty if none is permitted.
    """
    return [item.strip() for item in os.environ.get("ALLOWED_COMMANDS", "").split(",") if
            item] if os.environ.get("ALLOWED_COMMANDS", "") else []


def _log_error_throttled(log_times: Dict[str, datetime], key: str, message: str):
    """
    Log an error, but at most once per STATISTICS_AND_MOTHERSHIP_ERROR_LOGGING_INTERVAL and key.

    An unreachable mothership is retried every few seconds. Without this, one that stays down
    writes the same line to the log - and into the buffer that gets reported to the hub - until
    it comes back.

    :param log_times: The registry of last log times, either for sending or for receiving.
    :param key: Identifies the error stream, usually the mothership address.
    :param message: The message to log.
    """
    last_logged = log_times.get(key)
    if last_logged is not None and \
            (datetime.now() - last_logged).total_seconds() < config.STATISTICS_AND_MOTHERSHIP_ERROR_LOGGING_INTERVAL:
        return
    log_times[key] = datetime.now()
    logger.error(message, exc_info=config.EXC_INFO)


def _raise_for_status(response: requests.Response):
    """
    Raise for an error response as response.raise_for_status does - with what the mothership said about it.

    requests names the status and the url, and the reason stayed in the body: the hub refuses the report of an app id
    registered to another account with a 409 that says what to do about it, and the log said "409 Client Error:
    Conflict". Only a detail that is a string is added, which is a message written for a person - the list of a
    validation error echoes the request, which here is the whole report.

    :param response: The response.
    :raises requests.HTTPError: If the response is an error.
    """
    try:
        response.raise_for_status()
    except requests.HTTPError as error:
        try:
            body = response.json()
        except ValueError:
            body = None
        detail = body.get("detail") if isinstance(body, dict) else None
        if not isinstance(detail, str) or not detail.strip():
            raise
        raise requests.HTTPError("{0} - {1}".format(error, detail.strip()), response=response) from error


class DatabaseWorker:
    """
    A database worker to be thread safe during the file operations.
    This worker continuously checks data_layer.mothership_data for changes and applies them to the db file.
    """

    def __init__(self):
        # Create directory for the database if it does not exist.
        pathlib.Path(os.path.join('..', 'data', 'mothership')).mkdir(parents=True, exist_ok=True)
        # Create the path to the database.
        self.db_path = os.path.join('..', 'data', 'mothership', 'mothership.db')
        # Instantiate the database.
        self.db = utils.config_store.open_store(self.db_path, description="the mothership peer registry")
        # First we add all existing database entries to the data_layer.
        for app in self.db:
            data_layer.mothership_data[app.get("id")] = models.MothershipData(
                app_id=app.get("id"),
                status="unknown",  # This will be updated if we receive a report.
                version=app.get("version"),
                description=app.get("description"),
                updated_at=datetime.fromisoformat(app.get("updated_at")),
                created_at=datetime.fromisoformat(app.get("created_at")),
                hostname=app.get("hostname"),
                os=app.get("os"),
                cpu_count=app.get("cpu_count"),
                cpu_architecture=app.get("cpu_architecture"),
                python_version=app.get("python_version"),
                disk_total_gb=app.get("disk_total_gb"),
                disk_used_gb=app.get("disk_used_gb"),
                disk_free_gb=app.get("disk_free_gb"),
                processed_per_min_min=app.get("processed_per_min_min"),
                processed_per_min_max=app.get("processed_per_min_max"),
                processed_per_min_avg=app.get("processed_per_min_avg"),
                module_count=app.get("module_count"))

        Thread(target=self._checker,
               daemon=False,
               name="Mothership_DB_Worker").start()

    def _checker(self):
        """
        Gets continuously (with sleep time) executed in a separate thread and does the following two things:

        1. Updates the db files if a new reporter id sends data and updates existing db entries,
           if a reporter app description changes.

        2. Resets the status of reporters in the data.mothership_data,
           if after a configured time, no new data was received.
        """
        while data_layer.running:
            try:
                # Get the mothership data entries.
                for app_id, mothership_data in data_layer.mothership_data.copy().items():
                    entry = self.db.get('id', app_id)
                    if entry is not None:
                        # Check if description, version, or updated_at changed.
                        if mothership_data.description != entry.get("description") or \
                                mothership_data.version != entry.get("version") or \
                                mothership_data.updated_at > datetime.fromisoformat(entry.get("updated_at")):
                            data = {"description": mothership_data.description,
                                    "version": mothership_data.version,
                                    "updated_at": mothership_data.updated_at.isoformat(),
                                    "hostname": mothership_data.hostname,
                                    "os": mothership_data.os,
                                    "cpu_count": mothership_data.cpu_count,
                                    "cpu_architecture": mothership_data.cpu_architecture,
                                    "python_version": mothership_data.python_version,
                                    "disk_total_gb": mothership_data.disk_total_gb,
                                    "disk_used_gb": mothership_data.disk_used_gb,
                                    "disk_free_gb": mothership_data.disk_free_gb,
                                    "processed_per_min_min": mothership_data.processed_per_min_min,
                                    "processed_per_min_max": mothership_data.processed_per_min_max,
                                    "processed_per_min_avg": mothership_data.processed_per_min_avg,
                                    "module_count": mothership_data.module_count}
                            self.db.update(data, 'id', app_id)
                    else:
                        data = {"id": app_id,
                                "description": mothership_data.description,
                                "version": mothership_data.version,
                                "created_at": mothership_data.created_at.isoformat(),
                                "updated_at": mothership_data.updated_at.isoformat(),
                                "hostname": mothership_data.hostname,
                                "os": mothership_data.os,
                                "cpu_count": mothership_data.cpu_count,
                                "cpu_architecture": mothership_data.cpu_architecture,
                                "python_version": mothership_data.python_version,
                                "disk_total_gb": mothership_data.disk_total_gb,
                                "disk_used_gb": mothership_data.disk_used_gb,
                                "disk_free_gb": mothership_data.disk_free_gb,
                                "processed_per_min_min": mothership_data.processed_per_min_min,
                                "processed_per_min_max": mothership_data.processed_per_min_max,
                                "processed_per_min_avg": mothership_data.processed_per_min_avg,
                                "module_count": mothership_data.module_count}
                        self.db.insert(data)

                    # Reset status if we received no update in a configured time.
                    if (datetime.now(timezone.utc) - mothership_data.updated_at).total_seconds() > \
                            config.REPORTER_TIMEOUT:
                        if app_id in data_layer.mothership_data:
                            data_layer.mothership_data[app_id].status = "unknown"

                # Delete app ids from db, if they are no longer in the data.mothership_data dict.
                # This can be the case, if a user deletes the key (using the according rest endpoint).
                # Over a snapshot: removing from the table while iterating it skips
                # the entry that moves into the freed slot.
                for entry in self.db.all():
                    if entry.get("id") not in data_layer.mothership_data:
                        self.db.remove('id', entry.get("id"))
            except Exception as e:
                logger.error("Could not interact with mothership db '{0}': {1}".format(str(self.db_path), str(e)),
                             exc_info=config.EXC_INFO)
            time.sleep(1)


def start(pipeline: "Pipeline"):
    """
    Start to send messages to the motherships and request todos from them.

    :param pipeline: The pipeline of this app, which is reported and which the tasks act on.
    """
    # Get all configured motherships.
    motherships: List[str] = json.loads(os.environ.get('MOTHERSHIPS', "[]"))
    """All configured mothership addresses."""

    # Instantiate the db worker and load all existing entries of the db into data.mothership_data.
    DatabaseWorker()

    if bool(int(os.environ.get('REPORT_TO_HUB', '1'))) and os.environ.get('HUB_API_ACCESS_TOKEN', None):
        logger.info(f"Started mothership communication to {config.HUB_APP_ADDRESS}.")
        Thread(target=_report_hub,
               args=(pipeline,),
               daemon=True,
               name="Mothership_Hub_Report_Worker").start()
        time.sleep(3)  # We have to wait before requesting tasks, until the initial app was created.
        Thread(target=_request_hub_tasks,
               args=(pipeline,),
               daemon=True,
               name="Mothership_Hub_Request_Worker").start()
    elif bool(int(os.environ.get('REPORT_TO_HUB', '1'))) and not os.environ.get('HUB_API_ACCESS_TOKEN', None):
        logger.error("REPORT_TO_HUB is enabled, but no valid HUB_API_ACCESS_TOKEN is set. "
                     "Please create and provide a valid api access token.")

    for mothership in motherships:
        Thread(target=_report,
               args=(mothership, pipeline),
               daemon=True,
               name="Mothership_Report_Worker_{0}".format(mothership)).start()
        Thread(target=_request_tasks,
               args=(mothership, pipeline),
               daemon=True,
               name="Mothership_Request_Worker_{0}".format(mothership)).start()

        logger.info(f"Started mothership communication to {mothership}.")


def _get_system_stats() -> Dict[str, Any]:
    """
    Gather cross-platform system statistics using only standard library modules.

    :return: Dictionary containing hostname, OS, CPU info, and disk usage.
    """
    stats: Dict[str, Any] = {}
    try:
        stats["hostname"] = platform.node()
        stats["os"] = platform.platform()
        stats["cpu_count"] = os.cpu_count()
        stats["cpu_architecture"] = platform.machine()
        stats["python_version"] = platform.python_version()
    except Exception as e:
        logger.error("Could not get general system statistics: {0}".format(str(e)), exc_info=config.EXC_INFO)

    try:
        # Get disk usage for the current working directory path
        path = os.getcwd()
        disk_usage = shutil.disk_usage(path)
        stats["disk_total_gb"] = round(disk_usage.total / (1024 ** 3), 2)
        stats["disk_used_gb"] = round(disk_usage.used / (1024 ** 3), 2)
        stats["disk_free_gb"] = round(disk_usage.free / (1024 ** 3), 2)
    except Exception as e:
        logger.error("Could not get disk statistics: {0}".format(str(e)), exc_info=config.EXC_INFO)

    return stats


LICENSE_TEXT_LENGTH: int = 1000
"""
How much of a distribution's License field is reported. A few paste the whole license there; its beginning is
enough for the hub to recognize it, and the package list stays small.
"""


def _license_metadata(metadata) -> Dict[str, Any]:
    """
    What a distribution's metadata says about its license, as the hub reads it (collectu-hub-api: utils/licenses.py).

    The License-Expression where the distribution declares one (core metadata 2.4, PEP 639), the License field, and
    the 'License ::' classifiers - more than half of the distributions in a typical environment still declare their
    license through these alone.

    A field that can not be read is left out rather than raised: the caller skips a distribution that raises, and a
    license field written in an odd encoding must not cost the package its place in the inventory.

    :param metadata: The distribution's metadata.
    :return: The license fields of models.InstalledPackage that the metadata fills.
    """
    fields: Dict[str, Any] = {}
    try:
        expression = str(metadata.get("License-Expression") or "").strip()
        if expression:
            fields["license_expression"] = expression
        text = str(metadata.get("License") or "").strip()
        if text:
            fields["license"] = text[:LICENSE_TEXT_LENGTH]
        get_all = getattr(metadata, "get_all", None)
        classifiers = [str(classifier) for classifier in ((get_all("Classifier") or []) if get_all else [])
                       if str(classifier).startswith("License ::")]
        if classifiers:
            fields["license_classifiers"] = classifiers
    except Exception:
        pass
    return fields


def _get_installed_packages() -> List[models.InstalledPackage]:
    """
    List the Python distributions installed in this app's environment.

    This is the *live* half of what the hub needs: the shipped SBOM says what the repository
    declares, and this says what pip actually resolved on this particular machine. An unpinned
    requirement resolves to whatever the index served at install time, so only the device knows.

    Python only, deliberately. Operating system packages are fixed at build time in a container
    and are scanned once by syft in CI, rather than every device rediscovering them at runtime
    with a parser per package manager. On a host they are the operator's own packages, which are
    not ours to inventory or patch.

    The result is sorted by name, so an unchanged environment always serializes identically and
    the caller can skip resending it.

    :return: The installed packages, sorted by lowercased name.
    """
    packages: List[models.InstalledPackage] = []
    try:
        seen: set = set()
        for distribution in importlib.metadata.distributions():
            try:
                name = distribution.metadata["Name"]
                if not name:
                    continue
                # A path with several entries for one distribution (an editable install
                # shadowing a wheel, for example) would otherwise report it twice.
                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)
                packages.append(models.InstalledPackage(name=name,
                                                        version=distribution.version or "unknown",
                                                        **_license_metadata(distribution.metadata)))
            except Exception:
                # One unreadable dist-info directory must not cost us the whole inventory.
                continue
        packages.sort(key=lambda package: package.name.lower())
    except Exception as e:
        logger.error("Could not get installed packages: {0}".format(str(e)), exc_info=config.EXC_INFO)
    return packages


_installed_packages: Optional[Tuple[int, str]] = None
"""The installed packages as sent to the motherships, and the number of installations they were read after."""


def _installed_packages_json() -> str:
    """
    The installed packages as sent to the motherships, read again only once a package was installed since
    (see `utils.plugin_interface.installations`): reading them walks the metadata of every package of the environment,
    which takes a few hundred milliseconds, and the report is sent every few seconds.

    Dumped through __dict__ like the logs of the report - json.dumps would otherwise fall back to default=str and
    serialize each dataclass as its repr rather than as an object. A license field the metadata leaves empty is left
    out rather than sent as null: most packages leave two of the three empty, and a hub that knows no license fields
    ignores them anyway.

    :returns: The packages, serialized.
    """
    global _installed_packages
    installations = utils.plugin_interface.installations()
    cached = _installed_packages
    if cached is None or cached[0] != installations:
        cached = (installations, json.dumps([{key: value for key, value in package.__dict__.items()
                                              if value is not None and value != []}
                                             for package in _get_installed_packages()], default=str))
        _installed_packages = cached
    return cached[1]


def _get_report_data(pipeline: "Pipeline",
                     last_log_time: Optional[datetime] = None,
                     last_configuration: Optional[int] = None,
                     last_installed_packages: Optional[str] = None
                     ) -> Tuple[Dict[str, Any], Optional[datetime], int, str]:
    """
    Create the data to be sent to the motherships.

    Only logs newer than last_log_time are included, and the configuration and the installed
    packages are only included if they differ from what was last sent. The caller has to store
    the returned tracking values after a successful sending, so failed reports are retried with
    the complete data.

    :param pipeline: The pipeline of this app.
    :param last_log_time: The timestamp of the newest log already sent to this mothership.
    :param last_configuration: The version of the configuration last sent to this mothership (see
        `Pipeline.version`).
    :param last_installed_packages: The serialized package list last sent to this mothership.
    :return: A tuple containing the report data, the timestamp of the newest included log
             (or last_log_time if no new logs exist), the version of the current configuration,
             and the serialized current package list.
    """
    mothership_data = {
        # Determine the status of the app (check if modules are configured).
        "status": "running" if pipeline.modules else "inactive",
        "version": data_layer.version,
        "description": os.environ.get("APP_DESCRIPTION", "-"),
        "allowed_commands": _allowed_commands()
    }

    # Where this app sits in the plant. Sent on every heartbeat rather than once: it is a
    # handful of short strings, and an operator who renames a work center expects the
    # fleet list to follow without restarting anything.
    mothership_data.update(utils.hierarchy.reported())

    # Only send the configuration if it changed since the last successful report.
    # Reported as configured, secrets included.
    configuration = pipeline.version
    if configuration != last_configuration:
        mothership_data["configuration"] = json.loads(json.dumps(pipeline.configuration_dict, default=str))

    # Same for the installed packages: the list is stable for the lifetime of an environment
    # and only changes when a module requirement gets installed, so resending it on every
    # heartbeat would be pure noise.
    installed_packages = _installed_packages_json()
    if installed_packages != last_installed_packages:
        mothership_data["installed_packages"] = json.loads(installed_packages)

    # Get the new logs (the ones not already sent to this mothership).
    simplified_logs = []
    newest_log_time = last_log_time
    for log in data_layer.latest_logs.copy():
        if last_log_time is not None and log.time <= last_log_time:
            continue
        # Create the simplified log data object.
        simplified_log = models.Log(level=log.fields.get("level"),
                                    message=log.fields.get("message"),
                                    module=log.fields.get("module"),
                                    name=log.fields.get("name"),
                                    time=log.time.isoformat())
        simplified_logs.append(simplified_log.__dict__)
        if newest_log_time is None or log.time > newest_log_time:
            newest_log_time = log.time

    mothership_data["latest_logs"] = simplified_logs
    mothership_data.update(metrics.metrics_registry.overall_performance())
    mothership_data.update(_get_system_stats())
    return mothership_data, newest_log_time, configuration, installed_packages


def process_tasks(pipeline: "Pipeline", task: dict[str, str | list]):
    """
    Process a task.

    :param pipeline: The pipeline of this app.
    :param task: The task to process.
    """
    command = task.get("command", None)
    # Caution: an app that grants no command runs none. A guard written inline as
    # `if command not in [...] if ALLOWED_COMMANDS else []` is a conditional expression, not a
    # filtered comprehension: with ALLOWED_COMMANDS unset it evaluates to `[]` - falsy - so the
    # guard falls through and every remote command runs.
    if command not in _allowed_commands():
        logger.error("Received not permitted task with command: '{0}'. "
                     "Add it to 'allowed_commands' in your {1} to permit it."
                     .format(command, config.SETTINGS_FILENAME))
        return

    if command == "restart":
        utils.updater.restart_application()
    elif command == "start":
        pipeline.restart()
    elif command == "stop":
        pipeline.stop()
    elif command == "update":
        git_access_token = task.get("git_access_token", None)
        if git_access_token:
            # A git access token was passed. Store it as file.
            with open("../git_access_token.txt", 'w') as file:
                logger.info("Successfully updated git_access_token.txt file with your git token.")
                file.write(git_access_token)
        utils.updater.update_app()
    elif command == "load":
        errors = pipeline.load(json.dumps(task.get("configuration")))
        if errors:
            logger.error(
                "The following errors occurred while trying to deserialize the configuration:\n" +
                utils.logging.describe_errors(errors, task.get("configuration")))
    elif command == "save":
        success, error = configuration_library.save_file(json.dumps(task.get("configuration")))
        if not success:
            logger.error("Could not save file: {0}".format(error))
    else:
        logger.error("Received task with unknown command: '{0}'.".format(command))


def _sleep_remaining(cycle_start: float, interval: int):
    """
    Sleep for whatever is left of the interval since the cycle started.

    Paced with time.monotonic() rather than datetime.now(): wall time can jump backwards
    (an NTP correction, or DST on a naive local clock), and timedelta.seconds turns such a
    negative difference into ~86399. That is never below the interval, so the sleep was
    skipped and the loop span at full request rate until the clock caught up.

    :param cycle_start: The monotonic timestamp taken at the start of the cycle.
    :param interval: The desired number of seconds between two cycle starts.
    """
    elapsed = time.monotonic() - cycle_start
    if elapsed < interval:
        time.sleep(interval - elapsed)


def _hub_login(session: requests.Session, log_times: Dict[str, datetime], address: str) -> bool:
    """
    Authenticate a session against the hub using the configured api access token.

    :param session: The session to set the authorization header on.
    :param log_times: The error log registry used to throttle repeated failures.
    :param address: The hub address this session talks to, for the log message.
    :return: True if the token was accepted.
    """
    try:
        session.headers = {"Accept": "application/json",
                           "Content-Type": "application/json",
                           "Authorization": f"Bearer {os.environ.get('HUB_API_ACCESS_TOKEN')}"}
        # Test the token.
        response = session.post(url=config.HUB_TEST_TOKEN_ADDRESS,
                                timeout=(config.DEFAULT_REQUEST_TIMEOUT, config.DEFAULT_REQUEST_TIMEOUT))
        _raise_for_status(response)
        return True
    except Exception as e:
        _log_error_throttled(log_times, address + "_login",
                             "Invalid api access token for requesting tasks on {0}: {1}. "
                             "Please check or create an api access token on your hub profile. "
                             "You can also turn off the reporting functionality ('report_to_hub') "
                             "in your settings.ini.".format(address, str(e)))
        return False


def _report_hub(pipeline: "Pipeline"):
    """
    Sends post request containing current app data cyclically to the hub.
    This function is called in a separate thread.

    :param pipeline: The pipeline of this app.
    """
    logged_in = False
    session = utils.resilient_session.create_resilient_session()
    last_log_time: Optional[datetime] = None
    last_configuration: Optional[int] = None
    last_installed_packages: Optional[str] = None

    while data_layer.running:
        cycle_start = time.monotonic()

        if not logged_in:
            logged_in = _hub_login(session, data_layer.last_mothership_sending_error_log, config.HUB_APP_ADDRESS)
        if logged_in:
            try:
                json_data, newest_log_time, sent_configuration, sent_installed_packages = _get_report_data(
                    pipeline, last_log_time, last_configuration, last_installed_packages)
                json_data["app_id"] = os.environ.get("APP_ID")
                response = session.post(url=f"{config.HUB_APP_ADDRESS}",
                                        timeout=(config.DEFAULT_REQUEST_TIMEOUT, config.DEFAULT_REQUEST_TIMEOUT),
                                        json=json.loads(json.dumps(json_data, default=str)))
                _raise_for_status(response)
                # Only remember what was sent after a successful report, so failures are retried.
                last_log_time = newest_log_time
                last_configuration = sent_configuration
                last_installed_packages = sent_installed_packages
            except Exception as e:
                logged_in = False
                _log_error_throttled(data_layer.last_mothership_sending_error_log, config.HUB_APP_ADDRESS,
                                     "Could not send report to mothership '{0}': {1}"
                                     .format(config.HUB_APP_ADDRESS, str(e)))

        _sleep_remaining(cycle_start, config.REPORT_INTERVAL)


def _request_hub_tasks(pipeline: "Pipeline"):
    """
    Send get request (requesting new todos) cyclically to the mothership.

    The requested json body can contain the following commands:

    {
    "command": "restart, start, stop, save, load, or update",
    "configuration": [json_config]  # If 'load' or 'save' is the command.
    "git_access_token": str  # if 'update' is the command. Is optional!
    }

    :param pipeline: The pipeline of this app, which the tasks act on.
    """
    session = utils.resilient_session.create_resilient_session()
    logged_in = False

    while data_layer.running:
        cycle_start = time.monotonic()

        if not logged_in:
            logged_in = _hub_login(session, data_layer.last_mothership_receiving_error_log, config.HUB_TASK_ADDRESS)
        if logged_in:
            try:
                response = session.get(url=f'{config.HUB_TASK_ADDRESS}/{os.environ.get("APP_ID")}',
                                       timeout=(config.DEFAULT_REQUEST_TIMEOUT, config.DEFAULT_REQUEST_TIMEOUT))
                _raise_for_status(response)
                json_response = response.json()
                for task in json_response:
                    logger.info("Received task '{0}' from hub '{1}'."
                                .format(task.get("command", "-"), config.HUB_APP_ADDRESS))
                    if config.VERIFY_TASK_SIGNATURE:
                        if not utils.security.verify_task_signature(task=task):
                            logger.critical("Task signature verification failed for task '{0}' with the command '{1}'."
                                            .format(task.get("id", "-"), task.get("command", "-")))
                        # The id is part of the signed message, so it names one task and
                        # cannot be changed without breaking the signature. The hub hands a
                        # task out once - it marks it collected on the way - so a second
                        # delivery of the same one is not the hub asking again.
                        elif utils.security.is_replay(task_id=str(task.get("id", "-"))):
                            logger.critical("Refused to run task '{0}' with the command '{1}' a second time. "
                                            "The hub only ever hands a task out once."
                                            .format(task.get("id", "-"), task.get("command", "-")))
                        else:
                            process_tasks(pipeline, task)
                    else:
                        process_tasks(pipeline, task)
            except Exception as e:
                logged_in = False
                _log_error_throttled(data_layer.last_mothership_receiving_error_log, config.HUB_TASK_ADDRESS,
                                     "Could not request or process task from hub '{0}': {1}"
                                     .format(config.HUB_APP_ADDRESS, str(e)))

        _sleep_remaining(cycle_start, config.REQUEST_INTERVAL)


def _report(mothership: str, pipeline: "Pipeline"):
    """
    Sends post request containing current app data cyclically to the mothership.
    This function is called in a separate thread.

    :param mothership: The mothership address.
    :param pipeline: The pipeline of this app.
    """
    session = utils.resilient_session.create_resilient_session()
    session.headers.update({'Accept': 'application/json', 'Content-Type': 'application/json'})
    last_log_time: Optional[datetime] = None
    last_configuration: Optional[int] = None
    last_installed_packages: Optional[str] = None

    while data_layer.running:
        cycle_start = time.monotonic()

        try:
            json_data, newest_log_time, sent_configuration, sent_installed_packages = _get_report_data(
                pipeline, last_log_time, last_configuration, last_installed_packages)
            json_data["app_id"] = os.environ.get("APP_ID")
            response = session.post(url=f"{mothership}/api/v1/app",
                                    timeout=(config.DEFAULT_REQUEST_TIMEOUT, config.DEFAULT_REQUEST_TIMEOUT),
                                    json=json_data)
            _raise_for_status(response)
            # Only remember what was sent after a successful report, so failures are retried.
            last_log_time = newest_log_time
            last_configuration = sent_configuration
            last_installed_packages = sent_installed_packages
        except Exception as e:
            _log_error_throttled(data_layer.last_mothership_sending_error_log, mothership,
                                 "Could not send report to mothership '{0}': {1}".format(mothership, str(e)))

        _sleep_remaining(cycle_start, config.REPORT_INTERVAL)


def _request_tasks(mothership: str, pipeline: "Pipeline"):
    """
    Send get request (requesting new todos) cyclically to the mothership.

    The requested json body can contain the following commands:

    {
    "command": "restart, start, save, stop, load, or update",
    "configuration": [json_config]  # If 'load' or 'save' is the command.
    "git_access_token": str  # if 'update' is the command. Is optional!
    }

    :param mothership: The mothership address.
    :param pipeline: The pipeline of this app, which the tasks act on.
    """
    session = utils.resilient_session.create_resilient_session()
    session.headers.update({'Accept': 'application/json', 'Content-Type': 'application/json'})

    while data_layer.running:
        cycle_start = time.monotonic()

        try:
            # `/task/app_id/{app_id}`, as the hub's (see HUB_TASK_ADDRESS), so a mothership is
            # a mothership whether it is the hub or a peer.
            response = session.get(url=f"{mothership}/api/v1/task/app_id/{os.environ.get('APP_ID')}",
                                   timeout=(config.DEFAULT_REQUEST_TIMEOUT, config.DEFAULT_REQUEST_TIMEOUT),
                                   headers={'Accept': 'application/json', 'Content-Type': 'application/json'})
            _raise_for_status(response)
            json_response = response.json()
            for task in json_response:
                logger.info("Received task '{0}' from mothership '{1}'."
                            .format(task.get("command", "No command given..."), mothership))
                process_tasks(pipeline, task)
        except Exception as e:
            _log_error_throttled(data_layer.last_mothership_receiving_error_log, mothership,
                                 "Could not request or process todos from mothership '{0}': {1}"
                                 .format(mothership, str(e)))

        _sleep_remaining(cycle_start, config.REQUEST_INTERVAL)
