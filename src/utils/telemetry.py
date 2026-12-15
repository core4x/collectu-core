"""
Export the health of this app - its metrics and its logs - with OpenTelemetry (OTLP over HTTP).

What is exported is the app's own health, never the data its pipeline processes: the throughput, processing time,
queue wait, errors and drops of every module (from `metrics.metrics_registry`), the end-to-end latency of every flow,
the number of running modules, and the log records of the app.

Where to
--------
Only to an endpoint the environment names - the app never decides on its own where its data goes:

1. The standard variables of OpenTelemetry: `OTEL_EXPORTER_OTLP_ENDPOINT`, or the one of a signal, e.g.
   `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`. The exporters resolve them themselves.
2. Otherwise `HTTP_OTEL_EXPORTER_OTLP_ENDPOINT`, which a Margo device injects into every workload to point it at the
   collector of the device. Like the standard variable it is the base address: `/v1/metrics` and `/v1/logs` are added.

Everything else - headers for authentication, certificates, timeouts, the export interval, `OTEL_SERVICE_NAME`,
`OTEL_RESOURCE_ATTRIBUTES` - is the standard variables of OpenTelemetry, which the SDK reads itself.
`OTEL_SDK_DISABLED=true` turns it off, `OTEL_METRICS_EXPORTER=none` or `OTEL_LOGS_EXPORTER=none` one signal.
Only HTTP is spoken: a Margo device has to offer it, and the gRPC exporter would add grpcio to the image.

When
----
The setting `OPENTELEMETRY`: `auto` (the default) exports once an endpoint is named, `1` as well but warns without
one, and `0` never exports. Independent of the api: a Core without the api is the one there is no other way to look
into.

How
---
`start` sets up a meter provider and a logger provider, `stop` flushes what they hold and shuts them down. Both
export in threads of their own, with bounded queues and timeouts: a collector that is down or slow costs records, never
time in the pipeline. OpenTelemetry is imported in `start` only, so without its packages the app runs as before.

The log records of every logger are exported, the app's own as well as its modules', from `start` on: it runs as soon
as the settings are loaded, since they name the endpoint. What was logged before - the version of Python, the
processing of the settings - is in the log file and on the console only.
"""
from typing import Any, Callable, Optional, TYPE_CHECKING
import logging
import os
import platform
import socket
import threading
import time
import traceback

# Internal imports.
import config
import data_layer
import metrics
import utils.hierarchy

if TYPE_CHECKING:
    from pipeline import Pipeline

logger = logging.getLogger(config.APP_NAME.lower() + '.' + __name__)
"""The logger instance."""

PREFIX: str = config.APP_NAME.lower()
"""The prefix of every metric, attribute and meter the app defines, e.g. 'collectu.module.processed'."""

SERVICE_NAME: str = PREFIX + "-core"
"""The service name the app exports as, unless OTEL_SERVICE_NAME names another."""

MARGO_ENDPOINT_VARIABLE: str = "HTTP_OTEL_EXPORTER_OTLP_ENDPOINT"
"""The variable a Margo device names the OTLP/HTTP endpoint of its collector with."""

DURATION_BUCKETS: tuple[float, ...] = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5,
                                       5.0, 10.0, 30.0)
"""
The bucket boundaries of the duration histograms, in seconds. The default boundaries of OpenTelemetry are meant for
milliseconds and would put every duration of a module into the first bucket.
"""

EXPORT_TIMEOUT_SECONDS: float = 10.0
"""How long one export may take at most, unless OTEL_EXPORTER_OTLP_TIMEOUT says otherwise."""

FLUSH_TIMEOUT_MILLIS: int = 5000
"""How long `stop` waits for the providers to export what they hold."""

LOG_QUEUE_SIZE: int = 2048
"""The most log records waiting for their export. More are dropped, so a collector that is down costs no memory."""

OWN_LOG_INTERVAL_SECONDS: int = 300
"""
How often a logger of OpenTelemetry itself may log: once in this time. A collector that is down makes every export
fail, every minute - and each failure would reach the log file, the console and the reports to the hub.
"""

_lock = threading.Lock()
"""Guards starting and stopping."""

_meter_provider: Any = None
"""The meter provider while metrics are exported."""

_logger_provider: Any = None
"""The logger provider while logs are exported."""

