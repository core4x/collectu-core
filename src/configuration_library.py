"""
The configurations kept on this Core, apart from the one running (see `pipeline.Pipeline`): the files of the
configuration directory, and the library of saved configurations and autosaves.
"""
import os
import json
import uuid
import queue
import logging
import pathlib
import threading
from datetime import datetime, timezone
from typing import Union, Optional

# Internal imports.
import config
import configuration_validation
import data_layer
import utils.config_store

logger = logging.getLogger(config.APP_NAME.lower() + '.' + __name__)

# Third-party imports (optional).
try:
    import yaml
except ImportError as e:
    yaml = None
    logger.error("Optional yaml package not installed! Some features may not be supported.")

CONFIGURATION_DIR = pathlib.Path('..', 'configuration')
"""The one directory configuration files are read from and written to."""

def configuration_path(filename: str) -> pathlib.Path:
    """
    Resolve a configuration filename to a path inside the configuration directory.

    A subdirectory *within* the configuration folder stays allowed — `save` creates the
    parents, so `line_3/press.yml` is an ordinary thing to ask for. What is refused is
    anything that resolves outside it.

    :param filename: The filename, possibly with subdirectories, to resolve.

    :returns: The absolute path to the file.

    :raises ValueError: If the filename resolves outside the configuration directory.
    """
    root = CONFIGURATION_DIR.resolve()
    # `resolve()` on both sides, so the comparison is between two absolute, normalised
    # paths — `..` already collapsed, symlinks already followed, and on Windows the
    # drive letter and separators already agreed.
    path = (root / filename).resolve()

    if path != root and root not in path.parents:
        raise ValueError("The configuration filename '{0}' is outside the configuration directory."
                         .format(filename))
    if path == root:
        raise ValueError("'{0}' is the configuration directory, not a file.".format(filename))

    return path


def configuration_files() -> list[str]:
    """
    The configuration files (yaml or json) in the configuration directory, including its subdirectories.

    :returns: Their filenames relative to the directory, as `Pipeline.load_file` takes them, sorted.
    """
    root = CONFIGURATION_DIR.resolve()
    if not root.is_dir():
        return []
    filenames = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in (".yml", ".yaml", ".json"):
            continue
        filename = path.relative_to(root).as_posix()
        try:
            # A link leading out of the directory is listed as little as it can be loaded.
            configuration_path(filename)
        except ValueError:
            continue
        filenames.append(filename)
    return sorted(filenames)

def read_file(filename: str | None = None) -> str:
    """
    Read a configuration file of the configuration directory.

    :param filename: The filename, possibly with subdirectories. If none is given, the one the environment variable
        'CONFIG' names (default: configuration.yml).

    :returns: The content.

    :raises Exception: If the file is outside the configuration directory or can not be read.
    """
    file = configuration_path(filename or os.environ.get('CONFIG', 'configuration.yml'))
    with open(file, encoding=config.ENCODING) as content:
        return content.read().strip()


def save_file(content: str, filename: str | None = None) -> tuple[bool, str]:
    """
    Create a YAML or JSON configuration file with the given filename and content.
    Caution: If the file already exists, it is overwritten.

    :param content: The content of the configuration as yaml or json string.
    :param filename: The filename of the configuration.
    If no filename is given, the file name, specified in the settings.ini is used (default: configuration.yml).

    :returns: A boolean indicating if the saving process was successful and an additional message.
    """
    if not filename:
        filename = os.environ.get('CONFIG', 'configuration.yml')

    # This is the file path including the file name, guaranteed to be inside the configuration directory.
    try:
        file = configuration_path(filename)
    except ValueError as e:
        return False, str(e)

    try:
        # Validate the content.
        configuration, configuration_dict, errors = configuration_validation.validate(content)
        if errors:
            return False, f"The given content is not a valid configuration."
        else:
            # Create directory and file.
            file.parent.mkdir(parents=True, exist_ok=True)
            try:
                # Write content to file.
                with open(file, 'w', encoding=config.ENCODING) as stream:
                    if yaml:
                        stream.write(f'{yaml.dump(configuration_dict)}')
                    else:
                        logger.warning("Yaml package is not installed. Trying to serialize content using json...")
                        json.dump(configuration_dict, stream, indent=4)
            except Exception as e:
                try:
                    # Something went wrong, we try to delete the created file.
                    os.remove(file)
                except Exception:
                    pass
                return False, f"Could not write to configuration file {filename}. {str(e)}"
            logger.info(f"Successfully saved configuration file {filename}.")
            return True, f"Successfully saved configuration file {filename}."
    except Exception as e:
        return False, f"Could not save configuration file {filename}. {str(e)}"


