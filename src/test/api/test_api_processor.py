"""
Running a processor once, for a data object given with the request - in the api, and as a tool of the mcp server.
"""
import os
import unittest

# Internal imports.
import data_layer
import models
from test.helpers import GlobalStateTestCase, MODULES, Multiplier, module_config

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "routers", "auth.py")):
        raise ImportError("The interface submodule is not checked out.")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from interface.api_v1.routers.v1 import api_router

    api_available = True
except ImportError:
    # `interface` is a submodule, which CI does not check out, and FastAPI is among the submodule's requirements
    # rather than this repository's.
    api_available = False


class Discarding(Multiplier):
    """
    A processor which filters every data object out.
    """

    def _run(self, data: models.Data) -> None:
        return None


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestRunningAProcessor(GlobalStateTestCase):

    def setUp(self):
        super().setUp()
        os.environ["API_AUTHENTICATION"] = "0"
        os.environ["AUTO_DOWNLOAD"] = "0"
        data_layer.registered_modules.update({**MODULES, "processors.test.discarding_1": Discarding})
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.state.pipeline = self.pipeline
        self.client = TestClient(app, raise_server_exceptions=False)

    def _run(self, module_name: str = "processors.test.multiplier_1", fields: dict | None = None, **parameters):
        return self.client.post("/api/v1/processor/run", json={
            "data": {"measurement": "pressure", "fields": fields or {"value": 7}, "tags": {"line": "3"},
                     "time": "2026-01-02T03:04:05Z"},
            "configuration": {"configuration": module_config("run", module_name, **parameters)}})

    def test_the_result_is_answered(self):
        response = self._run(factor=3)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"measurement": "pressure", "fields": {"value": 21}, "tags": {"line": "3"},
                                           "time": "2026-01-02T03:04:05Z"})

    def test_a_wrong_parameter_is_named(self):
        response = self._run(factor="many")
        self.assertEqual(response.status_code, 400, response.text)
        (error,) = response.json()["detail"]
        self.assertEqual(error["loc"], ["body", "run"])
        self.assertIn("factor", error["msg"])

    def test_data_the_processor_can_not_take_is_refused(self):
        response = self._run(fields={"text": "seven"})
        self.assertEqual(response.status_code, 422, response.text)

    def test_a_discarded_data_object_is_no_failure_of_the_app(self):
        response = self._run(module_name="processors.test.discarding_1")
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json(), {"detail": ["The processor module discarded the given data object."]})


if __name__ == "__main__":
    unittest.main()
