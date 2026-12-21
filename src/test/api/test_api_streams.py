"""
The streams of the logs, of the data of the modules and of the metrics: each sends what changed as soon as it changed,
rather than whenever it looks next. The dashboard stream is in `test_api_dashboard.py`. And the snapshot of the metrics
the stream sends.
"""
import asyncio
import logging
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

# Internal imports.
import data_layer
import models
import utils.logging
from metrics import metrics_registry
from test.helpers import FakeImage, GlobalStateTestCase

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "routers", "auth.py")):
        raise ImportError("The interface submodule is not checked out.")
    import interface.api_v1.routers.v1.log as log
    import interface.api_v1.routers.v1.metric as metric
    import interface.api_v1.routers.v1.module as module
    import interface.api_v1.routers.v1.streaming as streaming

    api_available = True
except ImportError:
    # `interface` is a submodule, which CI does not check out, and FastAPI is among the submodule's requirements
    # rather than this repository's.
    api_available = False


class _Open:
    """
    A connection the client keeps open.
    """

    @staticmethod
    async def is_disconnected() -> bool:
        return False


def _first(generator, count: int, after_first=None) -> tuple[list[str], float]:
    """
    The first records a stream sends.

    :param generator: The stream.
    :param count: How many to read.
    :param after_first: Called once the first one is there, to change what the stream sends.
    :returns: The records, and the seconds it took from the first to the last.
    """

    async def collect():
        sent, first_at = [], None
        async for record in generator:
            sent.append(record)
            if first_at is None:
                first_at = time.monotonic()
                if after_first is not None:
                    after_first()
            if len(sent) == count:
                return sent, time.monotonic() - first_at

    return asyncio.run(asyncio.wait_for(collect(), timeout=10))


def _later(action, *args):
    """
    Do something on another thread a moment later, as a module or a logger does while a stream waits.
    """
    threading.Timer(0.05, action, args=args).start()


def _log_record(name: str, message: str) -> logging.LogRecord:
    return logging.LogRecord(name=name, level=logging.WARNING, pathname=__file__, lineno=1, msg=message, args=None,
                             exc_info=None)


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class StreamTestCase(GlobalStateTestCase):
    """
    A stream which waits half a minute before it looks without being told: what arrives sooner was pushed.
    """

    PUSHED_WITHIN: float = 5.0

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, streaming, "WAIT_SECONDS", streaming.WAIT_SECONDS)
        streaming.WAIT_SECONDS = 30
        self.trigger = utils.logging.LoggingTrigger(levels=["INFO", "WARNING", "ERROR", "CRITICAL"])


class TestLogStream(StreamTestCase):

    def test_a_new_log_is_sent_at_once(self):
        self.trigger.emit(_log_record("collectu.main", "Started."))

        sent, took = _first(log.log_message_generator(_Open()), 2,
                            after_first=lambda: _later(self.trigger.emit, _log_record("collectu.main", "Stopped.")))

        self.assertLess(took, self.PUSHED_WITHIN)
        self.assertIn("Started.", sent[0])
        self.assertIn("Stopped.", sent[1])


