"""
Changing the settings of a running app: what would keep it from working is refused, rather than saved and answered with
an error by every request from then on.
"""
import os
import unittest

# Internal imports.
import config
import data_layer
import utils.initialization
from test.helpers import GlobalStateTestCase

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "routers", "auth.py")):
        raise ImportError("The interface submodule is not checked out.")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import interface.api_v1.routers.auth as auth
    from interface.api_v1.routers.v1 import api_router

    api_available = True
except ImportError:
    # `interface` is a submodule, which CI does not check out, and FastAPI is among the submodule's requirements
    # rather than this repository's.
    api_available = False


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestChangingTheSettings(GlobalStateTestCase):

    def setUp(self):
        super().setUp()
        self.root = self.enter_app_directory()
        for name in ("API_AUTHENTICATION", "SITE", "AREA", "API_PORT", "MCP"):
            os.environ.pop(name, None)
        with open(os.path.join(self.root, config.SETTINGS_FILENAME), "w", encoding="utf-8") as file:
            file.write("[env]\napi_authentication = 0\nlocal_admin_password = secret\nreport_to_hub = 0\n")
        utils.initialization.load_and_process_settings_file()
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.state.pipeline = self.pipeline
        self.client = TestClient(app, raise_server_exceptions=False)

    def _saved(self) -> str:
        with open(os.path.join(self.root, config.SETTINGS_FILENAME), encoding="utf-8") as file:
            return file.read()

    def test_a_changed_setting_applies_and_is_saved(self):
        response = self.client.put("/api/v1/settings", json={"site": "Bremen 50%", "MCP": "1"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["SITE"], os.environ["SITE"], os.environ["MCP"]),
                         ("Bremen 50%", "Bremen 50%", "1"))
        self.assertIn("site = Bremen 50%\n", self._saved())

    def test_a_switch_takes_nothing_but_1_and_0(self):
        """
        The app reads it as a number: every request failed with `API_AUTHENTICATION=true`, the one undoing it as well.
        """
        before = self._saved()
        for value in ("true", "off", "2", ""):
            with self.subTest(value=value):
                response = self.client.put("/api/v1/settings", json={"site": "Bremen", "API_AUTHENTICATION": value})
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json(), {"detail": "API_AUTHENTICATION has to be 1 (on) or 0 (off)."})
                self.assertEqual(self.client.get("/api/v1/settings").json()["API_AUTHENTICATION"], "0")
        self.assertEqual(data_layer.settings["SITE"], "", "Nothing of a refused request applies.")
        self.assertEqual(self._saved(), before)

    def test_the_port_has_to_be_one(self):
        for value in ("web", "0", "65536", "-1", ""):
            with self.subTest(value=value):
                response = self.client.put("/api/v1/settings", json={"API_PORT": value})
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json(), {"detail": "API_PORT has to be a port, from 1 to 65535."})
        self.assertEqual(self.client.put("/api/v1/settings", json={"API_PORT": "9000"}).status_code, 200)

    def test_every_wrong_value_is_named(self):
        response = self.client.put("/api/v1/settings", json={"API_PORT": "web", "mcp": "yes"})
        self.assertEqual(response.json(), {"detail": "API_PORT has to be a port, from 1 to 65535. "
                                                     "MCP has to be 1 (on) or 0 (off)."})

    def test_a_text_is_taken_as_it_is(self):
        """
        Also one which reads like a number, or replaces one.
        """
        for value in ("7", "press-3", "true", ""):
            with self.subTest(value=value):
                response = self.client.put("/api/v1/settings", json={"APP_DESCRIPTION": value})
                self.assertEqual((response.status_code, response.json()["APP_DESCRIPTION"]), (200, value))


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestAuthenticationSwitch(GlobalStateTestCase):

    def test_authentication_is_required_unless_it_is_clearly_switched_off(self):
        """
        The settings file and the environment are written by hand: a value which is no number neither fails every
        request nor opens the app.
        """
        for value, required in (("1", True), ("0", False), ("true", True), ("on", True), ("", True), ("flase", True),
                                ("false", False), ("No", False), (" off ", False)):
            with self.subTest(value=value):
                os.environ["API_AUTHENTICATION"] = value
                self.assertIs(auth.authentication_required(), required)
        del os.environ["API_AUTHENTICATION"]
        self.assertIs(auth.authentication_required(), True)


if __name__ == "__main__":
    unittest.main()
