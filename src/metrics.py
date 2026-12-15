"""
Per-module and pipeline-level performance metrics.

Per-module runtime metrics
---------------------------
Each module instance owns a `ModuleMetrics` object, obtained once via
`metrics_registry.register()`, which tracks:

* throughput      - received and processed data objects per second over the last
                     1, 10 and 60 full seconds, plus lifetime totals.
* processing time - wall-clock duration of each `_run()` call: mean and maximum
                     over the last minute.
* queue wait      - how long a data object waited in the inbox of the module,
                     from `run()` putting it there to a thread of the module taking it out.
* queue depth     - live number of data objects in the inbox of the module, if it has one.
* errors / drops  - lifetime counters.

Rates and durations are kept in rings of one bucket per second (`_Counter`, `_Durations`):
recording adds to the bucket of the current second, so it costs the same at any rate and
the memory never grows. The price is a resolution of one second - the 1 s rate is the
last full second. One lock per module guards all of its counters.

Per-flow end-to-end latency
-----------------------------
A data object travels with its `Flow`: the module it came from first, when it
left that module, and the modules it passed since. Input and variable modules
start a flow with every data object they pass on; every other module hands on
the flow of the data object it works on, which the thread working on it finds
in `current_flow`. A module ending a flow - an output module, or one whose
links all lead back into modules the flow passed already - records the elapsed
time via `metrics_registry.record_end_to_end()`, so
`metrics_registry.snapshot()["flows"]` gives the latency of every source and
end of a flow through the pipeline.

Registry and snapshotting
---------------------------
`MetricsRegistry` is a thread-safe, process-wide singleton
(`metrics_registry`) owning every `ModuleMetrics` instance plus the
per-flow latencies. `metrics_registry.snapshot()` returns a fully
JSON-serializable dict:

    {
      "modules": [ <ModuleMetrics.snapshot()>, ... ],
      "flows": {
        "<source_module_id>-><end_module_id>": {
          "end_to_end_latency_ms": {"mean": ..., "max": ..., "sample_count": ...}
        },
        ...
      }
    }

All durations are reported in milliseconds; internal storage is in
seconds. Mean and maximum are `None` while nothing was recorded in the last
minute, so downstream consumers don't need to special-case an idle pipeline.

Observer
---------
`observer`, if set, is told of every duration as it is measured - `utils.telemetry` sets it to record them into
histograms for OpenTelemetry. It is called outside the locks of this module, and costs nothing while it is `None`.
"""
import contextvars
import dataclasses
import statistics
import threading
import time
from typing import Dict, Optional, Protocol, Sized


WINDOW_SECONDS: int = 60
"""How far back the rates and durations reach, in seconds."""


def _current_second() -> int:
    """
    The second of the monotonic clock which is running now.

    :returns: The whole seconds of time.monotonic.
    """
    return int(time.monotonic())


def _ms(value: Optional[float]) -> Optional[float]:
    """
    Convert a duration from seconds to rounded milliseconds.

    :param value: Duration in seconds, or `None`.
    :returns: Duration in milliseconds rounded to 3 decimals, or `None` if *value* is `None`.
    """
    return round(value * 1_000.0, 3) if value is not None else None


@dataclasses.dataclass(frozen=True, slots=True)
class Flow:
    """
    Where a data object comes from: the module which started its flow, when, and the modules it passed since.

    Travels along with the data object from module to module - never stored on the data object itself.
    """
    source_id: str
    """The id of the module which started the flow."""
    started: float
    """When the data object left that module, as time.monotonic."""
    visited: frozenset[str] = frozenset()
    """The ids of the modules the data object passed, so a module can tell that its links lead back into them."""


class Observer(Protocol):
    """
    Is told of every duration as it is measured (see `observer`).
    """

    def processed(self, module: "ModuleMetrics", seconds: float) -> None:
        """A module processed a data object in *seconds*."""

    def waited(self, module: "ModuleMetrics", seconds: float) -> None:
        """A data object waited *seconds* in the inbox of a module."""

    def end_to_end(self, source_id: str, output_id: str, seconds: float) -> None:
        """A data object took *seconds* from the module that started its flow to the one that ended it."""


observer: Optional[Observer] = None
"""Told of every duration as it is measured, if set. Must not raise, and must not block."""


