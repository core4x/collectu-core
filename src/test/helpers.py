"""
Fixtures shared by the tests.

The app keeps its state in module globals - data_layer, the metrics registry, os.environ - and reads and writes its
files relative to the directory it was started from, which is src. The pipeline is an object of its own: each test
has a fresh one (see `GlobalStateTestCase.pipeline`). A test that changes any of it has to put it back,
or every test after it runs against what it left behind. GlobalStateTestCase does that for the globals, and
AppTestCase additionally runs each test in a directory of its own, laid out like a checkout.

The fake modules below follow the contract of real modules: an input module holds a connection its variable and tag
modules use, a variable module produces data, a tag module enriches it, a processor transforms it and an output module
is where it ends. Their data is produced by the test, through `emit`, rather than on a schedule of their own.
"""
import collections
import contextlib
import importlib.util
import logging.handlers
import os
import tempfile
import threading
import time
import types
import unittest
from dataclasses import dataclass, field
from typing import Any, Optional
from unittest import mock

# Internal imports.
import config
import configuration_library
import data_layer
import models
import pipeline as pipeline_module
import utils.logging
from metrics import metrics_registry
from pipeline import Pipeline
from modules.base.inputs.base import AbstractInputModule, AbstractTagModule, AbstractVariableModule
from modules.base.outputs.base import AbstractOutputModule
from modules.base.processors.base import AbstractProcessorModule

TIMEOUT: float = 5.0
"""Seconds a test waits for something another thread does. Generous, since CI runners can be slow."""

FAST_TIME = types.SimpleNamespace(time=time.time,
                                  monotonic=time.monotonic,
                                  sleep=lambda seconds: time.sleep(min(seconds, 0.01)))
"""
Stands in for the time module of pipeline.py, so its fixed waits do not add up over hundreds of starts and stops.
The retry interval of a failed start is a wait of its own, which ends when the module is stopped - AppTestCase sets
config.RETRY_INTERVAL to as short a time.
"""


def wait_for(predicate, timeout: float = TIMEOUT) -> bool:
    """
    Wait until the predicate holds.

    :param predicate: A callable without arguments.
    :param timeout: The maximum seconds to wait.
    :returns: True if the predicate held within the timeout, false otherwise.
    """
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


@contextlib.contextmanager
def full_disk():
    """
    Every file this process writes ends after a few bytes meanwhile, with an OSError - as on a disk which is full.
    Posix only.
    """
    import resource

    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (10, limits[1]))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)


JSONSCHEMA_AVAILABLE: bool = importlib.util.find_spec("jsonschema") is not None
"""jsonschema comes with fastmcp, an optional requirement of the interface submodule."""


def assert_matches_its_schema(spec: dict, path: str, method: str, body: Any) -> None:
    """
    Fail unless a body matches what the OpenAPI document says the route answers with 200 - what an mcp client checks a
    tool's answer against.

    :param spec: The OpenAPI document of the app (`app.openapi()`).
    :param path: The path as the document names it, e.g. "/api/v1/module/data/{id}".
    :param method: The method, lower case.
    :param body: The answer, parsed from JSON.
    :raises jsonschema.ValidationError: If it does not match.
    """
    import jsonschema

    schema = spec["paths"][path][method]["responses"]["200"]["content"]["application/json"]["schema"]
    jsonschema.Draft202012Validator({**schema, "components": spec["components"]}).validate(body)


def records_reaching_the_app(test: unittest.TestCase, name: str) -> list[logging.LogRecord]:
    """
    The records of a logger, and of the loggers below it, that reach the handlers of the app - those of the root
    logger, which utils.logging.start sets up - until the end of the test.

    :param test: The test, which removes the handler again when it ends.
    :param name: The name of the logger.
    :returns: The records, filled as they arrive.
    """
    handler = logging.handlers.BufferingHandler(capacity=1000)
    handler.addFilter(logging.Filter(name))
    root = logging.getLogger()
    root.addHandler(handler)
    test.addCleanup(root.removeHandler, handler)
    return handler.buffer


class Received:
    """
    Collects what a module receives, and lets a test wait for it.
    """

    def __init__(self):
        self._condition = threading.Condition()
        self.items: list = []
        """Everything received, in order."""

    def append(self, item):
        with self._condition:
            self.items.append(item)
            self._condition.notify_all()

    def wait_for(self, count: int, timeout: float = TIMEOUT) -> bool:
        """
        :param count: The number of items to wait for.
        :param timeout: The maximum seconds to wait.
        :returns: True if at least count items arrived within the timeout.
        """
        with self._condition:
            return self._condition.wait_for(lambda: len(self.items) >= count, timeout=timeout)


class Client(AbstractInputModule):
    """
    An input module holding the connection its variable and tag modules use.
    """
    description = "A client of the tests."

    @dataclass
    class Configuration(models.InputModule):
        """
        The configuration model of the module.
        """
        host: str = field(
            metadata=dict(description="The host to connect to.",
                          required=False),
            default="localhost")

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.connection: Optional[dict[str, Any]] = None
        """The connection, while the module is started."""
        self.start_calls: int = 0
        """How often the start method was called."""

    def start(self):
        self.start_calls += 1
        self.connection = {"host": self.configuration.host}

    def stop(self):
        self.connection = None