_log_handler: Optional[logging.Handler] = None
"""The handler giving the log records to the logger provider, while logs are exported."""

_previous_observer: Optional[metrics.Observer] = None
"""The observer of `metrics` before `start` replaced it, put back by `stop`."""

_own_log_handler: Optional[logging.Handler] = None
"""The handler passing on the log records of OpenTelemetry itself, throttled, while it exports."""

_pipeline: Optional["Pipeline"] = None
"""The pipeline of the app, once `watch` handed it over."""


def _on(variable: str) -> bool:
    """
    Whether a standard variable of OpenTelemetry turns something on.

    :param variable: The name of the environment variable.
    :returns: True for 'true', in any case.
    """
    return os.environ.get(variable, "").strip().lower() == "true"


def mode() -> str:
    """
    The setting OPENTELEMETRY.

    :returns: 'auto', '1' or '0'. Anything else is 'auto', with a warning.
    """
    value = os.environ.get("OPENTELEMETRY", "").strip().lower() or "auto"
    if value in ("auto", "1", "0"):
        return value
    if value in ("true", "yes", "on"):
        return "1"
    if value in ("false", "no", "off"):
        return "0"
    logger.warning("Unknown value '{0}' of OPENTELEMETRY, expected auto, 1 or 0. Using auto.".format(value))
    return "auto"


def endpoint(signal: str) -> tuple[bool, Optional[str]]:
    """
    Where a signal is exported to.

    :param signal: 'metrics' or 'logs'.
    :returns: Whether an endpoint is named at all, and the address to hand the exporter: None where the exporter
        resolves the standard variables itself.
    """
    if os.environ.get(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return True, None
    base = os.environ.get(MARGO_ENDPOINT_VARIABLE, "").strip()
    if base:
        path = f"/v1/{signal}"
        return True, base if base.rstrip("/").endswith(path) else base.rstrip("/") + path
    return False, None


def signals() -> list[str]:
    """
    The signals to export, as far as the standard variables of OpenTelemetry are concerned.

    :returns: 'metrics' and 'logs', less the ones whose exporter is 'none'.
    """
    return [signal for signal in ("metrics", "logs")
            if os.environ.get(f"OTEL_{signal.upper()}_EXPORTER", "otlp").strip().lower() != "none"]


def enabled() -> bool:
    """
    Whether the app exports anything: by its setting, the standard variables and the endpoints named.

    :returns: True to export.
    """
    setting = mode()
    if setting == "0" or _on("OTEL_SDK_DISABLED") or not signals():
        return False
    named = any(endpoint(signal)[0] for signal in signals())
    if not named and setting == "1":
        logger.warning("OPENTELEMETRY is 1, but no endpoint is named. Set OTEL_EXPORTER_OTLP_ENDPOINT, "
                       "e.g. to http://collector:4318.")
    return named


def _architecture() -> str:
    """
    :returns: The architecture of the machine, as OpenTelemetry names it (host.arch).
    """
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64", "armv7l": "arm32",
            "armv6l": "arm32", "i386": "x86", "i686": "x86", "x86": "x86"}.get(machine, machine)


def resource_attributes() -> dict[str, str]:
    """
    What the app is, attached to every metric and log record: its name, version and id, its machine, and where it sits
    in the plant (the ISA-95 levels that are set).

    :returns: The attributes.
    """
    attributes = {
        "service.name": SERVICE_NAME,
        "service.namespace": PREFIX,
        "service.version": str(data_layer.version),
        "service.instance.id": os.environ.get("APP_ID") or socket.gethostname(),
        "host.name": socket.gethostname(),
        "host.arch": _architecture(),
        "os.type": platform.system().lower(),
    }
    description = os.environ.get("APP_DESCRIPTION")
    if description:
        attributes[PREFIX + ".app.description"] = description
    for level, value in utils.hierarchy.levels().items():
        if value:
            attributes[PREFIX + ".hierarchy." + level.lower().replace(" ", "_")] = value
    return attributes


def module_attributes(module_id: str, module_name: str) -> dict[str, str]:
    """
    The attributes of a module.

    :param module_id: The id of the module.
    :param module_name: Its module name, e.g. 'inputs.opcua.client_1'.
    :returns: Its id, module name and kind (inputs, processors or outputs).
    """
    return {PREFIX + ".module.id": str(module_id), PREFIX + ".module.name": str(module_name),
            PREFIX + ".module.kind": str(module_name).split(".", 1)[0]}


