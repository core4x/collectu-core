import random
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

# Internal imports.
import config
import data_layer
import models
from pipeline import Pipeline
from metrics import Flow, current_flow, metrics_registry
from modules.base.base import AbstractModule, describe_module
from modules.base.outputs.base import AbstractOutputModule
from modules.base.processors.base import AbstractProcessorModule
from test.helpers import wait_for
from utils.logging import describe_configuration


class _Module(AbstractModule):
    pass


class _Output(AbstractOutputModule):
    def _run(self, data: models.Data):
        pass


class _Processor(AbstractProcessorModule):
    def _run(self, data: models.Data) -> models.Data:
        return data


class _WatchedEvent(threading.Event):
    """An event which tells when a thread started waiting for it."""

    def __init__(self):
        super().__init__()
        self.awaited = threading.Event()

    def wait(self, timeout=None):
        self.awaited.set()
        return super().wait(timeout)


class _Recorder:
    """Records the values of the data objects passed to it, and how many calls overlapped at most."""

    def __init__(self, delay: float = 0.0):
        self.values: list[int] = []
        self.max_overlap = 0
        self._delay = delay
        self._running = 0
        self._condition = threading.Condition()

    def record(self, data: models.Data):
        with self._condition:
            self._running += 1
            self.max_overlap = max(self.max_overlap, self._running)
        time.sleep(self._delay)
        with self._condition:
            self._running -= 1
            self.values.append(data.fields["value"])
            self._condition.notify_all()

    def wait_for(self, count: int, timeout: float = 5) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: len(self.values) >= count, timeout=timeout)


class _RecordingOutput(AbstractOutputModule):
    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.recorder = _Recorder()

    def _run(self, data: models.Data):
        self.recorder.record(data)


class _RecordingProcessor(AbstractProcessorModule):
    def __init__(self, configuration):
        super().__init__(configuration=configuration, thread_safe=True)
        self.recorder = _Recorder()

    def _run(self, data: models.Data) -> models.Data:
        self.recorder.record(data)
        return data


class _GlobalState(unittest.TestCase):
    """Restores the data layer, the metrics registry and the patched limits after each test, which has a pipeline of
    its own."""

    def setUp(self):
        patcher = mock.patch.multiple(config, WARNING_LIMIT=10, STOP_LIMIT=10000, SLOW_WORKER_TIMEOUT=60,
                                      STOP_TIMEOUT=1, START_TIMEOUT=60)
        patcher.start()
        self.addCleanup(patcher.stop)
        saved = data_layer.running
        self.addCleanup(setattr, data_layer, "running", saved)
        data_layer.running = True
        metrics_registry.reset()
        self.addCleanup(metrics_registry.reset)
        self.pipeline = Pipeline()

    def put(self, module_id: str, module):
        """Add a module - or what stands in for one - to the pipeline of the test under an id."""
        module.pipeline = self.pipeline
        self.pipeline.modules[module_id] = module

    @staticmethod
    def _data(value: int = 1) -> models.Data:
        return models.Data(measurement="test", fields={"value": value})

    @staticmethod
    def _drops(module_id: str) -> int:
        return metrics_registry.get(module_id).snapshot()["errors"]["drop_total"]


