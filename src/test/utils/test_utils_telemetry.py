"""
The export of the metrics and logs of the app with OpenTelemetry (utils/telemetry.py).
"""
import http.server
import logging
import os
import sys
import threading
import unittest
from unittest import mock

# Internal imports.
import data_layer
import metrics
from metrics import metrics_registry
import utils.telemetry as telemetry
from test.helpers import GlobalStateTestCase

try:
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    OPENTELEMETRY = True
except ImportError:
    OPENTELEMETRY = False

_OTEL_VARIABLES = ("OPENTELEMETRY", "OPENTELEMETRY_LOG_LEVEL", "OTEL_SDK_DISABLED", "OTEL_EXPORTER_OTLP_ENDPOINT",
                   "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
                   "OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_EXPORTER_OTLP_TIMEOUT", "OTEL_METRICS_EXPORTER",
                   "OTEL_LOGS_EXPORTER", "OTEL_SERVICE_NAME", "OTEL_RESOURCE_ATTRIBUTES",
                   telemetry.MARGO_ENDPOINT_VARIABLE)


class TelemetryTestCase(GlobalStateTestCase):
    """
    Starts every test without any variable of OpenTelemetry, and stops the export after it.
    """

    def setUp(self):
        super().setUp()
        for variable in _OTEL_VARIABLES:
            os.environ.pop(variable, None)
        self.addCleanup(telemetry.stop)
        self.addCleanup(setattr, metrics, "observer", metrics.observer)
        self.addCleanup(setattr, telemetry, "_pipeline", telemetry._pipeline)