class _Observer:
    """
    Records the durations of `metrics` into histograms, as they are measured.
    """

    def __init__(self, meter: Any):
        self._processing = meter.create_histogram(
            PREFIX + ".module.processing.duration", unit="s",
            description="How long a module took to process one data object.",
            explicit_bucket_boundaries_advisory=DURATION_BUCKETS)
        self._wait = meter.create_histogram(
            PREFIX + ".module.queue.wait.duration", unit="s",
            description="How long a data object waited in the inbox of a module.",
            explicit_bucket_boundaries_advisory=DURATION_BUCKETS)
        self._flow = meter.create_histogram(
            PREFIX + ".flow.duration", unit="s",
            description="How long a data object took from the module that started its flow to the one that ended it.",
            explicit_bucket_boundaries_advisory=DURATION_BUCKETS)

    def processed(self, module: metrics.ModuleMetrics, seconds: float) -> None:
        self._processing.record(seconds, module_attributes(module.module_id, module.module_name))

    def waited(self, module: metrics.ModuleMetrics, seconds: float) -> None:
        self._wait.record(seconds, module_attributes(module.module_id, module.module_name))

    def end_to_end(self, source_id: str, output_id: str, seconds: float) -> None:
        self._flow.record(seconds, {PREFIX + ".flow.source.id": str(source_id),
                                    PREFIX + ".flow.end.id": str(output_id)})


class _ThrottledOwnLogs(logging.Handler):
    """
    Passes the log records of OpenTelemetry itself on to the handlers of the app, one per logger in
    `OWN_LOG_INTERVAL_SECONDS`. The next one that is passed on tells how many were left out.

    Sits on the logger 'opentelemetry', which does not propagate meanwhile.
    """

    def __init__(self, interval: float):
        super().__init__(level=logging.INFO)
        self._interval = interval
        self._last: dict[str, float] = {}
        self._left_out: dict[str, int] = {}

    def emit(self, record: logging.LogRecord) -> None:
        now = time.monotonic()
        last = self._last.get(record.name)
        if last is not None and now - last < self._interval:
            self._left_out[record.name] = self._left_out.get(record.name, 0) + 1
            return
        self._last[record.name] = now
        left_out = self._left_out.pop(record.name, 0)
        if left_out:
            try:
                message = record.getMessage()
            except Exception:
                message = str(record.msg)
            record.msg = "{0} ({1} more of these were not logged.)".format(message, left_out)
            record.args = None
        logging.getLogger().callHandlers(record)


def _module_callback(value: Callable[[dict], Optional[int]]) -> Callable:
    """
    A callback of an observable instrument reporting one value of every module.

    :param value: Takes the totals of a module (`ModuleMetrics.totals`) and returns its value, None for none.
    :returns: The callback.
    """
    from opentelemetry.metrics import Observation

    def callback(_options):
        observations = []
        for module in metrics.metrics_registry.modules():
            observed = value(module.totals())
            if observed is not None:
                observations.append(Observation(observed, module_attributes(module.module_id, module.module_name)))
        return observations

    return callback


def _create_instruments(meter: Any) -> None:
    """
    Create the observable instruments, which read the metrics of the app whenever they are exported.

    :param meter: The meter.
    """
    from opentelemetry.metrics import Observation

    for name, key, description in (
            (PREFIX + ".module.received", "received", "Data objects a module received."),
            (PREFIX + ".module.processed", "processed", "Data objects a module processed."),
            (PREFIX + ".module.errors", "errors", "Data objects a module failed to process."),
            (PREFIX + ".module.dropped", "dropped",
             "Data objects meant for a module, discarded before it processed them.")):
        meter.create_observable_counter(name, callbacks=[_module_callback(lambda totals, key=key: totals[key])],
                                        unit="{data_object}", description=description)

    meter.create_observable_gauge(PREFIX + ".module.queue.depth",
                                  callbacks=[_module_callback(lambda totals: totals["queue_depth"])],
                                  unit="{data_object}", description="Data objects waiting in the inbox of a module.")

    def pipeline_modules(_options):
        pipeline = _pipeline
        return [] if pipeline is None else [Observation(len(pipeline.modules))]

    meter.create_observable_gauge(PREFIX + ".pipeline.modules", callbacks=[pipeline_modules], unit="{module}",
                                  description="The modules the pipeline runs.")


