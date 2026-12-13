"""
A mothership's view of its peers: the report each one sent last, and the tasks waiting for it.
"""
import copy
import json
import os
import unittest

# Internal imports.
import data_layer
from test.helpers import JSONSCHEMA_AVAILABLE, GlobalStateTestCase, assert_matches_its_schema

# Third party imports.
from pydantic_core import to_jsonable_python

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "routers", "auth.py")):
        raise ImportError("The interface submodule is not checked out.")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from interface.api_v1.routers.v1 import api_router
    from interface.api_v1.routers.v1.app import ReportBase

    api_available = True
except ImportError:
    # `interface` is a submodule, which CI does not check out, and FastAPI is among the submodule's requirements
    # rather than this repository's.
    api_available = False

REPORT: dict = {
    "app_id": "peer-1", "status": "running", "description": "Line 1", "version": "2.3.1",
    "allowed_commands": ["restart", "load"], "hostname": "edge-1", "cpu_count": 4,
    "configuration": [{"id": "source", "module_name": "inputs.test.source_1.variable"}],
    "latest_logs": [{"level": "INFO", "message": "Started.", "module": "pipeline", "name": "pipeline",
                     "time": "2026-12-13T10:00:00+00:00"}],
    "installed_packages": [{"name": "requests", "version": "2.32.3", "license_expression": "Apache-2.0"},
                           {"name": "six", "version": "1.17.0"}]}
"""A report as a Core sends it (utils.mothership_interface._get_report_data): each log with its five fields as
strings, and the license fields of a package only where its metadata has them."""


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class MothershipApiTestCase(GlobalStateTestCase):
    """
    The api of a mothership without authentication.
    """

    def setUp(self):
        super().setUp()
        os.environ["API_AUTHENTICATION"] = "0"
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.state.pipeline = self.pipeline
        self.client = TestClient(app, base_url="https://testserver")

    def report(self, **changes) -> dict:
        """
        Send REPORT, with the changes, as peer-1 - and read it back.
        """
        response = self.client.post("/api/v1/app", json={**REPORT, **changes})
        self.assertEqual(204, response.status_code, response.text)
        served = self.client.get("/api/v1/app/app_id/peer-1")
        self.assertEqual(200, served.status_code, served.text)
        return served.json()


class TestReport(MothershipApiTestCase):
    def test_the_report_is_typed(self):
        schemas = self.client.app.openapi()["components"]["schemas"]
        report = schemas["Report"]["properties"]
        self.assertEqual("#/components/schemas/ReportedLog", report["latest_logs"]["items"]["$ref"])
        self.assertIn("#/components/schemas/ReportedPackage", json.dumps(report["installed_packages"]))
        # What a peer sends stays untyped: no report accepted today is refused.
        self.assertEqual({"additionalProperties": True, "type": "object"},
                         schemas["ReportCreate"]["properties"]["latest_logs"]["items"])

    def test_a_report_answers_what_it_did_before(self):
        """
        Key for key what was stored, as Report(**stored.__dict__) served it.
        """
        served = self.report()
        stored = to_jsonable_python(vars(data_layer.mothership_data["peer-1"]))
        self.assertEqual(stored, served)
        # The order Report(**stored.__dict__) served: the fields of ReportBase, then the collections and the times.
        order = list(ReportBase.model_fields) + ["configuration", "latest_logs", "installed_packages", "created_at",
                                                 "updated_at"]
        self.assertEqual(order, list(served))
        self.assertEqual(json.dumps({key: stored[key] for key in order}), json.dumps(served))

    def test_the_report_serves_the_logs_as_the_log_route_does(self):
        served = self.report()
        self.assertEqual(self.client.get("/api/v1/app/app_id/peer-1/logs").json(), served["latest_logs"])

    def test_a_malformed_report_is_accepted_and_served(self):
        """
        A peer of another version may send a log without some of its fields, or a package with a field of the wrong
        type or one this app does not know. The report is stored as before, and served.
        """
        served = self.report(
            latest_logs=[{"level": "ERROR", "message": "Lost.", "time": "2026-12-13T10:00:01+00:00", "thread": 3}],
            installed_packages=[{"name": "odd", "version": 3, "license": {"text": "MIT"},
                                 "homepage": "https://example.com"}])
        self.assertEqual([{"level": "ERROR", "message": "Lost.", "module": "", "name": "",
                           "time": "2026-12-13T10:00:01+00:00"}], served["latest_logs"])
        self.assertEqual([{"name": "odd", "version": "3", "homepage": "https://example.com"}],
                         served["installed_packages"])

    @unittest.skipUnless(JSONSCHEMA_AVAILABLE, "jsonschema is not installed.")
    def test_a_report_matches_its_schema(self):
        served = self.report(installed_packages=[{"name": "odd", "version": 3, "license": {"text": "MIT"},
                                                  "homepage": "https://example.com"}])
        assert_matches_its_schema(self.client.app.openapi(), "/api/v1/app/app_id/{app_id}", "get", served)


class TestPendingTasks(MothershipApiTestCase):
    def setUp(self):
        super().setUp()
        self.report()
        for task in ({"app_id": "peer-1", "command": "load", "configuration": REPORT["configuration"]},
                     {"app_id": "peer-1", "command": "restart"}):
            response = self.client.post("/api/v1/task", json=task)
            self.assertEqual(204, response.status_code, response.text)

    def test_the_tasks_are_typed(self):
        spec = self.client.app.openapi()
        schema = (spec["paths"]["/api/v1/task/app_id/{app_id}"]["get"]["responses"]["200"]["content"]
                  ["application/json"]["schema"])
        self.assertEqual("#/components/schemas/PendingTask", schema["items"]["$ref"])

    def test_the_tasks_answer_what_they_did_before(self):
        """
        Key for key what was stored - a field left empty is not there, not even as null - and only once.
        """
        stored = copy.deepcopy(data_layer.mothership_tasks["peer-1"])
        self.assertNotIn("git_access_token", stored[1])
        served = self.client.get("/api/v1/task/app_id/peer-1").json()
        self.assertEqual(to_jsonable_python(stored), served)
        self.assertEqual(json.dumps(to_jsonable_python(stored)), json.dumps(served))
        self.assertEqual([], self.client.get("/api/v1/task/app_id/peer-1").json())

    @unittest.skipUnless(JSONSCHEMA_AVAILABLE, "jsonschema is not installed.")
    def test_the_tasks_match_their_schema(self):
        assert_matches_its_schema(self.client.app.openapi(), "/api/v1/task/app_id/{app_id}", "get",
                                  self.client.get("/api/v1/task/app_id/peer-1").json())