class ClientVariable(AbstractVariableModule):
    """
    A variable module of the client. Its data is produced by the test, through emit.
    """
    description = "A variable of the tests."

    @dataclass
    class Configuration(models.VariableModule):
        """
        The configuration model of the module.
        """
        input_module: str = field(
            metadata=dict(description="The id of the input module (inputs.test.client_1).",
                          required=True),
            default=None)

    def emit(self, **fields_) -> models.Data:
        """
        Forward a data object, tagged with the host of the connection of the client.

        :param fields_: The fields of the data object.
        :returns: The data object.
        """
        data = models.Data(measurement=self.configuration.measurement, fields=fields_,
                           tags={"host": self.input_module_instance.connection["host"]})
        self._call_links(data)
        return data


class ClientTag(AbstractTagModule):
    """
    A tag module of the client. Adds the host of the connection of the client.
    """
    description = "A tag of the tests."

    @dataclass
    class Configuration(models.TagModule):
        """
        The configuration model of the module.
        """
        input_module: str = field(
            metadata=dict(description="The id of the input module (inputs.test.client_1).",
                          required=True),
            default=None)
        key: str = field(
            metadata=dict(description="The key the host is stored under.",
                          required=False,
                          dynamic=True),
            default="host")

    def _run(self) -> dict[str, Any]:
        return {self._dyn(self.configuration.key, "str"): self.input_module_instance.connection["host"]}


class Source(AbstractVariableModule):
    """
    A variable module without an input module. Its data is produced by the test, through emit.
    """
    description = "A source of the tests."

    def emit(self, **fields_) -> models.Data:
        """
        Forward a data object.

        :param fields_: The fields of the data object.
        :returns: The data object.
        """
        data = models.Data(measurement=self.configuration.measurement, fields=fields_)
        self._call_links(data)
        return data


class Multiplier(AbstractProcessorModule):
    """
    Multiplies the field 'value'.
    """
    description = "A processor of the tests."
    field_requirements = ["(key value with number)"]

    @dataclass
    class Configuration(models.ProcessorModule):
        """
        The configuration model of the module.
        """
        factor: int = field(
            metadata=dict(description="The factor.",
                          required=False,
                          dynamic=True),
            default=2)

    def _run(self, data: models.Data) -> models.Data:
        data.fields["value"] = data.fields["value"] * self._dyn(self.configuration.factor, "int")
        return data


class Collector(AbstractOutputModule):
    """
    An output module collecting what it receives.
    """
    description = "An output of the tests."

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.received = Received()
        """What the module stored."""

    def _run(self, data: models.Data):
        self.received.append(data)


class Buffer(AbstractOutputModule):
    """
    An output module which can be the buffer of the others. It keeps what it is handed in memory, per module.
    """
    description = "A buffer of the tests."
    can_be_buffer = True

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self._lock = threading.Lock()
        self.stored: dict[str, list[models.Data]] = collections.defaultdict(list)
        """The buffered data objects, with the key they were stored under."""

    def _run(self, data: models.Data):
        pass

    def store_buffer_data(self, module_id: str, data: models.Data) -> bool:
        with self._lock:
            self.stored[module_id].append(data)
        return True

    def get_buffer_data(self, module_id: str) -> Optional[models.Data]:
        with self._lock:
            entries = self.stored.get(module_id)
            return entries.pop(0) if entries else None


MODULES: dict[str, type] = {
    "inputs.test.client_1": Client,
    "inputs.test.client_1.variable": ClientVariable,
    "inputs.test.client_1.tag": ClientTag,
    "inputs.test.source_1.variable": Source,
    "processors.test.multiplier_1": Multiplier,
    "outputs.test.collector_1": Collector,
    "outputs.test.buffer_1": Buffer,
}
"""The fake modules, by the module name a configuration uses."""


def module_config(module_id: str, module_name: str, **parameters) -> dict[str, Any]:
    """
    The configuration of one module, as the editor writes it - always with the panel it is placed on.

    :param module_id: The id of the module.
    :param module_name: The name of a registered module, usually one of MODULES.
    :param parameters: The other parameters. The version is the one of the fake modules and the panel is the
                       first one unless given.
    :returns: The module configuration.
    """
    return {"id": module_id, "module_name": module_name, "version": 1, "panel": "panel-1", **parameters}


def close_store(store):
    """
    Close the file of a store of utils.config_store. The app keeps it open for as long as it runs, while a test has
    to close it before its directory can be removed.

    :param store: The store.
    """
    database = getattr(store, "_db", None)
    if database is not None:
        database.close()