class _OtelLogHandler(logging.Handler):
    """
    Gives the log records of the app to the logger provider.

    The records of OpenTelemetry itself, and every record logged on one of its export threads (e.g. by urllib3 while
    an export fails), are left out: a failing export would otherwise log its failure, export it, fail again and so on.
    """

    def __init__(self, provider: Any, level: int):
        super().__init__(level=level)
        from opentelemetry.logs import SeverityNumber
        self._severity = {logging.DEBUG: SeverityNumber.DEBUG, logging.INFO: SeverityNumber.INFO,
                          logging.WARNING: SeverityNumber.WARN, logging.ERROR: SeverityNumber.ERROR,
                          logging.CRITICAL: SeverityNumber.FATAL}
        self._unspecified = SeverityNumber.UNSPECIFIED
        self._provider = provider
        self._loggers: dict[str, Any] = {}
        self._app_prefix = PREFIX + "."

    def _severity_of(self, levelno: int):
        if levelno in self._severity:
            return self._severity[levelno]
        lower = [level for level in self._severity if level <= levelno]
        return self._severity[max(lower)] if lower else self._unspecified

    def _attributes(self, record: logging.LogRecord) -> dict[str, Any]:
        """
        :param record: The log record.
        :returns: Where it was logged, and the module it belongs to if a module logged it.
        """
        attributes: dict[str, Any] = {
            "code.file.path": record.pathname,
            "code.function.name": record.funcName,
            "code.line.number": record.lineno,
            "thread.name": record.threadName,
            "logger.name": record.name,
        }
        if record.name.startswith(self._app_prefix):
            # A module logs as '<app>.<module name>.<id>', e.g. 'collectu.inputs.opcua.client_1.my_id'.
            parts = record.name[len(self._app_prefix):].split(".")
            if len(parts) >= 3 and parts[0] in ("inputs", "processors", "outputs"):
                attributes.update(module_attributes(parts[-1], ".".join(parts[:-1])))
        return attributes

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("opentelemetry") or (record.threadName or "").startswith("Otel"):
            return
        try:
            try:
                body = record.getMessage()
            except Exception:
                body = str(record.msg)
            exception = None
            exc_info = record.exc_info or getattr(record, "_exc_info_hidden", None)
            if exc_info and exc_info[1] is not None:
                exception = exc_info[1]
            attributes = self._attributes(record)
            if exception is not None:
                attributes["exception.type"] = type(exception).__name__
                attributes["exception.message"] = str(exception)
                if config.EXC_INFO:
                    attributes["exception.stacktrace"] = "".join(traceback.format_exception(*exc_info))
            otel_logger = self._loggers.get(record.name)
            if otel_logger is None:
                otel_logger = self._loggers[record.name] = self._provider.get_logger(record.name)
            otel_logger.emit(timestamp=int(record.created * 1e9), severity_number=self._severity_of(record.levelno),
                             severity_text=record.levelname, body=body, attributes=attributes)
        except Exception:
            # Never let the export of a log record break the logging of the app.
            pass


def _log_level() -> int:
    """
    The setting OPENTELEMETRY_LOG_LEVEL.

    :returns: The level from which on log records are exported, INFO unless it names another.
    """
    name = os.environ.get("OPENTELEMETRY_LOG_LEVEL", "").strip().upper() or "INFO"
    level = logging.getLevelName(name)
    if isinstance(level, int):
        return level
    logger.warning("Unknown value '{0}' of OPENTELEMETRY_LOG_LEVEL. Using INFO.".format(name))
    return logging.INFO


def _timeout() -> Optional[float]:
    """
    :returns: The timeout of an export, unless the standard variables name one: then the exporter reads them itself.
    """
    if os.environ.get("OTEL_EXPORTER_OTLP_TIMEOUT"):
        return None
    return EXPORT_TIMEOUT_SECONDS


def start() -> bool:
    """
    Start exporting, if the settings and the environment say so. Calling it again while it exports does nothing.

    Runs as soon as the settings are loaded, before the modules are: their logs are exported too. The pipeline does
    not exist yet, `watch` hands it over.

    :returns: True if it exports now.
    """
    with _lock:
        return _start()


def watch(pipeline: "Pipeline") -> None:
    """
    Export the number of modules the pipeline runs.

    :param pipeline: The pipeline of the app.
    """
    global _pipeline
    _pipeline = pipeline