class TestDescribeModule(_GlobalState):
    """
    Log messages about another module name it by its id, its module name and the name the user gave it,
    since the id alone tells the user little.
    """

    def _register(self, module_id: str, module_name: str, name: str = ""):
        self.put(module_id, SimpleNamespace(
            configuration=SimpleNamespace(id=module_id, module_name=module_name, name=name)))

    def test_module_name_and_user_name(self):
        self._register("mu4ckw9ykcfmkdksdg", "inputs.general.user_input_1", name="Line 1")
        self.assertEqual(describe_module("mu4ckw9ykcfmkdksdg", self.pipeline),
                         "'mu4ckw9ykcfmkdksdg' (inputs.general.user_input_1, 'Line 1')")

    def test_without_user_name(self):
        self._register("mu4ckw9ykcfmkdksdg", "inputs.general.user_input_1")
        self.assertEqual(describe_module("mu4ckw9ykcfmkdksdg", self.pipeline),
                         "'mu4ckw9ykcfmkdksdg' (inputs.general.user_input_1)")

    def test_unknown_module_is_named_by_its_id(self):
        self.assertEqual(describe_module("missing", self.pipeline), "'missing'")
        self.put("bare", SimpleNamespace())
        self.assertEqual(describe_module("bare", self.pipeline), "'bare'")

    def test_a_module_which_is_not_running_is_named_by_its_configuration(self):
        self.pipeline._configuration = [SimpleNamespace(id="m1", module_name="outputs.test.collector_1", name="Line 1")]
        self.assertEqual(describe_module("m1", self.pipeline), "'m1' (outputs.test.collector_1, 'Line 1')")
        self.assertEqual(describe_module("missing", self.pipeline), "'missing'")

    def test_a_configuration_is_described_alike_as_object_and_as_dict(self):
        for entry, expected in (
                ({"id": "m1", "module_name": "inputs.test.source_1", "name": "Line 1"},
                 "'m1' (inputs.test.source_1, 'Line 1')"),
                ({"id": "m1", "module_name": "inputs.test.source_1"}, "'m1' (inputs.test.source_1)"),
                ({"id": "m1"}, "'m1'")):
            with self.subTest(entry=entry):
                self.assertEqual(describe_configuration(entry), expected)
                self.assertEqual(describe_configuration(SimpleNamespace(**entry)), expected)


class TestDropsAreRecorded(_GlobalState):
    """
    Every data object discarded before the module it was meant for could process it counts as a drop of that module:
    one which did not fit into its inbox, one a newer one replaced in its latest-only inbox, and one still waiting when
    the module was stopped.
    """

    def setUp(self):
        super().setUp()
        config.STOP_LIMIT = 5  # Restored by the patcher.

    def _without_threads(self, module):
        """Keeps the module from starting the threads which work off its inbox, so its data stays there."""
        self.put(module.configuration.id, module)
        patcher = mock.patch.object(module, "_start_consumers")
        patcher.start()
        self.addCleanup(patcher.stop)
        return module

    def _assert_full_inbox(self, module):
        self._without_threads(module)
        with self.assertLogs(module.logger, level="ERROR") as logs:
            for _ in range(config.STOP_LIMIT + 3):
                module.run(self._data())
        self.assertEqual(self._drops(module.configuration.id), 3)
        self.assertEqual(len(logs.records), 1)

    def test_full_output_inbox(self):
        self._assert_full_inbox(_Output(SimpleNamespace(id="output", module_name="outputs.test", active=True)))

    def test_full_processor_inbox(self):
        self._assert_full_inbox(
            _Processor(SimpleNamespace(id="processor", module_name="processors.test", active=True), thread_safe=True))

    def test_replaced_data_in_a_latest_only_inbox(self):
        module = self._without_threads(_Processor(SimpleNamespace(id="processor", module_name="processors.test",
                                                                  active=True, latest_data_only=True)))
        for sender in ("first", "first", "first", "second"):
            module.run(self._data(), sender=sender)
        self.assertEqual(self._drops("processor"), 2)
        self.assertEqual(len(module.inbox), 2)

    def test_data_still_waiting_when_the_module_is_stopped(self):
        module = self._without_threads(_Processor(SimpleNamespace(id="processor", module_name="processors.test",
                                                                  active=True)))
        module.started.set()
        for value in range(3):
            module.run(self._data(value))
        with self.assertLogs(module.logger, level="WARNING") as logs:
            Pipeline._stop_module(module)
        self.assertEqual(self._drops("processor"), 3)
        self.assertIn("Dropping 3 data object(s)", logs.records[-1].getMessage())