class TestWhetherAndWhereTo(TelemetryTestCase):
    """
    Exports only to an endpoint the environment names, and not at all if told so.
    """

    def test_auto_exports_only_once_an_endpoint_is_named(self):
        self.assertFalse(telemetry.enabled())
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector:4318"
        self.assertTrue(telemetry.enabled())

    def test_the_endpoint_of_a_margo_device_counts(self):
        os.environ[telemetry.MARGO_ENDPOINT_VARIABLE] = "http://collector:4318"
        self.assertTrue(telemetry.enabled())

    def test_0_never_exports(self):
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector:4318"
        os.environ["OPENTELEMETRY"] = "0"
        self.assertFalse(telemetry.enabled())

    def test_1_without_an_endpoint_warns(self):
        os.environ["OPENTELEMETRY"] = "1"
        with self.assertLogs(telemetry.logger, logging.WARNING):
            self.assertFalse(telemetry.enabled())

    def test_an_unknown_setting_is_auto(self):
        os.environ["OPENTELEMETRY"] = "sometimes"
        with self.assertLogs(telemetry.logger, logging.WARNING):
            self.assertEqual(telemetry.mode(), "auto")
        os.environ["OPENTELEMETRY"] = "True"
        self.assertEqual(telemetry.mode(), "1")

    def test_the_standard_variables_turn_it_off(self):
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector:4318"
        os.environ["OTEL_SDK_DISABLED"] = "true"
        self.assertFalse(telemetry.enabled())
        del os.environ["OTEL_SDK_DISABLED"]
        os.environ["OTEL_METRICS_EXPORTER"] = "none"
        self.assertEqual(telemetry.signals(), ["logs"])
        os.environ["OTEL_LOGS_EXPORTER"] = "none"
        self.assertFalse(telemetry.enabled())

    def test_the_standard_variable_is_left_to_the_exporter(self):
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector:4318"
        os.environ[telemetry.MARGO_ENDPOINT_VARIABLE] = "http://device:4318"
        self.assertEqual(telemetry.endpoint("metrics"), (True, None))

    def test_a_signal_of_its_own_counts(self):
        os.environ["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = "http://collector:4318/v1/logs"
        self.assertEqual(telemetry.endpoint("logs"), (True, None))
        self.assertEqual(telemetry.endpoint("metrics"), (False, None))

    def test_the_margo_endpoint_is_a_base_address(self):
        os.environ[telemetry.MARGO_ENDPOINT_VARIABLE] = "http://device:4318/"
        self.assertEqual(telemetry.endpoint("metrics"), (True, "http://device:4318/v1/metrics"))
        self.assertEqual(telemetry.endpoint("logs"), (True, "http://device:4318/v1/logs"))
        os.environ[telemetry.MARGO_ENDPOINT_VARIABLE] = "http://device:4318/v1/logs"
        self.assertEqual(telemetry.endpoint("logs"), (True, "http://device:4318/v1/logs"))

    def test_nothing_starts_without_an_endpoint(self):
        self.assertFalse(telemetry.start())
        self.assertFalse(telemetry.running())
        self.assertIsNone(metrics.observer)

    def test_without_its_packages_the_app_runs_on(self):
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector:4318"
        with mock.patch.dict(sys.modules, {"opentelemetry.sdk.resources": None}):
            with self.assertLogs(telemetry.logger, logging.WARNING) as logs:
                self.assertFalse(telemetry.start())
        self.assertIn("not installed", logs.output[0])
        self.assertFalse(telemetry.running())


class TestResource(TelemetryTestCase):
    """
    Tells what the app is and where it sits in the plant.
    """

    def test_name_version_id_and_hierarchy(self):
        data_layer.version = "v1.2.3"
        os.environ.update({"APP_ID": "app-1", "APP_DESCRIPTION": "press-2", "ENTERPRISE": "acme", "SITE": "plant-a",
                           "AREA": "", "WORK_UNIT": "press"})
        attributes = telemetry.resource_attributes()
        self.assertEqual(attributes["service.name"], "collectu-core")
        self.assertEqual(attributes["service.version"], "v1.2.3")
        self.assertEqual(attributes["service.instance.id"], "app-1")
        self.assertEqual(attributes["collectu.app.description"], "press-2")
        self.assertEqual(attributes["collectu.hierarchy.enterprise"], "acme")
        self.assertEqual(attributes["collectu.hierarchy.site"], "plant-a")
        self.assertEqual(attributes["collectu.hierarchy.work_unit"], "press")
        self.assertEqual(attributes["collectu.hierarchy.control_module"], "press-2")
        self.assertNotIn("collectu.hierarchy.area", attributes, "A level not set is left out.")

    def test_module_attributes(self):
        self.assertEqual(telemetry.module_attributes("my_id", "inputs.opcua.client_1"),
                         {"collectu.module.id": "my_id", "collectu.module.name": "inputs.opcua.client_1",
                          "collectu.module.kind": "inputs"})


@unittest.skipUnless(OPENTELEMETRY, "OpenTelemetry is not installed.")
class TestMetrics(TelemetryTestCase):
    """
    Reads the metrics of the modules and records their durations.
    """

    def setUp(self):
        super().setUp()
        self.reader = InMemoryMetricReader()
        self.provider = MeterProvider(metric_readers=[self.reader])
        self.addCleanup(self.provider.shutdown)
        self.meter = self.provider.get_meter("test")

    def _points(self) -> dict[str, list]:
        points: dict[str, list] = {}
        data = self.reader.get_metrics_data()
        for resource_metrics in (data.resource_metrics if data is not None else []):
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    points.setdefault(metric.name, []).extend(metric.data.data_points)
        return points

    def test_the_counters_and_the_queue_depth_of_every_module(self):
        telemetry._create_instruments(self.meter)
        self.assertNotIn("collectu.pipeline.modules", self._points(), "Nothing to count before the pipeline exists.")
        telemetry.watch(mock.Mock(modules={"a": object(), "b": object()}))
        module = metrics_registry.register("my_id", "processors.math.multiply", inbox=[1, 2, 3])
        for _ in range(4):
            module.record_received()
        module.record_processed(0.01)
        module.record_error()
        module.record_drop(2)
        metrics_registry.register("other", "inputs.random.source")

        points = self._points()

        def value(name, module_id="my_id"):
            for point in points[name]:
                if point.attributes.get("collectu.module.id") == module_id:
                    return point.value
            return None

        self.assertEqual(value("collectu.module.received"), 4)
        self.assertEqual(value("collectu.module.processed"), 1)
        self.assertEqual(value("collectu.module.errors"), 1)
        self.assertEqual(value("collectu.module.dropped"), 2)
        self.assertEqual(value("collectu.module.queue.depth"), 3)
        self.assertIsNone(value("collectu.module.queue.depth", "other"), "A module without an inbox has no depth.")
        self.assertEqual(value("collectu.module.received", "other"), 0)
        self.assertEqual(points["collectu.pipeline.modules"][0].value, 2)
        attributes = points["collectu.module.received"][0].attributes
        self.assertEqual(set(attributes), {"collectu.module.id", "collectu.module.name", "collectu.module.kind"})

    def test_the_durations_are_recorded_into_histograms(self):
        metrics.observer = telemetry._Observer(self.meter)
        module = metrics_registry.register("my_id", "processors.math.multiply")
        module.record_processed(0.004)
        module.record_processed(0.2)
        module.record_processed(-1)
        module.record_wait(0.5)
        metrics_registry.record_end_to_end("source", "my_id", 0.03)

        points = self._points()
        processing = points["collectu.module.processing.duration"][0]
        self.assertEqual(processing.count, 2, "A negative duration only counts the data object.")
        self.assertAlmostEqual(processing.sum, 0.204)
        self.assertEqual(processing.explicit_bounds, telemetry.DURATION_BUCKETS)
        self.assertEqual(processing.attributes["collectu.module.kind"], "processors")
        self.assertEqual(points["collectu.module.queue.wait.duration"][0].count, 1)
        flow = points["collectu.flow.duration"][0]
        self.assertEqual(flow.attributes, {"collectu.flow.source.id": "source", "collectu.flow.end.id": "my_id"})

    def test_without_observer_nothing_is_recorded_elsewhere(self):
        metrics.observer = None
        module = metrics_registry.register("my_id", "processors.math.multiply")
        module.record_processed(0.1)
        module.record_wait(0.1)
        metrics_registry.record_end_to_end("source", "my_id", 0.1)
        self.assertEqual(module.totals()["processed"], 1)


@unittest.skipUnless(OPENTELEMETRY, "OpenTelemetry is not installed.")
class TestLogs(TelemetryTestCase):
    """
    Gives the log records of the app to OpenTelemetry, but none of its own.
    """

    def setUp(self):
        super().setUp()
        self.exporter = InMemoryLogRecordExporter()
        self.provider = LoggerProvider()
        self.provider.add_log_record_processor(SimpleLogRecordProcessor(self.exporter))
        self.addCleanup(self.provider.shutdown)
        self.handler = telemetry._OtelLogHandler(self.provider, logging.INFO)
        self.logger = logging.getLogger("collectu.inputs.opcua.client_1.my_id")
        self.logger.addHandler(self.handler)
        self.addCleanup(self.logger.removeHandler, self.handler)

    def _records(self):
        return [log.log_record for log in self.exporter.get_finished_logs()]

    def test_a_module_record_carries_the_module(self):
        self.logger.warning("Could not connect to %s.", "opc.tcp://plc:4840")
        record, = self._records()
        self.assertEqual(record.body, "Could not connect to opc.tcp://plc:4840.")
        self.assertEqual(record.severity_text, "WARNING")
        self.assertEqual(record.attributes["collectu.module.id"], "my_id")
        self.assertEqual(record.attributes["collectu.module.name"], "inputs.opcua.client_1")
        self.assertEqual(record.attributes["collectu.module.kind"], "inputs")

    def test_below_the_level_nothing_is_exported(self):
        self.logger.debug("Details.")
        self.assertEqual(self._records(), [])

    def test_an_exception_is_named_and_its_stacktrace_only_with_exc_info(self):
        for exc_info in (False, True):
            with self.subTest(exc_info=exc_info), mock.patch("config.EXC_INFO", exc_info):
                self.exporter.clear()
                try:
                    raise ValueError("bad value")
                except ValueError:
                    self.logger.error("Failed.", exc_info=True)
                record, = self._records()
                self.assertEqual(record.attributes["exception.type"], "ValueError")
                self.assertEqual(record.attributes["exception.message"], "bad value")
                self.assertEqual("exception.stacktrace" in record.attributes, exc_info)

    def test_its_own_records_are_left_out(self):
        own = logging.getLogger("opentelemetry.exporter.test")
        own.addHandler(self.handler)
        self.addCleanup(own.removeHandler, self.handler)
        own.error("Failed to export.")

        def on_export_thread():
            self.logger.error("Retrying.")

        thread = threading.Thread(target=on_export_thread, name="OtelBatchLogRecordProcessor")
        thread.start()
        thread.join()
        self.assertEqual(self._records(), [])


class TestOwnLogs(TelemetryTestCase):
    """
    Passes on the records of OpenTelemetry itself, but only one per logger in a while.
    """

    def test_one_per_logger_in_a_while(self):
        clock = [1000.0]
        handler = telemetry._ThrottledOwnLogs(interval=300)
        passed = []
        with mock.patch.object(telemetry.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(logging.getLogger(), "callHandlers", passed.append):
            def log(name, message):
                handler.handle(logging.LogRecord(name, logging.ERROR, __file__, 1, message, None, None))

            log("opentelemetry.exporter", "Failed to export, %s." % "connection refused")
            log("opentelemetry.exporter", "Failed again.")
            log("opentelemetry.sdk", "Something else.")
            clock[0] += 299
            log("opentelemetry.exporter", "Failed again.")
            clock[0] += 2
            log("opentelemetry.exporter", "Failed once more.")

        self.assertEqual([record.getMessage() for record in passed],
                         ["Failed to export, connection refused.", "Something else.",
                          "Failed once more. (2 more of these were not logged.)"])


class _Collector(http.server.BaseHTTPRequestHandler):
    """
    Stands in for an OpenTelemetry collector: keeps the path and body of every request.
    """
    received: list[tuple[str, bytes]] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Collector.received.append((self.path, body))
        self.send_response(200)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@unittest.skipUnless(OPENTELEMETRY, "OpenTelemetry is not installed.")
class TestExport(TelemetryTestCase):
    """
    Exports to the collector of a Margo device, and flushes when it stops.
    """

    def setUp(self):
        super().setUp()
        _Collector.received = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Collector)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        os.environ[telemetry.MARGO_ENDPOINT_VARIABLE] = "http://127.0.0.1:{0}".format(self.server.server_port)

    def test_metrics_and_logs_reach_the_collector(self):
        os.environ["APP_ID"] = "app-1"
        metrics_registry.register("my_id", "outputs.mqtt.publisher").record_processed(0.02)
        self.assertTrue(telemetry.start())
        telemetry.watch(mock.Mock(modules={"my_id": object()}))
        self.assertTrue(telemetry.running())
        self.assertTrue(telemetry.start(), "Starting again does nothing.")
        metrics_registry.get("my_id").record_processed(0.03)
        logging.getLogger("collectu.outputs.mqtt.publisher.my_id").warning("Broker is gone.")
        self.assertFalse(logging.getLogger("opentelemetry").propagate)
        telemetry.stop()
        self.assertFalse(telemetry.running())
        self.assertIsNone(metrics.observer)
        self.assertTrue(logging.getLogger("opentelemetry").propagate)
        self.assertEqual(logging.getLogger("opentelemetry").handlers, [])

        paths = [path for path, _ in _Collector.received]
        self.assertIn("/v1/metrics", paths)
        self.assertIn("/v1/logs", paths)

        names = set()
        for path, body in _Collector.received:
            if path == "/v1/metrics":
                request = ExportMetricsServiceRequest.FromString(body)
                for resource_metrics in request.resource_metrics:
                    resource = {a.key: a.value.string_value for a in resource_metrics.resource.attributes}
                    self.assertEqual(resource["service.instance.id"], "app-1")
                    for scope_metrics in resource_metrics.scope_metrics:
                        names.update(metric.name for metric in scope_metrics.metrics)
        self.assertLessEqual({"collectu.module.processed", "collectu.module.processing.duration",
                              "collectu.pipeline.modules"}, names)

        self.assertIn("Broker is gone.", self._log_bodies())

    def test_logs_only(self):
        os.environ["OTEL_METRICS_EXPORTER"] = "none"
        self.assertTrue(telemetry.start())
        self.assertIsNone(metrics.observer)
        logging.getLogger("collectu.test").warning("Only a log.")
        telemetry.stop()
        self.assertEqual({path for path, _ in _Collector.received}, {"/v1/logs"})

    def _log_bodies(self) -> list[str]:
        bodies = []
        for path, body in _Collector.received:
            if path == "/v1/logs":
                for resource_logs in ExportLogsServiceRequest.FromString(body).resource_logs:
                    for scope_logs in resource_logs.scope_logs:
                        bodies.extend(record.body.string_value for record in scope_logs.log_records)
        return bodies


if __name__ == '__main__':
    unittest.main()