current_flow: contextvars.ContextVar[Optional[Flow]] = contextvars.ContextVar("current_flow", default=None)
"""
The flow of the data object the current thread works on. Set by a module around processing a data object, so the
module hands it on with whatever it passes on. A context variable is copied along with every call onto an event loop,
so an async `_run` sees it as well.
"""


class _Ring:
    """
    One bucket per second for the current second and the `WINDOW_SECONDS` full seconds before it.

    The bucket of a second is at the index second % SIZE. Moving on to a later second clears the buckets of the seconds
    passed, at most SIZE of them. Not thread-safe on its own: its owner holds a lock around every call.
    """
    SIZE: int = WINDOW_SECONDS + 1
    """The number of buckets: the current second, which is still running, and the full seconds of the last minute."""

    __slots__ = ("_second",)

    def __init__(self) -> None:
        self._second: Optional[int] = None
        """The newest second the ring moved on to; `None` before the first call."""

    def _clear(self, index: int) -> None:
        """
        Empty one bucket.

        :param index: The index of the bucket.
        """
        raise NotImplementedError

    def _move_to(self, second: int) -> None:
        """
        Move the ring on to *second*, clearing the buckets of the seconds passed. An earlier second - a clock another
        thread read a bit before - leaves the ring where it is.

        :param second: The current second.
        """
        if self._second is None:
            self._second = second
            return
        if second <= self._second:
            return
        for passed in range(self._second + 1, min(second, self._second + self.SIZE) + 1):
            self._clear(passed % self.SIZE)
        self._second = second

    def _index(self, second: int) -> Optional[int]:
        """
        The index of the bucket of *second*.

        :param second: A second.
        :returns: The index, or `None` for a second the ring does not hold: later than the newest or older than the
            last minute.
        """
        if self._second is None or second > self._second or self._second - second >= self.SIZE:
            return None
        return second % self.SIZE


class _Counter(_Ring):
    """
    Counts events per second of the last minute, and all events ever.
    """
    __slots__ = ("_buckets", "total")

    def __init__(self) -> None:
        super().__init__()
        self._buckets: list[int] = [0] * self.SIZE
        """The number of events of each second."""
        self.total: int = 0
        """The number of events ever added."""

    def _clear(self, index: int) -> None:
        self._buckets[index] = 0

    def add(self, second: int, count: int = 1) -> None:
        """
        Count events. One older than the last minute only counts in the total.

        :param second: The second the events happened in.
        :param count: The number of events.
        """
        self.total += count
        if second != self._second:
            self._move_to(second)
            if self._second - second >= self.SIZE:
                return
        self._buckets[second % self.SIZE] += count

    def rate(self, window: int, second: int) -> float:
        """
        Events per second over the *window* full seconds before *second*.

        :param window: The number of full seconds, at most `WINDOW_SECONDS`.
        :param second: The current second, which is not over yet and so does not count.
        :returns: The rate. 0.0 for an empty window.
        """
        if window <= 0:
            return 0.0
        window = min(window, WINDOW_SECONDS)
        self._move_to(second)
        count = 0
        for past in range(second - window, second):
            index = self._index(past)
            if index is not None:
                count += self._buckets[index]
        return count / window


class _Durations(_Ring):
    """
    Keeps the sum, the number and the maximum of the durations of every second of the last minute.
    """
    __slots__ = ("_buckets",)

    def __init__(self) -> None:
        super().__init__()
        self._buckets: list[list[float]] = [[0.0, 0, 0.0] for _ in range(self.SIZE)]
        """The sum, the number and the maximum of the durations of each second."""

    def _clear(self, index: int) -> None:
        bucket = self._buckets[index]
        bucket[0], bucket[1], bucket[2] = 0.0, 0, 0.0

    def add(self, second: int, duration: float) -> None:
        """
        Add a duration. One older than the last minute is ignored.

        :param second: The second the duration was measured in.
        :param duration: The duration in seconds.
        """
        if second != self._second:
            self._move_to(second)
            if self._second - second >= self.SIZE:
                return
        bucket = self._buckets[second % self.SIZE]
        bucket[0] += duration
        bucket[1] += 1
        if duration > bucket[2]:
            bucket[2] = duration

    def summary(self, second: int) -> tuple[Optional[float], Optional[float], int]:
        """
        Mean, maximum and number of the durations of the last minute.

        :param second: The current second.
        :returns: (mean, maximum, number); mean and maximum are `None` without durations.
        """
        self._move_to(second)
        total, count, maximum = 0.0, 0, None
        for bucket_total, bucket_count, bucket_maximum in self._buckets:
            if bucket_count:
                total += bucket_total
                count += bucket_count
                if maximum is None or bucket_maximum > maximum:
                    maximum = bucket_maximum
        return (total / count if count else None), maximum, count