class TestMetricsBookkeeping(_GlobalState):

    def test_re_registered_module_reports_its_new_inbox(self):
        old_inbox, new_inbox = [], [self._data()]
        first = metrics_registry.register(module_id="module", module_name="outputs.old", inbox=old_inbox)
        second = metrics_registry.register(module_id="module", module_name="outputs.new", inbox=new_inbox)
        self.assertIs(first, second)
        self.assertEqual(second.snapshot()["module_name"], "outputs.new")
        self.assertEqual(second.snapshot()["queue"]["current_depth"], 1)

    def test_only_data_of_a_flow_ends_one(self):
        module = _Module(SimpleNamespace(id="sink", module_name="processors.test", active=True, links=[]))
        self.put("sink", module)

        module._call_links(self._data())
        self.assertEqual(metrics_registry.snapshot()["flows"], {})

        token = current_flow.set(Flow(source_id="source", started=time.monotonic(), visited=frozenset({"source"})))
        try:
            module._call_links(self._data())
        finally:
            current_flow.reset(token)
        self.assertEqual(list(metrics_registry.snapshot()["flows"]), ["source->sink"])

    def test_a_module_whose_links_lead_back_into_its_flow_ends_it(self):
        module = _Module(SimpleNamespace(id="loop", module_name="processors.test", active=True, links=["source"]))
        self.put("loop", module)
        self.put("source", SimpleNamespace(active=True, run=lambda data, flow, sender: None))

        token = current_flow.set(Flow(source_id="source", started=time.monotonic(), visited=frozenset({"source"})))
        try:
            module._call_links(self._data())
        finally:
            current_flow.reset(token)
        self.assertEqual(list(metrics_registry.snapshot()["flows"]), ["source->loop"])