class TestModuleDataStream(StreamTestCase):

    def setUp(self):
        super().setUp()
        self.source = SimpleNamespace(
            configuration=models.ProcessorModule(id="source", module_name="processors.test.module_1"),
            last_data=models.Data(measurement="pressure", fields={"value": 7}))
        self.put("source", self.source)

    def _pass_on(self, value: int):
        # As the module does when it passes a data object on.
        self.source.last_data = models.Data(measurement="pressure", fields={"value": value})
        self.pipeline.data_changes.changed()

    def test_new_data_of_a_module_is_sent_at_once(self):
        sent, took = _first(module.data_stream_generator(_Open(), self.pipeline), 2,
                            after_first=lambda: _later(self._pass_on, 8))

        self.assertLess(took, self.PUSHED_WITHIN)
        self.assertIn('"value": 7', sent[0])
        self.assertIn('"value": 8', sent[1])

    def test_new_images_of_a_module_are_sent_as_what_they_are(self):
        """
        An image is a numpy array, whose `==` compares every pixel: the data of a module can not be compared with the
        last one sent.
        """
        def pass_on_an_image():
            self.source.last_data = models.Data(measurement="camera", fields={"image": FakeImage((2, 4, 3))})
            self.pipeline.data_changes.changed()

        pass_on_an_image()
        sent, took = _first(module.data_stream_generator(_Open(), self.pipeline, "source"), 2,
                            after_first=lambda: _later(pass_on_an_image))

        self.assertIn('"image": "<FakeImage uint8 2x4x3>"', sent[1])

    def test_a_missing_reading_is_sent_as_null(self):
        """
        As the route of the same data answers it: a browser refuses the `NaN` Python writes.
        """
        self.source.last_data = models.Data(measurement="pressure", fields={
            "value": float("nan"), "peaks": {1.5, float("inf")}, "unit": "bar"})

        sent, took = _first(module.data_stream_generator(_Open(), self.pipeline, "source"), 1)

        self.assertIn('"value": null', sent[0])
        self.assertIn('"unit": "bar"', sent[0])
        self.assertNotIn("Infinity", sent[0])

    def test_a_new_log_of_a_module_is_sent_at_once(self):
        record = _log_record("collectu.processors.test.module_1.source", "Overloaded.")

        sent, took = _first(module.data_stream_generator(_Open(), self.pipeline, "source"), 2,
                            after_first=lambda: _later(self.trigger.emit, record))

        self.assertLess(took, self.PUSHED_WITHIN)
        self.assertIn("Overloaded.", sent[1])

    def test_the_data_of_every_module_is_sent_together(self):
        for number in range(20):
            self.put(f"module{number}", SimpleNamespace(
                configuration=models.ProcessorModule(id=f"module{number}", module_name="processors.test.module_1"),
                last_data=None))

        sent, took = _first(module.data_stream_generator(_Open(), self.pipeline), 21)

        self.assertLess(took, 1)


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestMetricsStream(GlobalStateTestCase):

    def test_every_stream_sends_the_same_snapshot_taken_once_per_interval(self):
        self.addCleanup(setattr, metric, "INTERVAL_SECONDS", metric.INTERVAL_SECONDS)
        metric.INTERVAL_SECONDS = 0.2
        self.addCleanup(setattr, metric, "SNAPSHOT", metric.SNAPSHOT)
        metric.SNAPSHOT = metric.SharedSnapshot()
        taken = mock.Mock(wraps=metrics_registry.snapshot)

        async def two_streams():
            async def three(stream):
                sent = []
                async for record in stream:
                    sent.append(record)
                    if len(sent) == 3:
                        return sent

            return await asyncio.gather(three(metric.metrics_stream_generator(_Open())),
                                        three(metric.metrics_stream_generator(_Open())))

        with mock.patch.object(metrics_registry, "snapshot", taken):
            first, second = asyncio.run(asyncio.wait_for(two_streams(), timeout=10))

        self.assertEqual(taken.call_count, 3)
        self.assertEqual(first, second)


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestMetricsSnapshot(GlobalStateTestCase):

    def test_the_durations_of_a_module_and_a_flow_are_the_mean_and_the_maximum_of_the_last_minute(self):
        module_metrics = metrics_registry.register(module_id="output", module_name="outputs.test.collector_1")
        module_metrics.record_received()
        module_metrics.record_processed(0.002)
        module_metrics.record_processed(0.004)
        metrics_registry.record_end_to_end(source_id="source", output_id="output", seconds=0.01)

        snapshot = metric.get_metrics()

        self.assertEqual(snapshot.modules[0].processing_time_ms.model_dump(),
                         {"mean": 3.0, "max": 4.0, "sample_count": 2})
        self.assertEqual(snapshot.flows["source->output"].end_to_end_latency_ms.model_dump(),
                         {"mean": 10.0, "max": 10.0, "sample_count": 1})


if __name__ == '__main__':
    unittest.main()