class ConfigurationLibrary:
    """
    The saved configurations and the autosaves of this Core - history, not the running pipeline, which is loaded from
    a file of the configuration directory and does not come from here.

    Changes are queued (see `submit`) and written by a worker thread of its own (see `start`), so whoever saves - a
    request, the pipeline taking on a new configuration - is not held up by checking and writing the entry. The last
    config.AUTOSAVE_NUMBER autosaves are kept.
    """

    def __init__(self, path: str | None = None):
        """
        Open the library. Its changes are written once its worker is started (see `start`).

        :param path: The file of the database. By default the one in the data directory, which is created if needed.
        """
        if path is None:
            pathlib.Path(os.path.join('..', 'data', 'configuration')).mkdir(parents=True, exist_ok=True)
            path = os.path.join('..', 'data', 'configuration', 'configuration.db')
        self.config_db = utils.config_store.open_store(path, description="the configuration library")
        """
        The database. When tinydb is missing this is an in-memory store rather than nothing: saving, opening and
        autosaving all work for as long as the app runs, and only the history across a restart is lost.
        """
        self.queue: queue.Queue = queue.Queue()
        """
        The changes for the worker:
        - {"task": "add", "configuration": list_of_dicts, "description": "string", "autosave": True/False}
        - {"task": "update", "id": "id", "configuration": list_of_dicts, "description": "string", "autosave": True/False}
        - {"task": "delete", "id": "id"}
        """
        self._worker_thread: Optional[threading.Thread] = None
        """The worker writing the queued changes, once it was started."""
        self._closing = threading.Event()
        """Set by `close`: the worker writes what is left and ends."""

    @property
    def persistent(self) -> bool:
        """
        Whether the library keeps its entries across a restart: False where tinydb is missing.
        """
        return getattr(self.config_db, "persistent", True)

    def submit(self, task: dict):
        """
        Queue a change for the worker (see `queue` for the tasks).

        :param task: The change.
        """
        self.queue.put(task)

    def autosave(self, configuration_dict: list[dict], description: str = "autosave"):
        """
        Keep a configuration as an autosave, of which the last config.AUTOSAVE_NUMBER are kept.

        :param configuration_dict: The configuration, as a list of dicts. Copied by the caller if it changes later.
        :param description: What the autosave is of.
        """
        self.submit({"task": "add",
                     "configuration": configuration_dict,
                     "description": description,
                     "title": f"autosave ({datetime.now(timezone.utc).replace(microsecond=0)})",
                     "valid": True,
                     "autosave": True})

    def start(self):
        """
        Start the worker thread, which writes the queued changes until the library is closed (see `close`).
        """
        self._worker_thread = threading.Thread(target=self._worker, daemon=True,
                                               name="Queue_Configuration_Database_Worker")
        self._worker_thread.start()

    def close(self, timeout: float = 10.0):
        """
        Write what is still queued, and end the worker. Called once the app is stopped, so the last changes - the
        autosave of a configuration started just before - are not lost with the worker, a daemon thread.

        :param timeout: The seconds to wait for the worker at most.
        """
        self._closing.set()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=timeout)
            if self._worker_thread.is_alive():
                logger.warning("Could not write all changes of the configuration library within {0} s."
                               .format(timeout))
        else:
            self.work_off()

    def _worker(self):
        """
        Write the queued changes, until the library is closed and nothing is left in the queue - or the app stopped
        without closing it.
        """
        while True:
            try:
                # The timeout is needed so we can check if the app should still run.
                task = self.queue.get(block=True, timeout=1)
            except queue.Empty:
                if self._closing.is_set() or not data_layer.running:
                    return
                continue
            try:
                self._handle(task)
            finally:
                self.queue.task_done()

    def work_off(self):
        """
        Write the queued changes on the calling thread, and return once there are none left.
        """
        while True:
            try:
                task = self.queue.get_nowait()
            except queue.Empty:
                return
            try:
                self._handle(task)
            finally:
                self.queue.task_done()

    def _handle(self, data: dict):
        """
        Write one change, and drop the oldest autosaves past config.AUTOSAVE_NUMBER.

        :param data: The change (see `queue`).
        """
        try:
            task = data.get("task", None)
            task = task.lower().strip() if task is not None else None
            # Get the additional attributes.
            configuration = data.get("configuration", None)
            description = data.get("description", None)
            title = data.get("title", None)
            version = data.get("version", None)
            public = data.get("public", None)
            autosave = data.get("autosave", None)
            config_id = data.get("id", str(uuid.uuid4()))

            if task == "add":
                if configuration is None:
                    configuration = []

                try:
                    _, _, errors = configuration_validation.validate(json.dumps(configuration, default=str))
                    if errors:
                        valid = False
                    else:
                        valid = True
                except Exception:
                    valid = False

                entry = {"id": config_id,
                         "title": title if title is not None else "unnamed",
                         "version": int(version) if version is not None else 1,
                         "public": public if public is not None else True,
                         "created_at": datetime.now(timezone.utc).isoformat(),
                         "updated_at": datetime.now(timezone.utc).isoformat(),
                         "valid": valid,
                         "autosave": autosave if autosave is not None else False,
                         "description": description if description is not None else "",
                         "modules": len(configuration),
                         "configuration": configuration}
                self.config_db.insert(entry)
                logger.debug("Added entry with the id '{0}' to configuration database.".format(config_id))

            elif task == "update":
                update_dict = {"updated_at": datetime.now(timezone.utc).isoformat()}
                if description is not None:
                    update_dict["description"] = description
                if title is not None:
                    update_dict["title"] = title
                if public is not None:
                    update_dict["public"] = public
                if version is not None:
                    update_dict["version"] = version
                if configuration is not None:
                    update_dict["configuration"] = configuration
                    update_dict["modules"] = len(configuration)
                    try:
                        _, _, errors = configuration_validation.validate(json.dumps(configuration, default=str))
                        if errors:
                            update_dict["valid"] = False
                        else:
                            update_dict["valid"] = True
                    except Exception:
                        update_dict["valid"] = False
                if autosave is not None:
                    update_dict["autosave"] = autosave

                updates = self.config_db.update(update_dict, 'id', config_id)
                if updates > 0:
                    logger.debug("Updated entry with the id '{0}' in configuration database.".format(config_id))
                else:
                    logger.warning("Could not update entry in configuration database. "
                                   "Could not find entry with the id '{0}'.".format(config_id))
            elif task == "delete":
                removals = self.config_db.remove('id', config_id)
                if removals > 0:
                    logger.debug("Removed entry with the id '{0}' from configuration database."
                                 .format(config_id))
                else:
                    logger.warning("Could not remove entry in configuration database. "
                                   "Could not find entry with the id '{0}'.".format(config_id))
            elif task is not None:
                logger.error("Unknown task in database query: {0}".format(task))

            # Check the number of autosave elements (config.AUTOSAVE_NUMBER) and remove the oldest ones,
            # if we have more.
            while len(self.config_db.search('autosave', True)) > config.AUTOSAVE_NUMBER:
                oldest_element = min(self.config_db.search('autosave', True),
                                     key=lambda x: x['updated_at'])
                self.config_db.remove('id', oldest_element.get("id"))
                logger.debug("Removed oldest autosave element from configuration database.")

        except Exception as e:
            logger.error("Something went wrong while trying to interact with the configuration database: {0}"
                         .format(str(e)), exc_info=config.EXC_INFO)

    def entries(self, convert_timestamps: bool = False, config_id: str = None) -> Union[list[dict], Optional[dict]]:
        """
        Get all entries of the configuration database.

        An entry looks like the following:

        {
            "id": str,
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
            "valid": True/False,
            "autosave": True/False,
            "description": str,
            "title": str,
            "version": int,
            "public": True/False,
            "modules": int,
            "configuration": configuration_dict
        }

        :param convert_timestamps: Convert the timestamps to be datetime.
        :param config_id: The id of a specific database entry.

        :returns: All database entries or exactly one if requested with id (can be None if id was not found).
        """
        if config_id is not None:
            entry = self.config_db.get('id', config_id)
            if entry is not None and convert_timestamps:
                entry["created_at"] = datetime.fromisoformat(entry["created_at"])
                entry["updated_at"] = datetime.fromisoformat(entry["updated_at"])
            return entry
        else:
            entries = self.config_db.all()
            # Sort by updated_at and autosave.
            entries = sorted(entries, key=lambda i: (not i['autosave'], i['updated_at']), reverse=True)
            # Convert the timestamps to be datetime.
            if convert_timestamps:
                for entry in entries:
                    entry["created_at"] = datetime.fromisoformat(entry["created_at"])
                    entry["updated_at"] = datetime.fromisoformat(entry["updated_at"])
            return entries
