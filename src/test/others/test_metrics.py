"""
The performance metrics of the modules and of the flows through a pipeline (metrics.py).
"""
import dataclasses
import json
import threading
import types
import unittest
from unittest import mock

# Internal imports.
import metrics
from metrics import (WINDOW_SECONDS, _Counter, _Durations, Flow, MetricsRegistry, ModuleMetrics, current_flow,
                     metrics_registry)
from test.helpers import GlobalStateTestCase


class _Clock:
    """
    Stands in for time.monotonic in metrics.py, and is moved forward by the test.
    """

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _use_clock(test: unittest.TestCase) -> _Clock:
    clock = _Clock()
    patcher = mock.patch.object(metrics, "time", types.SimpleNamespace(monotonic=clock))
    patcher.start()
    test.addCleanup(patcher.stop)
    return clock


class TestCounter(unittest.TestCase):
    """
    Counts events per second for the last minute, in one bucket per second, and all events ever.
    """

    def test_a_second_counts_once_it_is_over(self):
        counter = _Counter()
        for _ in range(3):
            counter.add(1000)
        self.assertEqual(counter.rate(1, 1000), 0.0, "The current second is not over yet.")
        self.assertEqual(counter.rate(1, 1001), 3.0)
        self.assertAlmostEqual(counter.rate(10, 1001), 0.3)
        self.assertAlmostEqual(counter.rate(60, 1001), 3 / 60)

    def test_events_leave_the_rate_as_time_passes_but_stay_in_the_total(self):
        counter = _Counter()
        counter.add(1000)
        counter.add(1005)
        self.assertEqual(counter.rate(1, 1006), 1.0)
        self.assertEqual(counter.rate(10, 1006), 0.2)
        self.assertEqual(counter.rate(60, 1125), 0.0)
        self.assertEqual(counter.total, 2)

    def test_it_holds_one_minute_however_many_events_there_are(self):
        counter = _Counter()
        for second in range(1000, 3000):
            for _ in range(5):
                counter.add(second)
        self.assertEqual(counter.rate(60, 3000), 5.0)
        self.assertEqual(counter.total, 10_000)
        self.assertEqual(len(counter._buckets), WINDOW_SECONDS + 1)

    def test_an_event_another_thread_read_the_clock_for_a_bit_earlier_counts_in_its_own_second(self):
        counter = _Counter()
        counter.add(1001)
        counter.add(1000)
        self.assertEqual(counter.rate(1, 1002), 1.0)
        self.assertEqual(counter.rate(2, 1002), 1.0)
        counter.add(900)
        self.assertEqual(counter.rate(60, 1002), 2 / 60, "An event older than the last minute only counts in the total.")
        self.assertEqual(counter.total, 3)

    def test_an_empty_window_has_no_rate(self):
        counter = _Counter()
        counter.add(1000)
        self.assertEqual(counter.rate(0, 1001), 0.0)
        self.assertEqual(counter.rate(-1, 1001), 0.0)


class TestDurations(unittest.TestCase):
    """
    Keeps the sum, the number and the maximum of the durations of every second of the last minute.
    """

    def test_nothing_is_known_without_samples(self):
        self.assertEqual(_Durations().summary(1000), (None, None, 0))

    def test_the_mean_and_the_maximum_of_the_last_minute(self):
        durations = _Durations()
        durations.add(1000, 0.1)
        durations.add(1000, 0.3)
        durations.add(1030, 0.2)
        mean, maximum, count = durations.summary(1030)
        self.assertAlmostEqual(mean, 0.2)
        self.assertEqual((maximum, count), (0.3, 3))

    def test_durations_older_than_a_minute_are_forgotten(self):
        durations = _Durations()
        durations.add(1000, 0.5)
        durations.add(1050, 0.1)
        self.assertEqual(durations.summary(1060)[2], 2)
        self.assertEqual(durations.summary(1061), (0.1, 0.1, 1))
        self.assertEqual(durations.summary(1200), (None, None, 0))
        self.assertEqual(len(durations._buckets), WINDOW_SECONDS + 1)


