"""
The inbox of a module (modules.base.inbox): the data objects waiting for it, in order or only the latest of each sender,
the threads of the module working it off, and the monitor logging how full it is.
"""
import logging
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

# Internal imports.
import config
import models
from metrics import Flow, metrics_registry
from modules.base.inbox import Delivery, Inbox, QueueMonitor
from modules.base.processors.base import AbstractProcessorModule
from test.helpers import TIMEOUT, GlobalStateTestCase, Received, wait_for


def _delivery(value: int, sender: str = "source") -> Delivery:
    return Delivery(data=models.Data(measurement="test", fields={"value": value}), flow=None,
                    arrived=time.monotonic(), sender=sender)


def _values(inbox: Inbox) -> list[int]:
    """Takes out everything waiting in the inbox."""
    values = []
    while (delivery := inbox.take(timeout=0)) is not None:
        values.append(delivery.data.fields["value"])
        inbox.done()
    return values


class TestInbox(unittest.TestCase):

    def setUp(self):
        patcher = mock.patch.object(config, "STOP_LIMIT", 3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_data_waits_in_the_order_it_arrived(self):
        inbox = Inbox()
        for value, sender in ((1, "first"), (2, "second"), (3, "first")):
            self.assertEqual(inbox.put(_delivery(value, sender)), "stored")
        self.assertEqual(_values(inbox), [1, 2, 3])

    def test_a_full_inbox_takes_no_more(self):
        inbox = Inbox()
        for value in range(3):
            inbox.put(_delivery(value))
        self.assertEqual(inbox.put(_delivery(3)), "full")
        self.assertEqual(len(inbox), 3)

    def test_only_the_latest_data_of_each_sender_waits(self):
        inbox = Inbox(latest_only=True)
        outcomes = [inbox.put(_delivery(value, sender))
                    for value, sender in ((1, "first"), (2, "second"), (3, "first"), (4, "first"), (5, "third"))]
        self.assertEqual(outcomes, ["stored", "stored", "replaced", "replaced", "stored"])
        # The senders are served in the order their latest data arrived.
        self.assertEqual(_values(inbox), [2, 4, 5])

    def test_a_latest_only_inbox_is_never_full(self):
        inbox = Inbox(latest_only=True)
        for value in range(10):
            self.assertNotEqual(inbox.put(_delivery(value, sender=str(value))), "full")
        self.assertEqual(len(inbox), 10)

    def test_taking_from_an_empty_inbox_waits_for_data(self):
        inbox = Inbox()
        threading.Timer(0.05, inbox.put, args=(_delivery(1),)).start()
        delivery = inbox.take(timeout=TIMEOUT)
        self.assertEqual(delivery.data.fields["value"], 1)

    def test_taking_from_an_empty_inbox_gives_up_after_the_timeout(self):
        self.assertIsNone(Inbox().take(timeout=0.01))

    def test_waking_ends_the_wait_for_data(self):
        inbox = Inbox()
        threading.Timer(0.05, inbox.wake).start()
        started = time.monotonic()
        self.assertIsNone(inbox.take(timeout=TIMEOUT))
        self.assertLess(time.monotonic() - started, TIMEOUT / 2)

    def test_clearing_takes_out_what_is_waiting_in_order(self):
        inbox = Inbox()
        for value in range(2):
            inbox.put(_delivery(value))
        self.assertEqual([delivery.data.fields["value"] for delivery in inbox.clear()], [0, 1])
        self.assertEqual(len(inbox), 0)

    def test_the_backlog_is_waited_for_until_it_was_processed(self):
        inbox = Inbox()
        for value in range(2):
            inbox.put(_delivery(value))

        def work_off():
            for _ in range(2):
                inbox.take(timeout=TIMEOUT)
                time.sleep(0.01)
                inbox.done()

        threading.Thread(target=work_off).start()
        self.assertTrue(inbox.wait_for_backlog(timeout=TIMEOUT))
        self.assertEqual(len(inbox), 0)

    def test_data_arriving_meanwhile_does_not_prolong_the_wait_for_the_backlog(self):
        inbox = Inbox()
        inbox.put(_delivery(0))
        taken = inbox.take(timeout=0)
        inbox.put(_delivery(1))  # Arrived before the wait, so it is part of the backlog.

        def work_off():
            inbox.done()
            inbox.take(timeout=TIMEOUT)
            inbox.put(_delivery(2))  # Arrives meanwhile.
            inbox.done()

        self.assertIsNotNone(taken)
        threading.Timer(0.05, work_off).start()
        self.assertTrue(inbox.wait_for_backlog(timeout=TIMEOUT))
        self.assertEqual(len(inbox), 1)

    def test_the_wait_for_the_backlog_ends_with_the_timeout(self):
        inbox = Inbox()
        inbox.put(_delivery(0))
        self.assertFalse(inbox.wait_for_backlog(timeout=0.01))

    def test_replaced_and_discarded_data_counts_as_worked_off(self):
        inbox = Inbox(latest_only=True)
        inbox.put(_delivery(0))
        threading.Timer(0.05, inbox.put, args=(_delivery(1),)).start()
        self.assertTrue(inbox.wait_for_backlog(timeout=TIMEOUT))
        threading.Timer(0.05, inbox.clear).start()
        self.assertTrue(inbox.wait_for_backlog(timeout=TIMEOUT))


def _levels(logs) -> list[str]:
    """Returns the level names of the captured log records in order."""
    return [record.levelname for record in logs.records]


def _messages(logs, level: str) -> list[str]:
    """Returns the messages of the captured log records with the given level."""
    return [record.getMessage() for record in logs.records if record.levelname == level]


class TestQueueMonitor(GlobalStateTestCase):
    """
    The monitor decides what the log of a filling inbox looks like: every message once, however many threads report
    the same state, and no repetition while the fill level oscillates around a limit.
    """

    def setUp(self):
        super().setUp()
        self.patch_config(WARNING_LIMIT=10, STOP_LIMIT=10000, SLOW_WORKER_TIMEOUT=60)
        self.logger = logging.getLogger("test.queue_monitor")
        self.monitor = QueueMonitor(logger=self.logger, name="module 'target'")

    @staticmethod
    def _concurrently(call, threads: int = 16):
        barrier = threading.Barrier(threads)

        def target():
            barrier.wait()
            call()

        started = [threading.Thread(target=target) for _ in range(threads)]
        for thread in started:
            thread.start()
        for thread in started:
            thread.join()

    def test_concurrent_reports_are_logged_once(self):
        with self.assertLogs(self.logger, level="WARNING") as logs:
            self._concurrently(lambda: self.monitor.update(size=10))
            self._concurrently(lambda: self.monitor.record_drop())
        self.assertEqual(_levels(logs), ["WARNING", "ERROR"])

    def test_warning_limit_hysteresis(self):
        with self.assertLogs(self.logger, level="INFO") as logs:
            # Oscillating around the warning limit, but never below half of it.
            for size in (10, 9, 10, 9, 10, 5, 10):
                self.monitor.update(size=size)
            self.monitor.update(size=4)
            self.monitor.update(size=10)
        self.assertEqual(_levels(logs), ["WARNING", "INFO", "WARNING"])
        self.assertEqual(_messages(logs, "WARNING")[0],
                         "Queue for module 'target' is filling up (10/10000 data objects).")

    def test_each_multiple_is_reported_once(self):
        with self.assertLogs(self.logger, level="WARNING") as logs:
            for size in (10, 20, 15, 20, 25, 30, 21, 30):
                self.monitor.update(size=size)
        self.assertEqual(len(logs.records), 3)

    def test_stop_limit_hysteresis(self):
        with self.assertLogs(self.logger, level="INFO") as logs:
            for _ in range(5):
                self.monitor.record_drop()
            # Less than 1 % below the stop limit.
            self.monitor.update(size=9950)
            self.monitor.record_drop()
            self.monitor.update(size=9899)
        self.assertEqual(_levels(logs), ["ERROR", "INFO"])
        self.assertEqual(_messages(logs, "INFO"), [
            "Queue for module 'target' is back below the stop limit. Dropped 6 data object(s) in the meantime."])

    def test_slow_workers_warn_once(self):
        first, second = object(), object()
        with self.assertLogs(self.logger, level="WARNING") as logs:
            self.monitor.update_worker(key=first, busy_for=61.0)
            self.monitor.update_worker(key=second, busy_for=61.0)
            self.monitor.update_worker(key=first, busy_for=None)
            self.monitor.update_worker(key=first, busy_for=62.0)  # The second one was not seen idle yet.
            self.monitor.update_worker(key=first, busy_for=None)
            self.monitor.update_worker(key=second, busy_for=None)
            self.monitor.update_worker(key=second, busy_for=1.0)  # Below the threshold.
            self.monitor.update_worker(key=second, busy_for=61.0)
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(logs.records[0].getMessage(),
                         "Worker for module 'target' has been processing for 61.0s (threshold: 60s). "
                         "The module may be blocked or overloaded.")


class _Processor(AbstractProcessorModule):
    """
    Records what it processes, on which thread, and how many data objects it processed at once at most. Blocks in
    _run until released, if asked to.
    """

    def __init__(self, configuration, thread_safe: bool = False):
        super().__init__(configuration=configuration, thread_safe=thread_safe)
        self.received = Received()
        self.threads: set[str] = set()
        self.release = threading.Event()
        self.release.set()
        self.running = threading.Event()
        self.max_overlap = 0
        self._overlap = 0
        self._lock = threading.Lock()

    def _run(self, data: models.Data) -> models.Data:
        with self._lock:
            self._overlap += 1
            self.max_overlap = max(self.max_overlap, self._overlap)
        self.running.set()
        self.release.wait(TIMEOUT)
        time.sleep(0.005)
        with self._lock:
            self._overlap -= 1
        self.threads.add(threading.current_thread().name + str(threading.get_ident()))
        self.received.append(data.fields["value"])
        return None


class TestTheThreadsOfTheInbox(GlobalStateTestCase):
    """
    The threads of a module work off its inbox: as many as its worker_count says, or a thread for every data object.
    """

    def _processor(self, thread_safe: bool = False, **parameters) -> _Processor:
        processor = _Processor(models.ProcessorModule(id="processor", module_name="processors.test.module_1",
                                                      **parameters), thread_safe=thread_safe)
        self.put("processor", processor)
        processor.started.set()
        self.addCleanup(processor._release_event_loop)
        self.addCleanup(processor.inbox.wake)
        self.addCleanup(setattr, processor, "active", False)
        self.addCleanup(processor.release.set)
        return processor

    @staticmethod
    def _data(value: int) -> models.Data:
        return models.Data(measurement="test", fields={"value": value})

    def _overlap(self, processor: _Processor, count: int = 12) -> int:
        for value in range(count):
            processor.run(self._data(value))
        self.assertTrue(processor.received.wait_for(count))
        return processor.max_overlap

    def test_one_thread_works_off_the_inbox_in_order(self):
        processor = self._processor()
        self.assertEqual(self._overlap(processor), 1)
        self.assertEqual(processor.received.items, list(range(12)))
        self.assertEqual([thread.name for thread in processor._consumers], ["Inbox_processor"])

    def test_several_threads_work_off_the_inbox_at_once(self):
        processor = self._processor(worker_count=3)
        processor.release.clear()
        for value in range(3):
            processor.run(self._data(value))
        self.assertTrue(wait_for(lambda: processor.max_overlap == 3))
        processor.release.set()
        self.assertTrue(processor.received.wait_for(3))
        self.assertEqual(len(processor._consumers), 3)

    def test_a_thread_safe_module_has_one_thread_whatever_is_configured(self):
        processor = self._processor(thread_safe=True, worker_count=3)
        self.assertEqual(self._overlap(processor), 1)

    def test_without_threads_every_data_object_gets_a_thread_of_its_own(self):
        processor = self._processor(worker_count=0)
        processor.release.clear()
        for value in range(3):
            processor.run(self._data(value))
        self.assertTrue(wait_for(lambda: processor.max_overlap == 3))
        processor.release.set()
        self.assertTrue(processor.received.wait_for(3))
        self.assertEqual(processor._consumers, {})
        self.assertEqual(len(processor.threads), 3)

    def test_only_the_latest_data_of_each_sender_is_processed_if_asked(self):
        processor = self._processor(latest_data_only=True)
        processor.release.clear()
        processor.run(self._data(0), sender="first")
        self.assertTrue(processor.running.wait(TIMEOUT), "The first data object was not taken.")
        for value, sender in ((1, "first"), (2, "second"), (3, "first")):
            processor.run(self._data(value), sender=sender)
        processor.release.set()

        self.assertTrue(processor.received.wait_for(3))
        self.assertFalse(processor.received.wait_for(4, timeout=0.2))
        self.assertEqual(processor.received.items, [0, 2, 3])
        self.assertEqual(metrics_registry.get("processor").snapshot()["errors"]["drop_total"], 1)

    def test_nothing_is_processed_before_the_module_is_ready(self):
        processor = self._processor()
        processor.started.clear()
        processor.run(self._data(1))
        self.assertFalse(processor.received.wait_for(1, timeout=0.2))
        processor.started.set()
        self.assertTrue(processor.received.wait_for(1))

    def test_how_long_the_data_waited_is_recorded(self):
        processor = self._processor()
        processor.run(self._data(1), flow=Flow(source_id="source", started=time.monotonic()))
        self.assertTrue(processor.received.wait_for(1))
        self.assertTrue(wait_for(lambda: metrics_registry.get("processor").snapshot()["queue_wait_ms"]
                                 ["sample_count"] == 1))

    def test_a_thread_busy_for_too_long_is_reported(self):
        self.patch_config(SLOW_WORKER_TIMEOUT=0)
        processor = self._processor(name="Line 1")
        processor.release.clear()
        processor.run(self._data(0))
        self.assertTrue(processor.running.wait(TIMEOUT))
        time.sleep(0.01)
        with self.assertLogs(processor.logger, level="WARNING") as logs:
            processor.run(self._data(1))
        self.assertIn("Worker for module 'processor' (processors.test.module_1, 'Line 1') has been processing for",
                      logs.output[0])

    def test_the_inbox_depth_is_reported(self):
        processor = self._processor()
        processor.release.clear()
        for value in range(3):
            processor.run(self._data(value))
        self.assertTrue(processor.running.wait(TIMEOUT))
        self.assertEqual(metrics_registry.get("processor").snapshot()["queue"]["current_depth"], 2)


if __name__ == '__main__':
    unittest.main()
