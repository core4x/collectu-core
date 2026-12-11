"""
Changes (changes.py): what changes counts its changes, and whoever waits for the next one is woken instead of looking
again and again.
"""
import asyncio
import sys
import threading
import time
import unittest

# Internal imports.
from changes import Changes, wait_for_change


class _Loop:
    """
    Stands in for the event loop of a watcher: runs what is handed to it at once, and counts it.
    """

    def __init__(self, closed: bool = False):
        self.calls = 0
        self.closed = closed

    def call_soon_threadsafe(self, callback):
        if self.closed:
            raise RuntimeError("Event loop is closed")
        self.calls += 1
        callback()


def _later(seconds: float, action):
    """
    Do something on another thread after a while, as a module does while a stream waits.
    """
    threading.Timer(seconds, action).start()


class TestChanges(unittest.TestCase):

    def test_each_change_counts(self):
        changes = Changes()

        changes.changed()
        changes.changed()

        self.assertEqual(changes.version, 2)

    def test_a_watcher_is_woken_once_however_many_changes_come_before_it_looks(self):
        changes = Changes()
        loop, event = _Loop(), asyncio.Event()
        changes.watch(loop, event)

        for _ in range(100):
            changes.changed()

        self.assertTrue(event.is_set())
        self.assertEqual(loop.calls, 1)

    def test_a_watcher_whose_loop_closed_is_left_out(self):
        changes = Changes()
        changes.watch(_Loop(closed=True), asyncio.Event())

        changes.changed()

        self.assertEqual(changes.version, 1)

    def test_a_watcher_no_longer_watching_is_not_woken(self):
        changes = Changes()
        loop, event = _Loop(), asyncio.Event()
        changes.watch(loop, event)
        changes.unwatch(loop, event)

        changes.changed()

        self.assertFalse(event.is_set())
        self.assertFalse(changes.watched)


class TestCountingOnManyThreads(unittest.TestCase):

    def test_no_change_is_lost_when_many_threads_count_at_once(self):
        """
        Every module counts its data objects in the same Changes. Counted without a lock, a thread interrupted between
        reading and writing the version wrote its older count back over newer ones.
        """
        changes = Changes()
        threads, per_thread = 8, 20_000
        previous = sys.getswitchinterval()
        # Switching threads as often as possible, so an unguarded count would lose changes within this test.
        sys.setswitchinterval(1e-6)
        self.addCleanup(sys.setswitchinterval, previous)

        def count():
            for _ in range(per_thread):
                changes.changed()

        workers = [threading.Thread(target=count) for _ in range(threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        self.assertEqual(changes.version, threads * per_thread)


class TestWaitForChange(unittest.TestCase):

    def test_a_change_on_another_thread_ends_the_wait_at_once(self):
        changes = Changes()

        async def wait():
            _later(0.05, changes.changed)
            started = time.monotonic()
            await wait_for_change(changes, since=(0,), timeout=30)
            return time.monotonic() - started

        self.assertLess(asyncio.run(wait()), 5)
        self.assertEqual(changes.version, 1)

    def test_a_change_since_the_version_given_ends_the_wait_before_it_starts(self):
        changes = Changes()
        changes.changed()

        async def wait():
            started = time.monotonic()
            await wait_for_change(changes, since=(0,), timeout=30)
            return time.monotonic() - started

        self.assertLess(asyncio.run(wait()), 5)

    def test_without_a_change_the_wait_ends_after_its_timeout(self):
        changes = Changes()

        async def wait():
            started = time.monotonic()
            await wait_for_change(changes, since=(0,), timeout=0.05)
            return time.monotonic() - started

        self.assertGreaterEqual(asyncio.run(wait()), 0.04)
        self.assertFalse(changes.watched)

    def test_a_change_of_any_of_several_ends_the_wait(self):
        layout, data = Changes(), Changes()

        async def wait():
            _later(0.05, data.changed)
            started = time.monotonic()
            await wait_for_change(layout, data, since=(0, 0), timeout=30)
            return time.monotonic() - started

        self.assertLess(asyncio.run(wait()), 5)
        self.assertFalse(layout.watched or data.watched)


if __name__ == '__main__':
    unittest.main()