class TestModuleMetrics(unittest.TestCase):

    def setUp(self):
        self.clock = _use_clock(self)

    def test_a_snapshot_reports_in_milliseconds(self):
        module_metrics = ModuleMetrics(module_id="output", module_name="outputs.test.collector_1")
        module_metrics.record_received()
        module_metrics.record_processed(0.0015)
        module_metrics.record_wait(0.002)
        module_metrics.record_wait(0.004)

        snapshot = module_metrics.snapshot()

        self.assertEqual((snapshot["module_id"], snapshot["module_name"]), ("output", "outputs.test.collector_1"))
        self.assertEqual(snapshot["processing_time_ms"], {"mean": 1.5, "max": 1.5, "sample_count": 1})
        self.assertEqual(snapshot["queue_wait_ms"], {"mean": 3.0, "max": 4.0, "sample_count": 2})
        self.assertEqual((snapshot["throughput"]["received_total"], snapshot["throughput"]["processed_total"]),
                         (1, 1))
        json.dumps(snapshot)

    def test_the_rates_are_taken_over_the_last_full_seconds(self):
        module_metrics = ModuleMetrics(module_id="output", module_name="outputs.test.collector_1")
        for _ in range(5):
            module_metrics.record_received()
        self.clock.now += 1

        throughput = module_metrics.snapshot()["throughput"]

        self.assertEqual((throughput["received_per_sec_1s"], throughput["received_per_sec_10s"],
                          throughput["received_per_sec_60s"]), (5.0, 0.5, 0.08))
        self.assertEqual((throughput["processed_per_sec_1s"], throughput["processed_total"]), (0.0, 0))

    def test_negative_durations_are_ignored(self):
        """
        Two monotonic readings on different threads can be a hair out of order.
        """
        module_metrics = ModuleMetrics(module_id="output", module_name="outputs.test.collector_1")
        module_metrics.record_processed(-0.001)
        module_metrics.record_wait(-0.001)
        snapshot = module_metrics.snapshot()
        for key in ("processing_time_ms", "queue_wait_ms"):
            self.assertEqual(snapshot[key]["sample_count"], 0, key)
        self.assertEqual(snapshot["throughput"]["processed_total"], 1, "The data object was processed all the same.")

    def test_errors_and_drops_are_counted(self):
        module_metrics = ModuleMetrics(module_id="output", module_name="outputs.test.collector_1")
        module_metrics.record_error()
        module_metrics.record_drop()
        module_metrics.record_drop(3)
        module_metrics.record_drop(0)
        self.assertEqual(module_metrics.snapshot()["errors"], {"error_total": 1, "drop_total": 4})

    def test_what_several_threads_record_at_once_is_all_counted(self):
        module_metrics = ModuleMetrics(module_id="output", module_name="outputs.test.collector_1")

        def record():
            for _ in range(1000):
                module_metrics.record_received()
                module_metrics.record_error()

        threads = [threading.Thread(target=record) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        snapshot = module_metrics.snapshot()
        self.assertEqual((snapshot["throughput"]["received_total"], snapshot["errors"]["error_total"]),
                         (8000, 8000))

    def test_the_depth_of_the_inbox_of_the_module_is_reported(self):
        self.assertEqual(ModuleMetrics("a", "outputs.a", inbox=[1]).snapshot()["queue"], {"current_depth": 1})
        self.assertEqual(ModuleMetrics("b", "processors.b").snapshot()["queue"], {"current_depth": None})


class TestMetricsRegistry(GlobalStateTestCase):

    def test_there_is_one_registry(self):
        self.assertIs(MetricsRegistry(), metrics_registry)

    def test_a_module_is_registered_once(self):
        first = metrics_registry.register(module_id="output", module_name="outputs.test.collector_1")
        self.assertIs(metrics_registry.register(module_id="output", module_name="outputs.test.collector_1"), first)
        self.assertIs(metrics_registry.get("output"), first)
        self.assertIsNone(metrics_registry.get("unknown"))

    def test_a_reset_forgets_everything(self):
        metrics_registry.register(module_id="output", module_name="outputs.test.collector_1")
        metrics_registry.record_end_to_end(source_id="source", output_id="output", seconds=0.1)
        metrics_registry.reset()
        self.assertEqual(metrics_registry.snapshot(), {"modules": [], "flows": {}})

    def test_flows_are_measured_per_source_and_output(self):
        metrics_registry.record_end_to_end(source_id="source", output_id="first", seconds=0.1)
        metrics_registry.record_end_to_end(source_id="source", output_id="first", seconds=0.3)
        metrics_registry.record_end_to_end(source_id="source", output_id="second", seconds=0.2)
        metrics_registry.record_end_to_end(source_id="source", output_id="third", seconds=-1)

        flows = metrics_registry.snapshot()["flows"]

        self.assertEqual(sorted(flows), ["source->first", "source->second"])
        latency = flows["source->first"]["end_to_end_latency_ms"]
        self.assertEqual(latency, {"mean": 200.0, "max": 300.0, "sample_count": 2})

    def test_the_overall_performance_without_modules(self):
        self.assertEqual(metrics_registry.overall_performance(),
                         {"processed_per_min_min": None, "processed_per_min_max": None,
                          "processed_per_min_avg": None, "module_count": 0})

    def test_the_overall_performance_is_taken_across_all_modules(self):
        clock = _use_clock(self)
        busy = metrics_registry.register(module_id="busy", module_name="processors.busy")
        metrics_registry.register(module_id="idle", module_name="processors.idle")
        for _ in range(6):
            busy.record_processed(0.001)
        clock.now += 1

        self.assertEqual(metrics_registry.overall_performance(),
                         {"processed_per_min_min": 0.0, "processed_per_min_max": 6.0,
                          "processed_per_min_avg": 3.0, "module_count": 2})

    def test_a_snapshot_can_be_serialized(self):
        metrics_registry.register(module_id="output", module_name="outputs.test.collector_1", inbox=[])
        metrics_registry.record_end_to_end(source_id="source", output_id="output", seconds=0.1)
        snapshot = metrics_registry.snapshot()
        self.assertEqual([module["module_id"] for module in snapshot["modules"]], ["output"])
        self.assertEqual(json.loads(json.dumps(snapshot)), snapshot)


class TestFlow(unittest.TestCase):
    """
    The flow of a data object travels with it from module to module, beside it rather than on it, so it never reaches
    a serialization of the data.
    """

    def test_there_is_no_flow_outside_of_processing(self):
        self.assertIsNone(current_flow.get())

    def test_a_flow_is_not_changed_but_replaced(self):
        flow = Flow(source_id="source", started=1.0)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            flow.visited = frozenset({"other"})
        onward = dataclasses.replace(flow, visited=flow.visited | {"source"})
        self.assertEqual((flow.visited, onward.visited), (frozenset(), frozenset({"source"})))

    def test_a_flow_set_on_one_thread_is_not_seen_on_another(self):
        seen = []
        token = current_flow.set(Flow(source_id="source", started=1.0))
        try:
            thread = threading.Thread(target=lambda: seen.append(current_flow.get()))
            thread.start()
            thread.join()
        finally:
            current_flow.reset(token)
        self.assertEqual(seen, [None])


if __name__ == '__main__':
    unittest.main()