def _durations_ms(summary: tuple[Optional[float], Optional[float], int]) -> dict:
    """
    The durations of the last minute as reported.

    :param summary: The summary of `_Durations`.
    :returns: A dict with `mean` and `max` in milliseconds, and `sample_count`.
    """
    mean, maximum, count = summary
    return {"mean": _ms(mean), "max": _ms(maximum), "sample_count": count}


class ModuleMetrics:
    """
    All runtime metrics for a single module instance.
    Obtain via `metrics_registry.register()`.
    """

    def __init__(self,
                 module_id: str,
                 module_name: str,
                 inbox: Optional[Sized] = None,
                 ) -> None:
        """
        :param module_id: Unique module identifier (`configuration.id`).
        :param module_name: Human-readable name (`configuration.module_name`).
        :param inbox: The inbox of the module, if it has one, used to report its live depth in `snapshot()`.
        """
        self.module_id = module_id
        """Unique module identifier (`configuration.id`)."""
        self.module_name = module_name
        """Human-readable module name (`configuration.module_name`)."""
        self._inbox = inbox
        """The inbox of the module, if it has one; used only for live depth reporting."""

        self._lock = threading.Lock()
        """Guards every counter below. Recording takes it for a constant time, whatever the rate."""
        self._received = _Counter()
        """Data objects entering `run()`."""
        self._processed = _Counter()
        """Data objects that successfully completed `_run()`."""
        self._processing_time = _Durations()
        """Wall-clock time spent inside `_run()`, in seconds."""
        self._wait = _Durations()
        """The time data objects waited in the inbox of the module, in seconds."""
        self._errors: int = 0
        """Lifetime count of processing errors."""
        self._drops: int = 0
        """Lifetime count of data objects meant for this module, which were discarded before it could process them."""

    def record_received(self) -> None:
        """
        Call once per data object entering run(), before any queuing.

        :returns: None.
        """
        second = _current_second()
        with self._lock:
            self._received.add(second)

    def record_processed(self, seconds: float) -> None:
        """
        Call once per data object successfully completing _run(), with the time it took.

        :param seconds: Wall-clock duration in seconds of the _run() call. A negative one only counts the data object.
        :returns: None.
        """
        second = _current_second()
        with self._lock:
            self._processed.add(second)
            if seconds >= 0:
                self._processing_time.add(second, seconds)
        if seconds >= 0 and observer is not None:
            observer.processed(self, seconds)

    def record_wait(self, seconds: float) -> None:
        """
        Record how long one data object waited in the inbox of the module.

        :param seconds: Elapsed time in seconds between run() putting the data object into the inbox and a thread of
            the module taking it out.
        :returns: None.
        """
        if seconds >= 0:
            second = _current_second()
            with self._lock:
                self._wait.add(second, seconds)
            if observer is not None:
                observer.waited(self, seconds)

    def record_error(self) -> None:
        """
        Increment error counter (call from every processing except block).

        :returns: None.
        """
        with self._lock:
            self._errors += 1

    def record_drop(self, count: int = 1) -> None:
        """
        Increment drop counter. Call wherever data meant for this module is discarded before the module
        could process it: its inbox is full, a newer data object of the same sender replaced it in its
        latest-only inbox, or the module was stopped before it worked off its inbox.

        :param count: The number of discarded data objects. Defaults to 1.
        :returns: None.
        """
        if count > 0:
            with self._lock:
                self._drops += count

    def totals(self) -> dict:
        """
        The lifetime counters and the live queue depth, without the rates and durations `snapshot` computes.

        :returns: A dict with `received`, `processed`, `errors`, `dropped` and `queue_depth` (None for a module
            without an inbox).
        """
        with self._lock:
            totals = {"received": self._received.total, "processed": self._processed.total,
                      "errors": self._errors, "dropped": self._drops}
        totals["queue_depth"] = len(self._inbox) if self._inbox is not None else None
        return totals

    def processed_per_second(self, window: int) -> float:
        """
        Data objects processed per second over the last full seconds.

        :param window: The number of full seconds, at most `WINDOW_SECONDS`.
        :returns: The rate.
        """
        second = _current_second()
        with self._lock:
            return self._processed.rate(window, second)

    def snapshot(self) -> dict:
        """
        JSON-serializable snapshot of all current metrics (durations in ms).

        :returns: A dict with `module_id`, `module_name`, `throughput`,
            `processing_time_ms`, `queue_wait_ms`, `queue`, and `errors` keys.
        """
        second = _current_second()
        with self._lock:
            received = [self._received.rate(window, second) for window in (1, 10, WINDOW_SECONDS)]
            processed = [self._processed.rate(window, second) for window in (1, 10, WINDOW_SECONDS)]
            received_total, processed_total = self._received.total, self._processed.total
            processing_time = self._processing_time.summary(second)
            wait = self._wait.summary(second)
            errors, drops = self._errors, self._drops

        return {
            "module_id": self.module_id,
            "module_name": self.module_name,
            "throughput": {
                "received_per_sec_1s": round(received[0], 2),
                "received_per_sec_10s": round(received[1], 2),
                "received_per_sec_60s": round(received[2], 2),
                "received_total": received_total,
                "processed_per_sec_1s": round(processed[0], 2),
                "processed_per_sec_10s": round(processed[1], 2),
                "processed_per_sec_60s": round(processed[2], 2),
                "processed_total": processed_total,
            },
            # Mean and maximum of the last minute.
            "processing_time_ms": _durations_ms(processing_time),
            # How long data waited in the inbox of the module before a thread of the module took it.
            "queue_wait_ms": _durations_ms(wait),
            "queue": {
                # Live depth of the inbox of the module (None for a module without one).
                "current_depth": len(self._inbox) if self._inbox is not None else None,
            },
            "errors": {
                "error_total": errors,
                "drop_total": drops,
            },
        }