class GlobalStateTestCase(unittest.TestCase):
    """
    Puts the global state of the app back after each test.

    What data_layer holds is replaced by empty values for the duration of the test, and the metrics registry, the
    latest logs of the modules and the environment variables are restored. Each test has a pipeline of its own.
    """

    _DATA_LAYER: tuple[str, ...] = ("version", "running", "settings", "registered_modules", "mothership_data",
                                    "mothership_tasks", "latest_logs", "last_mothership_sending_error_log",
                                    "last_mothership_receiving_error_log")
    """The attributes of data_layer a test may change."""

    def setUp(self):
        super().setUp()
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)

        saved = {name: getattr(data_layer, name) for name in self._DATA_LAYER}
        self.addCleanup(self._restore_data_layer, saved)
        data_layer.version = "unknown"
        data_layer.running = True
        data_layer.settings = {}
        data_layer.registered_modules = data_layer.ModuleRegistry()
        data_layer.mothership_data = {}
        data_layer.mothership_tasks = {}
        data_layer.latest_logs = collections.deque(maxlen=config.NUMBER_OF_BUFFERED_LOGS)
        data_layer.last_mothership_sending_error_log = {}
        data_layer.last_mothership_receiving_error_log = {}

        metrics_registry.reset()
        self.addCleanup(metrics_registry.reset)

        last_logs = mock.patch.dict(utils.logging._last_log_of, clear=True)
        last_logs.start()
        self.addCleanup(last_logs.stop)

        self.pipeline: Pipeline = Pipeline()
        """The pipeline of the test, which runs nothing unless the test starts something in it."""

    def put(self, module_id: str, module):
        """
        Add a module - or what stands in for one - to the pipeline of the test, as the pipeline adds those it creates,
        so the modules find each other.

        :param module_id: The id it is found by.
        :param module: The module.
        """
        module.pipeline = self.pipeline
        self.pipeline.modules[module_id] = module

    def instance(self, module_id: str):
        """
        :param module_id: The id of a module running in the pipeline of the test.
        :returns: The module.
        """
        return self.pipeline.modules[module_id]

    @staticmethod
    def _restore_data_layer(saved: dict[str, Any]):
        for name, value in saved.items():
            setattr(data_layer, name, value)

    def patch_config(self, **values):
        """
        Change constants of config.py until the test ends.

        :param values: The constants and their values.
        """
        patcher = mock.patch.multiple(config, **values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def enter_app_directory(self) -> str:
        """
        Create a directory laid out like a checkout and make its src folder the working directory until the test
        ends - which is where the app runs from, so '../configuration', '../data' and '../settings.ini' are this
        directory's rather than the checkout's.

        :returns: The root of the directory.
        """
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        # Resolved, since the code under test compares resolved paths (/tmp is a link on macOS).
        root = os.path.realpath(directory.name)
        for folder in ("src", "configuration", "data", "logs"):
            os.makedirs(os.path.join(root, folder))
        previous = os.getcwd()
        os.chdir(os.path.join(root, "src"))
        self.addCleanup(os.chdir, previous)
        return root


class AppTestCase(GlobalStateTestCase):
    """
    Runs each test in a directory of its own, with the fake modules registered and nothing downloaded from the hub.
    """

    def setUp(self):
        super().setUp()
        self.root = self.enter_app_directory()
        os.environ["AUTO_START"] = "0"
        os.environ["AUTO_DOWNLOAD"] = "0"
        os.environ.pop("CONFIG", None)
        data_layer.registered_modules.update(MODULES)
        patcher = mock.patch.object(pipeline_module, "time", FAST_TIME)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.patch_config(RETRY_INTERVAL=0.01)

    def create_pipeline(self) -> Pipeline:
        """
        Create the pipeline of the test as main.py does - with a library of saved configurations - and stop it when the
        test ends, which also ends the threads of its modules, some of which are no daemon threads.

        The worker of the library is not started. It would outlive the test, since it runs for as long as the app
        does, and `ConfigurationLibrary.work_off` does its job on the test's thread instead.

        :returns: The pipeline, which is `self.pipeline` from now on.
        """
        library = configuration_library.ConfigurationLibrary()
        self.addCleanup(close_store, library.config_db)
        self.pipeline = Pipeline(library)
        self.addCleanup(self.pipeline.stop)
        return self.pipeline

    def write_configuration_file(self, filename: str, content: str) -> str:
        """
        Write a file into the configuration directory.

        :param filename: The filename, possibly with subdirectories.
        :param content: The content.
        :returns: The path of the file.
        """
        path = os.path.join(self.root, "configuration", filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write(content)
        return path


class FakeImage:
    """
    An image as a module passes it on - a numpy array of height x width x channels - without numpy, which the Core does
    not require: known by its `dtype` and `shape`, and, like a numpy array, refusing to say whether it equals another.
    """

    def __init__(self, shape: tuple = (1080, 1920, 3), dtype: str = "uint8"):
        self.shape = shape
        self.dtype = dtype

    def __eq__(self, other):
        raise ValueError("The truth value of an array with more than one element is ambiguous.")

    __hash__ = object.__hash__
