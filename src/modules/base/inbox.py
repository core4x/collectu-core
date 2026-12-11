"""
The inbox of a module: the data objects waiting for it, and the monitor logging how full it is.

Every module other modules link to - tag, processor and output modules - has one. The modules linking to it put their
data objects into it, and the threads of the module itself take them out (see `AbstractReceivingModule`).
"""
import collections
import logging
import threading
import time
from typing import Callable, Hashable, Literal, NamedTuple, Optional

# Internal imports.
import config
import models
from metrics import Flow

STOP_FLUSH_SHARE: float = 0.8
"""
The share of config.STOP_TIMEOUT a module which is stopped may spend on working off its inbox first.

The rest of the timeout is the margin for the module's own stop routine. Whatever is still waiting then is dropped.
"""


class Delivery(NamedTuple):
    """
    A data object waiting in an inbox.
    """
    data: models.Data
    """The data object."""
    flow: Optional[Flow]
    """The flow it belongs to. None for a data object which did not come from a module of the pipeline."""
    arrived: float
    """When it was put into the inbox, as time.monotonic."""
    sender: Hashable = None
    """The id of the module which sent it."""


class Inbox:
    """
    The data objects waiting for a module, at most config.STOP_LIMIT of them.

    They wait in the order they arrived. With `latest_only`, only the latest data object of each sending module waits:
    a newer one of the same sender replaces it, and the senders are served in the order their latest data arrived. The
    inbox is then never full, as it holds one data object per sender.

    Put by the threads of every module linking to the module and taken by the threads of the module itself, so
    everything happens under one lock.
    """

    def __init__(self, latest_only: bool = False):
        """
        :param latest_only: Whether only the latest data object of each sender waits.
        """
        self.latest_only: bool = latest_only
        """Whether only the latest data object of each sender waits."""
        self._lock = threading.Lock()
        """Guards everything below."""
        self._arrived = threading.Condition(self._lock)
        """Notified when a data object arrives, and by `wake`."""
        self._settled_condition = threading.Condition(self._lock)
        """Notified when data objects were settled."""
        self._waiting: collections.deque[Delivery] = collections.deque()
        """The waiting data objects, oldest first."""
        self._latest: collections.OrderedDict[Hashable, Delivery] = collections.OrderedDict()
        """With latest_only: the latest data object of each sender, the one which arrived first first."""
        self._busy: int = 0
        """The number of data objects taken out, which were not reported done yet."""
        self._settled: int = 0
        """The number of data objects the inbox is done with: processed, replaced or discarded."""

    def __len__(self) -> int:
        return len(self._latest) if self.latest_only else len(self._waiting)

    def put(self, delivery: Delivery) -> Literal["stored", "replaced", "full"]:
        """
        Puts a data object into the inbox, and wakes one thread waiting for it.

        :param delivery: The data object.
        :returns: "replaced" if it replaced the waiting data object of the same sender, "full" if it was not stored,
            since config.STOP_LIMIT data objects are waiting already, and "stored" otherwise.
        """
        with self._lock:
            replaced = False
            if self.latest_only:
                replaced = self._latest.pop(delivery.sender, None) is not None
                self._latest[delivery.sender] = delivery
                if replaced:
                    self._settle(1)
            elif len(self._waiting) >= config.STOP_LIMIT:
                return "full"
            else:
                self._waiting.append(delivery)
            self._arrived.notify()
        return "replaced" if replaced else "stored"

    def take(self, timeout: float) -> Optional[Delivery]:
        """
        Takes out the next data object, waiting for one if there is none. Report it done once it was processed.

        :param timeout: The seconds to wait at most.
        :returns: The data object, or None if none arrived in time or `wake` was called.
        """
        with self._lock:
            if not len(self):
                self._arrived.wait(timeout=timeout)
                if not len(self):
                    return None
            self._busy += 1
            if self.latest_only:
                return self._latest.popitem(last=False)[1]
            return self._waiting.popleft()

    def done(self):
        """
        Reports a data object taken out as processed.
        """
        with self._lock:
            self._busy -= 1
            self._settle(1)

    def wait_for_backlog(self, timeout: float) -> bool:
        """
        Waits until the inbox is done with as many data objects as are waiting or being processed now. Data objects
        arriving meanwhile do not prolong the wait.

        :param timeout: The seconds to wait at most.
        :returns: True if it is.
        """
        with self._lock:
            target = self._settled + self._busy + len(self)
            return self._settled_condition.wait_for(lambda: self._settled >= target, timeout=timeout)

    def wake(self):
        """
        Wakes every thread waiting for a data object, e.g. so they notice that their module was stopped.
        """
        with self._lock:
            self._arrived.notify_all()

    def clear(self) -> list[Delivery]:
        """
        Takes out every waiting data object at once, in the order they would have been taken.

        :returns: The data objects taken out.
        """
        with self._lock:
            taken = [*self._waiting, *self._latest.values()]
            self._waiting.clear()
            self._latest.clear()
            self._settle(len(taken))
            return taken

    def _settle(self, count: int):
        """
        Counts data objects the inbox is done with. Called under the lock.

        :param count: The number of data objects.
        """
        if count:
            self._settled += count
            self._settled_condition.notify_all()