class MetricsRegistry:
    """
    Pipeline-level registry.

    Application-wide singleton that owns all `ModuleMetrics` instances and
    per-flow end-to-end latency trackers.

    Access via the module-level `metrics_registry` object.
    """

    _instance: Optional["MetricsRegistry"] = None
    """The single shared instance, created lazily on first `__new__()` call."""
    _class_lock = threading.Lock()
    """Guards creation of `_instance`."""

    def __new__(cls) -> "MetricsRegistry":
        """
        Return the shared `MetricsRegistry` instance, creating and
        initializing it on the first call.

        :returns: The application-wide `MetricsRegistry` singleton.
        """
        with cls._class_lock:
            if cls._instance is None:
                obj = super().__new__(cls)
                obj._modules: Dict[str, ModuleMetrics] = {}
                """Maps module_id to its `ModuleMetrics` instance."""
                obj._module_lock = threading.Lock()
                """Guards `_modules`."""
                obj._flows: Dict[str, _Durations] = {}
                """Maps the flow key (`<source_id>-><output_id>`) to its end-to-end latencies."""
                obj._flow_lock = threading.Lock()
                """Guards `_flows` and the latencies in it."""
                cls._instance = obj
        return cls._instance

    def register(
            self,
            module_id: str,
            module_name: str,
            inbox: Optional[Sized] = None,
    ) -> ModuleMetrics:
        """
        Returns the `ModuleMetrics` for *module_id*, creating it on first call.
        Thread-safe.

        A module which is re-created under the same id (e.g. after its configuration changed) keeps
        its counters, but `module_name` and `inbox` are taken over from the new instance - otherwise
        the queue depth would keep reporting the inbox of the discarded instance.

        :param module_id: Unique module identifier (`configuration.id`).
        :param module_name: Human-readable name (`configuration.module_name`).
        :param inbox: Pass the inbox of the module for live depth reporting.
        :returns: The `ModuleMetrics` instance for *module_id*.
        """
        with self._module_lock:
            metrics = self._modules.get(module_id)
            if metrics is None:
                metrics = self._modules[module_id] = ModuleMetrics(
                    module_id=module_id,
                    module_name=module_name,
                    inbox=inbox,
                )
            else:
                metrics.module_name = module_name
                metrics._inbox = inbox
            return metrics

    def get(self, module_id: str) -> Optional[ModuleMetrics]:
        """
        Returns the `ModuleMetrics` for *module_id* without creating it.
        Used to record metrics on behalf of another module, e.g. data dropped on a link to it.
        Thread-safe.

        :param module_id: Unique module identifier (`configuration.id`).
        :returns: The `ModuleMetrics` instance, or `None` if *module_id* is not registered.
        """
        with self._module_lock:
            return self._modules.get(module_id)

    def modules(self) -> list[ModuleMetrics]:
        """
        Every registered `ModuleMetrics`. Thread-safe.

        :returns: A list of them, a copy.
        """
        with self._module_lock:
            return list(self._modules.values())

    def reset(self) -> None:
        """
        Discards all per-module and per-flow metrics collected so far.
        Intended to be called when a configuration is (re)started, so metrics from a
        previous run do not linger alongside the newly started modules. Thread-safe.

        :returns: None.
        """
        with self._module_lock:
            self._modules.clear()
        with self._flow_lock:
            self._flows.clear()

    def record_end_to_end(self, source_id: str, output_id: str, seconds: float) -> None:
        """
        Record one end-to-end latency for the flow identified by the
        (*source_id*, *output_id*) pair — kept apart per source/sink combination.

        :param source_id: The configuration id of the originating module.
        :param output_id: The configuration id of the recording module at the end.
        :param seconds: Elapsed time in seconds between start and end of a flow.
        :returns: None.
        """
        if seconds < 0:
            return
        key = f"{source_id}->{output_id}"
        second = _current_second()
        with self._flow_lock:
            latencies = self._flows.get(key)
            if latencies is None:
                latencies = self._flows[key] = _Durations()
            latencies.add(second, seconds)
        if observer is not None:
            observer.end_to_end(source_id, output_id, seconds)

    def overall_performance(self) -> dict:
        """
        Overall performance KPI across all registered modules.

        For every module, the processed rate over the last 60 seconds is
        extrapolated to data objects per minute; min, max, and average are
        then taken across all modules. All values are `None` while no
        modules are registered, so downstream consumers don't need to
        special-case an empty pipeline.

        :returns: A flat dict with `processed_per_min_min`,
            `processed_per_min_max`, `processed_per_min_avg`, and the
            `module_count` the KPI was computed over.
        """
        with self._module_lock:
            modules = list(self._modules.values())

        rates = [m.processed_per_second(WINDOW_SECONDS) * 60.0 for m in modules]
        if not rates:
            return {
                "processed_per_min_min": None,
                "processed_per_min_max": None,
                "processed_per_min_avg": None,
                "module_count": 0,
            }
        return {
            "processed_per_min_min": round(min(rates), 2),
            "processed_per_min_max": round(max(rates), 2),
            "processed_per_min_avg": round(statistics.mean(rates), 2),
            "module_count": len(rates),
        }

    def snapshot(self) -> dict:
        """
        Full JSON-serializable snapshot of all per-module and per-flow metrics.

        Structure:

        {
          "modules": [ <ModuleMetrics.snapshot()>, ... ],
          "flows": {
            "<source_module_id>-><end_module_id>": {
              "end_to_end_latency_ms": {"mean": ..., "max": ..., "sample_count": ...}
            },
            ...
          }
        }

        :returns: A dict with a `modules` list and a `flows` dict, as described above.
        """
        # The modules are snapshot outside the registry lock: get() is called in the data path whenever data is
        # dropped, and each module takes its own lock.
        with self._module_lock:
            module_metrics = list(self._modules.values())
        modules = [m.snapshot() for m in module_metrics]

        second = _current_second()
        with self._flow_lock:
            flows = {key: {"end_to_end_latency_ms": _durations_ms(latencies.summary(second))}
                     for key, latencies in self._flows.items()}

        return {"modules": modules, "flows": flows}


metrics_registry = MetricsRegistry()
"""
The single application-wide metrics registry.

Read all metrics:

    import json, time
    while True:
        print(json.dumps(metrics_registry.snapshot(), indent=2))
        time.sleep(10)
"""