def _start() -> bool:
    """
    See `start`. Holds no lock: the caller does.
    """
    global _meter_provider, _logger_provider, _log_handler, _previous_observer, _own_log_handler
    if _meter_provider is not None or _logger_provider is not None:
        return True
    if not enabled():
        return False
    try:
        from opentelemetry.sdk.resources import OTELResourceDetector, Resource
    except ImportError as e:
        logger.warning("Could not export with OpenTelemetry, its packages are not installed ({0}). "
                       "Install them with the requirements.txt of the app.".format(str(e)))
        return False

    protocol = os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL", "").strip().lower()
    if protocol and protocol != "http/protobuf":
        logger.info("OTEL_EXPORTER_OTLP_PROTOCOL asks for '{0}', but {1} exports with http/protobuf only."
                    .format(protocol, config.APP_NAME))

    try:
        # What the standard variables say about the app (OTEL_SERVICE_NAME, OTEL_RESOURCE_ATTRIBUTES) wins.
        resource = Resource.create(resource_attributes()).merge(OTELResourceDetector().detect())
        exported = []
        wanted = signals()

        if "metrics" in wanted and endpoint("metrics")[0]:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

            reader = PeriodicExportingMetricReader(
                OTLPMetricExporter(endpoint=endpoint("metrics")[1], timeout=_timeout()))
            _meter_provider = MeterProvider(resource=resource, metric_readers=[reader], shutdown_on_exit=False)
            meter = _meter_provider.get_meter(PREFIX, str(data_layer.version))
            _create_instruments(meter)
            _previous_observer = metrics.observer
            metrics.observer = _Observer(meter)
            exported.append("metrics")

        if "logs" in wanted and endpoint("logs")[0]:
            from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
            from opentelemetry.sdk.logs import LoggerProvider
            from opentelemetry.sdk.logs.export import BatchLogRecordProcessor

            _logger_provider = LoggerProvider(resource=resource, shutdown_on_exit=False)
            _logger_provider.add_log_record_processor(BatchLogRecordProcessor(
                OTLPLogExporter(endpoint=endpoint("logs")[1], timeout=_timeout()), max_queue_size=LOG_QUEUE_SIZE))
            _log_handler = _OtelLogHandler(_logger_provider, _log_level())
            logging.getLogger().addHandler(_log_handler)
            exported.append("logs")

        _own_log_handler = _ThrottledOwnLogs(OWN_LOG_INTERVAL_SECONDS)
        own = logging.getLogger("opentelemetry")
        own.addHandler(_own_log_handler)
        own.propagate = False
    except Exception as e:
        logger.error("Could not start the export with OpenTelemetry: {0}".format(str(e)), exc_info=config.EXC_INFO)
        _stop()
        return False

    if not exported:
        return False
    logger.info("Exporting {0} with OpenTelemetry to {1}.".format(
        " and ".join(exported), ", ".join(sorted({endpoint(signal)[1] or "the OTEL_EXPORTER_OTLP endpoint"
                                                  for signal in exported}))))
    return True


def _stop() -> None:
    """
    Flush and shut down whatever was started. Holds no lock: the caller does.
    """
    global _meter_provider, _logger_provider, _log_handler, _previous_observer, _own_log_handler
    if _log_handler is not None:
        logging.getLogger().removeHandler(_log_handler)
        _log_handler = None
    if _meter_provider is not None:
        metrics.observer = _previous_observer
        _previous_observer = None
    for provider in (_meter_provider, _logger_provider):
        if provider is None:
            continue
        try:
            provider.force_flush(FLUSH_TIMEOUT_MILLIS)
        except Exception:
            pass
        try:
            provider.shutdown()
        except Exception:
            pass
    _meter_provider = None
    _logger_provider = None
    if _own_log_handler is not None:
        own = logging.getLogger("opentelemetry")
        own.removeHandler(_own_log_handler)
        own.propagate = True
        _own_log_handler = None


def stop() -> None:
    """
    Export what is still held, and stop exporting. Called when the app exits or restarts itself; does nothing if
    nothing is exported.
    """
    with _lock:
        _stop()


def running() -> bool:
    """
    :returns: Whether the app exports with OpenTelemetry now.
    """
    return _meter_provider is not None or _logger_provider is not None