class QueueMonitor:
    """
    Logs how full an inbox is and how long the threads working it off are busy - once per change, not once per data
    object.

    Everything is reported by the threads putting data into the inbox: the threads of all modules linking to the
    module. The state is therefore only changed under a lock, so each message is logged once, however many threads
    observe the same state at the same time.

    Each limit has a hysteresis, so a fill level oscillating around it does not log again and again:

    - Warning limit: a warning for each multiple of config.WARNING_LIMIT the inbox grows into, which was not reported
      yet. Re-armed, with an info message, once the inbox fell below half of config.WARNING_LIMIT.
    - Stop limit: an error for the first data object dropped because the inbox is full. Re-armed, with an info message
      stating the number of dropped data objects, once the inbox fell 1 % below config.STOP_LIMIT.
    - Slow workers: a warning once the first thread is busy with a data object for longer than
      config.SLOW_WORKER_TIMEOUT. Re-armed once every thread reported as slow was seen idle again.
    """

    def __init__(self, logger: logging.Logger, name: str | Callable[[], str], hint: str = ""):
        """
        :param logger: The logger of the module the inbox belongs to.
        :param name: Whom the inbox is for, e.g. "module 'id'". Used in the log messages. A callable is asked each
            time a message is logged.
        :param hint: An optional explanation appended to the warning and error messages about the inbox.
        """
        self.logger = logger
        self._name = name
        self.hint = f" {hint}" if hint else ""
        self._lock = threading.Lock()
        """Guards the state below."""
        self._warned_multiple: int = 0
        """The highest multiple of config.WARNING_LIMIT reported since the warnings were re-armed."""
        self._dropped: int = 0
        """The number of data objects dropped since the inbox became full. Zero while it is not full."""
        self._slow_workers: set[Hashable] = set()
        """The threads reported as slow, which were not seen idle since."""

    @property
    def name(self) -> str:
        """
        Whom the inbox is for, as used in the log messages.
        """
        return self._name() if callable(self._name) else self._name

    def update(self, size: int):
        """
        Reports the size of the inbox after data was put into it.

        :param size: The number of data objects in the inbox.
        """
        warning_limit = max(1, config.WARNING_LIMIT)
        messages: list[tuple[int, str]] = []
        with self._lock:
            if self._dropped and size + config.STOP_LIMIT // 100 < config.STOP_LIMIT:
                messages.append((logging.INFO, f"Queue for {self.name} is back below the stop limit. "
                                               f"Dropped {self._dropped} data object(s) in the meantime."))
                self._dropped = 0

            multiple = size // warning_limit
            if multiple > self._warned_multiple:
                self._warned_multiple = multiple
                if not self._dropped:  # Growing is no news once the inbox was reported to be full.
                    messages.append((logging.WARNING, f"Queue for {self.name} is filling up "
                                                      f"({size}/{config.STOP_LIMIT} data objects).{self.hint}"))
            elif self._warned_multiple and size + warning_limit // 2 < warning_limit:
                self._warned_multiple = 0
                messages.append((logging.INFO, f"Queue for {self.name} is back below the warning limit "
                                               f"({warning_limit} data objects)."))

        # Logged outside the lock, so a slow log handler does not hold up the other threads.
        for level, message in messages:
            self.logger.log(level, message)

    def record_drop(self):
        """
        Reports a data object dropped because the inbox is full.
        """
        with self._lock:
            self._dropped += 1
            if self._dropped > 1:
                return
        self.logger.error(f"Queue for {self.name} is full ({config.STOP_LIMIT} data objects).{self.hint} "
                          f"Dropping data...")

    def update_worker(self, key: Hashable, busy_for: Optional[float]):
        """
        Reports how long a thread working off the inbox has been busy with its current data object.

        :param key: Identifies the thread.
        :param busy_for: The seconds the thread has been busy, or None if it is idle.
        """
        with self._lock:
            if busy_for is None:
                self._slow_workers.discard(key)
                return
            if busy_for <= config.SLOW_WORKER_TIMEOUT or key in self._slow_workers:
                return
            self._slow_workers.add(key)
            if len(self._slow_workers) > 1:
                return
        self.logger.warning(f"Worker for {self.name} has been processing for {busy_for:.1f}s "
                            f"(threshold: {config.SLOW_WORKER_TIMEOUT}s). "
                            f"The module may be blocked or overloaded.")
