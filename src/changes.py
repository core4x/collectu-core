"""
Something of the app that changes, and who to wake when it does: a reader on an event loop - a stream of the api -
waits for the next change (see `wait_for_change`) instead of looking again and again.
"""
import asyncio
import threading


class Changes:
    """
    Counts the changes of one thing, and wakes the event loops watching it.

    `changed` is called on any thread, and returns at once: a watcher is woken on its own loop, once however many
    changes come before it gets to look.
    """

    def __init__(self):
        self.version: int = 0
        """Counts the changes, so a reader can tell whether there was one since it last looked."""
        self._watchers: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._lock = threading.Lock()

    @property
    def watched(self) -> bool:
        """
        Whether anybody watches.
        """
        return bool(self._watchers)

    def watch(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event):
        """
        Set an event on its loop with every change from now on.
        """
        with self._lock:
            self._watchers.add((loop, event))

    def unwatch(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event):
        """
        Stop setting an event.
        """
        with self._lock:
            self._watchers.discard((loop, event))

    def changed(self):
        """
        Count a change, and wake the watchers.

        Counted under the lock, although it is called for every data object a module passes on: `version += 1` reads,
        adds and writes, and a thread interrupted in between wrote its older count back over newer ones - the version
        went back, a reader who had looked in between saw its own count again, and missed the next change. The lock is
        uncontended almost always, which costs a fraction of a microsecond. A watcher registers before it compares the
        version (see `wait_for_change`): a change counted before it registered shows in that comparison, and one
        counted after wakes it.
        """
        with self._lock:
            self.version += 1
            if not self._watchers:
                return
            watchers = list(self._watchers)
        for loop, event in watchers:
            if event.is_set():
                # Already woken, and it reads the newest when it gets to it: no point in a second wake-up.
                continue
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                # The loop has closed; its watcher is gone.
                pass


async def wait_for_change(*watched: Changes, since: tuple[int, ...], timeout: float):
    """
    Wait until one of them changed since the versions given, at most for a while.

    :param watched: What to wait for.
    :param since: Their versions when the caller last looked, in the same order.
    :param timeout: The longest to wait, in seconds.
    """
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    for changes in watched:
        changes.watch(loop, event)
    try:
        if tuple(changes.version for changes in watched) == since:
            await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        for changes in watched:
            changes.unwatch(loop, event)