class TestRestartInPlace(_GlobalState):
    """
    Pipeline.start_module restarts an existing module without a new configuration in place: the same instance is
    stopped, activated again and started. The threads working off its inbox have to be back - exactly as many as
    before, however the restart interleaves with the threads of the previous run.
    """

    def _register(self, module):
        self.put(module.configuration.id, module)

    @staticmethod
    def _reactivate(module):
        """The part of Pipeline.start_module which restarts a stopped module in place."""
        module.active = True
        Pipeline._start_module(module)

    @staticmethod
    def _threads(name: str) -> list[str]:
        """Returns the names of the running threads with the given name."""
        return [thread.name for thread in threading.enumerate() if thread.name == name]

    @staticmethod
    def _deactivate(module):
        """Lets the threads working off the inbox of the module leave, and waits for them."""
        module.active = False
        module.inbox.wake()
        for thread in threading.enumerate():
            if thread.name == f"Inbox_{module.configuration.id}":
                thread.join(timeout=5)

    def test_the_threads_of_the_inbox_are_restarted_once(self):
        for cls in (_RecordingOutput, _RecordingProcessor):
            for old_thread_left in (True, False):
                with self.subTest(module=cls.__name__, old_thread_left=old_thread_left):
                    module_id = f"{cls.__name__}_{int(old_thread_left)}"
                    module = cls(SimpleNamespace(id=module_id, module_name="test.module", active=True, links=[]))
                    self._register(module)
                    self.addCleanup(self._deactivate, module)
                    module.started.set()
                    module.run(self._data(1))
                    self.assertTrue(module.recorder.wait_for(1))
                    (old_thread,) = module._consumers

                    if old_thread_left:
                        Pipeline._stop_module(module)
                        old_thread.join(timeout=5)
                        self.assertFalse(old_thread.is_alive(), "The thread did not leave after the stop.")
                        self._reactivate(module)
                    else:
                        # Keeps the thread from noticing the stop before the module is active again.
                        with module._consumers_lock:
                            Pipeline._stop_module(module)
                            module.active = True
                        Pipeline._start_module(module)

                    module.run(self._data(2))
                    self.assertTrue(module.recorder.wait_for(2), "Nothing was processed after the restart.")
                    self.assertEqual(module.recorder.values, [1, 2])
                    self.assertEqual(self._threads(f"Inbox_{module_id}"), [f"Inbox_{module_id}"])
                    # A thread which did not notice the stop carries on, no second one is started.
                    self.assertEqual(old_thread in module._consumers, not old_thread_left)

    def test_a_module_gets_its_number_of_threads_back(self):
        module = _Processor(SimpleNamespace(id="processor", module_name="test.module", active=True, links=[],
                                            worker_count=2))
        self._register(module)
        self.addCleanup(self._deactivate, module)
        module.started.set()
        module.run(self._data(1))
        self.assertEqual(len(self._threads("Inbox_processor")), 2)

        Pipeline._stop_module(module)
        self.assertTrue(wait_for(lambda: not self._threads("Inbox_processor")))
        self._reactivate(module)
        module.run(self._data(2))
        self.assertEqual(len(self._threads("Inbox_processor")), 2)

    def test_a_module_stopped_meanwhile_gets_no_threads(self):
        module = _Processor(SimpleNamespace(id="processor", module_name="test.module", active=False, links=[]))
        self._register(module)
        module._start_consumers(2)
        self.assertEqual(module._consumers, {})

    def test_data_waiting_for_readiness_is_dropped_by_a_stop(self):
        for cls in (_RecordingOutput, _RecordingProcessor):
            with self.subTest(module=cls.__name__):
                module = cls(SimpleNamespace(id=cls.__name__, module_name="test.module", active=True, links=[]))
                module.started = _WatchedEvent()
                self._register(module)
                self.addCleanup(self._deactivate, module)
                module.run(self._data(1))  # The module never reported to be ready, so the data waits.
                (thread,) = module._consumers
                self.assertTrue(module.started.awaited.wait(timeout=5), "The thread did not wait for readiness.")

                with self.assertLogs(module.logger, level="WARNING"):
                    Pipeline._stop_module(module)
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), "The thread did not leave after the stop.")
                self.assertEqual(module.recorder.values, [], "Data was processed without the module being ready.")
                self.assertEqual(self._drops(cls.__name__), 1)

                self._reactivate(module)
                module.run(self._data(2))
                self.assertTrue(module.recorder.wait_for(1), "Nothing was processed after the restart.")
                self.assertEqual(module.recorder.values, [2])

    def test_a_ready_module_works_off_its_inbox_before_it_stops(self):
        module = _RecordingOutput(SimpleNamespace(id="output", module_name="test.module", active=True, links=[]))
        module.recorder = _Recorder(delay=0.01)
        self._register(module)
        self.addCleanup(self._deactivate, module)
        module.started.set()
        for value in range(10):
            module.run(self._data(value))

        Pipeline._stop_module(module)

        self.assertEqual(module.recorder.values, list(range(10)))
        self.assertEqual(self._drops("output"), 0)

    def test_restarts_under_load(self):
        # Restored by the patcher. Nothing is dropped for being too much, and nothing is logged about it.
        config.STOP_LIMIT = config.WARNING_LIMIT = 1_000_000
        config.STOP_TIMEOUT = 0.05
        for cls in (_RecordingOutput, _RecordingProcessor):
            with self.subTest(module=cls.__name__):
                module = cls(SimpleNamespace(id=cls.__name__, module_name="test.module", active=True, links=[]))
                module.recorder = _Recorder(delay=0.0005)
                self._register(module)
                self.addCleanup(self._deactivate, module)
                module.started.set()
                done = threading.Event()

                def produce(first_value: int):
                    value = first_value
                    while not done.is_set():
                        module.run(self._data(value))
                        value += 1
                        time.sleep(0.0002)

                producers = [threading.Thread(target=produce, args=(index * 1_000_000,)) for index in range(3)]
                for producer in producers:
                    producer.start()
                # A stop drops what the module could not work off in time, and says so.
                quiet = mock.patch.object(module.logger, "warning")
                quiet.start()
                self.addCleanup(quiet.stop)
                try:
                    for _ in range(25):
                        Pipeline._stop_module(module)
                        time.sleep(random.uniform(0, 0.005))
                        self._reactivate(module)
                        time.sleep(random.uniform(0, 0.005))
                finally:
                    done.set()
                    for producer in producers:
                        producer.join()

                # Data put into the inbox right after a stop waits for the next data object after the restart.
                module.run(self._data(-1))
                metrics = metrics_registry.get(module.configuration.id)

                def settled() -> bool:
                    snapshot = metrics.snapshot()
                    return (len(module.recorder.values) + snapshot["errors"]["drop_total"]
                            == snapshot["throughput"]["received_total"])

                self.assertTrue(wait_for(settled, timeout=20), "A data object was neither processed nor dropped.")
                self.assertEqual(len(set(module.recorder.values)), len(module.recorder.values),
                                 "A data object was processed twice.")
                self.assertEqual(module.recorder.max_overlap, 1, "Two threads processed data at once.")
