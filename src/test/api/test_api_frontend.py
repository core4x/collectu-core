"""
How the app sends the frontend it serves: compressed, and so that a browser loads it once and yet never shows the one
from before an update.
"""
import contextlib
import importlib
import os
import sys
import unittest
from unittest import mock

# Internal imports.
import data_layer
from pipeline import Pipeline

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FRONTEND = os.path.join(SRC, "interface", "frontend_v2")

try:
    if not os.path.isfile(os.path.join(FRONTEND, "index.html")):
        raise ImportError("The interface submodule is not checked out.")
    from fastapi.testclient import TestClient

    api_available = True
except ImportError:
    # `interface` is a submodule, which CI does not check out, and FastAPI is among the submodule's requirements
    # rather than this repository's.
    api_available = False

PAGE = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
"""What a browser asks for a page with."""


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestFrontendDelivery(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # Afresh, should a test before have imported the app with other settings. The app serves its files from paths
        # relative to src.
        previous = sys.modules.pop("interface.api_v1.app", None)
        cls.enterClassContext(contextlib.chdir(SRC))
        cls.enterClassContext(mock.patch.dict(os.environ, {"MCP": "0", "FRONTEND": "1", "API_AUTHENTICATION": "0"}))
        app = importlib.import_module("interface.api_v1.app").app
        if previous is not None:
            cls.addClassCleanup(sys.modules.__setitem__, "interface.api_v1.app", previous)
        app.state.pipeline = Pipeline()
        cls.client = TestClient(app)
        assets = os.path.join(FRONTEND, "assets")
        cls.script = "/assets/" + max((name for name in os.listdir(assets) if name.endswith(".js")),
                                      key=lambda name: os.path.getsize(os.path.join(assets, name)))

    def _get(self, path: str, **headers: str):
        return self.client.get(path, headers=headers)

    def test_a_page_is_checked_for_a_newer_one_before_it_is_shown(self):
        """
        It names the files of its build, so an outdated page is the whole frontend from before the update.
        """
        for path in ("/", "/index.html", "/status/metrics"):
            with self.subTest(path=path):
                page = self._get(path, **PAGE)
                self.assertEqual((page.status_code, page.headers["cache-control"]), (200, "no-cache"))
                self.assertIn("text/html", page.headers["content-type"])
                unchanged = self._get(path, **PAGE, **{"If-None-Match": page.headers["etag"]})
                self.assertEqual((unchanged.status_code, unchanged.content), (304, b""))

    def test_a_file_named_by_its_content_is_loaded_once(self):
        self.assertEqual(self._get(self.script).headers["cache-control"], "public, max-age=31536000, immutable")

    def test_a_file_named_as_ever_is_checked_for_a_newer_one(self):
        self.assertEqual(self._get("/logo.svg").headers["cache-control"], "no-cache")

    def test_what_a_missing_file_is_answered_with_is_not_kept(self):
        """
        Neither its 404 nor, opened as a page, the start page.
        """
        for headers, status in (({"Accept": "*/*"}, 404), (PAGE, 200)):
            with self.subTest(headers=headers):
                missing = self._get("/assets/gone-abcd1234.js", **headers)
                self.assertEqual((missing.status_code, missing.headers["cache-control"]), (status, "no-cache"))

    def test_an_unchanged_answer_does_not_say_how_long_to_keep_it(self):
        """
        The browser keeps what the answer itself said, which for the start page under the path of a file is no-cache.
        """
        page = self._get("/assets/gone-abcd1234.js", **PAGE)
        unchanged = self._get("/assets/gone-abcd1234.js", **PAGE, **{"If-None-Match": page.headers["etag"]})
        self.assertEqual(unchanged.status_code, 304)
        self.assertNotIn("cache-control", unchanged.headers)

    def test_it_is_sent_compressed(self):
        path = os.path.join(FRONTEND, *self.script.split("/"))
        with open(path, "rb") as file:
            content = file.read()
        with self.client.stream("GET", self.script, headers={"Accept-Encoding": "gzip"}) as response:
            sent = sum(len(chunk) for chunk in response.iter_raw())
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertIn("Accept-Encoding", response.headers["vary"])
        self.assertLess(sent, len(content) / 2)
        self.assertEqual(self._get(self.script, **{"Accept-Encoding": "gzip"}).content, content)
        self.assertNotIn("content-encoding", self._get(self.script, **{"Accept-Encoding": "identity"}).headers)

    def test_the_answers_of_the_api_are_left_alone(self):
        """
        Its streams have to be sent as they come, and the hub answers through it.
        """
        with mock.patch.dict(data_layer.settings, {"SITE": "Bremen" * 200}):
            answer = self._get("/api/v1/settings", **{"Accept-Encoding": "gzip"})
        self.assertEqual(answer.json()["SITE"], "Bremen" * 200)
        self.assertNotIn("cache-control", answer.headers)
        self.assertNotIn("content-encoding", answer.headers)


if __name__ == "__main__":
    unittest.main()
