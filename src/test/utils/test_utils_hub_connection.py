"""
Downloading, updating and publishing modules through the hub (utils.hub_connection). Nothing here talks to the hub:
it is stood in for by a session answering from a table.
"""
import http.client
import io
import os
import unittest
from types import SimpleNamespace
from unittest import mock

# Internal imports.
import config
import data_layer
import utils.hub_connection
import utils.plugin_interface
import utils.resilient_session
from test.helpers import GlobalStateTestCase

# Third party imports.
import requests

CODE: str = '"""A module of the tests."""\n__version__: int = 2\n'
"""The code of a module, as the hub stores it."""


def _module(module_name: str, key: str = "latest", **version) -> dict:
    """
    A module as the hub answers it: under 'version' when one was asked for, and under 'latest' otherwise.
    """
    return {"id": "module-id", "module_name": module_name, key: version}


class _Response:
    """
    A response of requests, as far as the code under test reads one.
    """

    def __init__(self, body=None, status_code: int = 200):
        self._body = body
        self.status_code = status_code

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError("{0} Error".format(self.status_code))

    def json(self):
        return self._body


class _Hub:
    """
    Stands in for an authenticated session with the hub.

    :param modules: What the hub answers for a module name, as get_by_module_name does. Unknown names are answered 404.
    :param lists: What the hub answers for a list of modules, by endpoint.
    """

    def __init__(self, modules: dict[str, dict] = None, lists: dict[str, list] = None):
        self.headers = {}
        self.modules = modules or {}
        self.lists = lists or {}
        self.refusal: _Response | None = None
        """What the hub answers a module sent to it, instead of storing it."""
        self.requests: list[tuple] = []
        """Each request as (method, url, params or the sent json)."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url: str, params: dict = None, allow_redirects=None, timeout=None):
        self.requests.append(("GET", url, params))
        if url.endswith("/get_by_module_name"):
            body = self.modules.get(params["module_name"])
            return _Response(body, 200 if body is not None else 404)
        if url == config.HUB_TEST_TOKEN_ADDRESS:
            return _Response({"username": "acme"})
        return _Response(self.lists.get(url.rsplit("/", 1)[-1], []))

    def _store(self, method: str, url: str, sent: dict):
        self.requests.append((method, url, sent))
        if self.refusal is not None:
            return self.refusal
        return _Response({"id": "module-id", "version": {"code": sent["code"]}})

    # Only json=: the hub answers a body sent as data= with 422, since it carries no Content-Type.
    def put(self, url: str, json: dict, allow_redirects=None, timeout=None):
        return self._store("PUT", url, json)

    def post(self, url: str, json: dict, allow_redirects=None, timeout=None):
        return self._store("POST", url, json)

    def sent(self, method: str) -> list:
        return [(url, body) for request_method, url, body in self.requests if request_method == method]


class _HubTestCase(GlobalStateTestCase):

    def setUp(self):
        super().setUp()
        os.environ["HUB_API_ACCESS_TOKEN"] = "the-apps-own-token"
        patcher = mock.patch.object(utils.plugin_interface, "write_module_to_file")
        self.written = patcher.start()
        self.addCleanup(patcher.stop)

    def _session(self, hub) -> mock.Mock:
        """Let create_authenticated_session answer with the given session, or None."""
        patcher = mock.patch.object(utils.hub_connection, "create_authenticated_session", return_value=hub)
        self.addCleanup(patcher.stop)
        return patcher.start()


class TestCreateAuthenticatedSession(_HubTestCase):

    def _create(self, hub: _Hub):
        with mock.patch.object(utils.resilient_session, "create_resilient_session", return_value=hub):
            return utils.hub_connection.create_authenticated_session()

    def test_the_token_of_the_app_is_used_and_tested(self):
        hub = _Hub()
        self.assertIs(self._create(hub), hub)
        self.assertEqual(hub.headers, {"Authorization": "Bearer the-apps-own-token"})
        self.assertEqual(hub.requests, [("GET", config.HUB_TEST_TOKEN_ADDRESS, None)])

    def test_an_invalid_token_gives_no_session(self):
        hub = _Hub()
        hub.get = mock.Mock(return_value=_Response(status_code=401))
        with self.assertLogs(utils.hub_connection.logger, level="ERROR"):
            self.assertIsNone(self._create(hub))


class TestIsNewerThanRegistered(GlobalStateTestCase):
    """
    A module is only written when the hub has a newer version than the one installed here.
    """

    def setUp(self):
        super().setUp()
        data_layer.registered_modules["inputs.test.client_1"] = SimpleNamespace(version=2)
        data_layer.registered_modules["inputs.test.client_1.variable"] = SimpleNamespace(version=2)

    @staticmethod
    def _newer(module_name: str, **answer) -> bool:
        return utils.hub_connection._is_newer_than_registered({"module_name": module_name, **answer})

    def test_a_module_which_is_not_installed_is_newer(self):
        self.assertTrue(self._newer("outputs.test.collector_1", latest={"version": 1}))

    def test_the_versions_are_compared(self):
        self.assertTrue(self._newer("inputs.test.client_1", latest={"version": 3}))
        self.assertFalse(self._newer("inputs.test.client_1", latest={"version": 2}))
        self.assertFalse(self._newer("inputs.test.client_1", version={"version": 1}))

    def test_a_module_without_a_version_is_written(self):
        self.assertTrue(self._newer("inputs.test.client_1"))

    def test_the_module_names_of_variable_and_tag_modules_count_for_their_file(self):
        self.assertEqual(utils.hub_connection._base_name("inputs.test.client_1.variable"), "inputs.test.client_1")
        self.assertEqual(utils.hub_connection._base_name("inputs.test.client_1.tag"), "inputs.test.client_1")
        self.assertEqual(utils.hub_connection._base_name("outputs.test.collector_1"), "outputs.test.collector_1")

    def test_module_names_are_not_case_sensitive(self):
        self.assertEqual(utils.hub_connection._base_name("Inputs.Test.Client_1.Variable"), "inputs.test.client_1")
        self.assertFalse(self._newer("Inputs.Test.Client_1", latest={"version": 2}))
        self.assertTrue(self._newer("INPUTS.TEST.CLIENT_1", latest={"version": 3}))


class TestDownloadModule(_HubTestCase):

    def test_the_code_of_the_requested_version_is_written(self):
        hub = _Hub(modules={"outputs.test.collector_1": _module("outputs.test.collector_1", "version", version=2, code=CODE)})

        self.assertTrue(utils.hub_connection.download_module("outputs.test.collector_1", version=2, session=hub))

        self.assertEqual(hub.requests, [("GET", f"{config.HUB_MODULES_ADDRESS}/get_by_module_name",
                                         {"module_name": "outputs.test.collector_1", "version": 2})])
        self.written.assert_called_once_with(module_name="outputs.test.collector_1", code=CODE)

    def test_the_latest_version_is_written_if_it_is_newer(self):
        data_layer.registered_modules["outputs.test.collector_1"] = SimpleNamespace(version=1)
        hub = _Hub(modules={"outputs.test.collector_1": _module("outputs.test.collector_1", version=2, code=CODE)})

        self.assertTrue(utils.hub_connection.download_module("outputs.test.collector_1", session=hub))

        self.written.assert_called_once_with(module_name="outputs.test.collector_1", code=CODE)

    def test_a_module_which_is_up_to_date_is_not_written_again(self):
        data_layer.registered_modules["outputs.test.collector_1"] = SimpleNamespace(version=2)
        hub = _Hub(modules={"outputs.test.collector_1": _module("outputs.test.collector_1", version=2, code=CODE)})

        self.assertTrue(utils.hub_connection.download_module("outputs.test.collector_1", session=hub))

        self.written.assert_not_called()

    def test_a_version_flagged_as_malicious_is_refused(self):
        hub = _Hub(modules={"outputs.test.collector_1": _module("outputs.test.collector_1", version=2, code=CODE,
                                                                 malicious=True)})

        with self.assertLogs(utils.hub_connection.logger, level="CRITICAL") as logs:
            self.assertFalse(utils.hub_connection.download_module("outputs.test.collector_1", session=hub))

        self.written.assert_not_called()
        self.assertIn("flagged this version as malicious", logs.output[0])

    def test_an_answer_without_code_is_refused(self):
        hub = _Hub(modules={"outputs.test.collector_1": _module("outputs.test.collector_1", version=2)})
        with self.assertLogs(utils.hub_connection.logger, level="ERROR"):
            self.assertFalse(utils.hub_connection.download_module("outputs.test.collector_1", session=hub))
        self.written.assert_not_called()

    def test_a_module_the_hub_does_not_know_is_reported(self):
        with self.assertLogs(utils.hub_connection.logger, level="ERROR"):
            self.assertFalse(utils.hub_connection.download_module("outputs.test.unknown_1", session=_Hub()))

    def test_the_name_is_cleaned_before_the_hub_is_asked(self):
        """
        A name copied from somewhere can carry invisible characters, and the name of a variable or tag module is
        the name of its file plus a suffix.
        """
        hub = _Hub(modules={"inputs.test.client_1": _module("inputs.test.client_1", version=1, code=CODE)})

        self.assertTrue(utils.hub_connection.download_module("\u200binputs.test.client_1.variable\ufeff \n",
                                                             session=hub))

        self.assertEqual(hub.requests[0][2]["module_name"], "inputs.test.client_1")
        self.written.assert_called_once_with(module_name="inputs.test.client_1", code=CODE)

    def test_the_hub_is_asked_for_the_name_in_lower_case(self):
        """
        Module names are not case sensitive. The hub writes them in lower case.
        """
        hub = _Hub(modules={"inputs.test.client_1": _module("inputs.test.client_1", version=1, code=CODE)})

        self.assertTrue(utils.hub_connection.download_module("Inputs.Test.Client_1", session=hub))

        self.assertEqual(hub.requests[0][2]["module_name"], "inputs.test.client_1")
        self.written.assert_called_once_with(module_name="inputs.test.client_1", code=CODE)

    def test_a_session_is_created_if_none_is_given(self):
        hub = _Hub(modules={"outputs.test.collector_1": _module("outputs.test.collector_1", version=1, code=CODE)})
        self._session(hub)
        self.assertTrue(utils.hub_connection.download_module("outputs.test.collector_1"))

    def test_without_a_session_nothing_is_downloaded(self):
        self._session(None)
        with self.assertLogs(utils.hub_connection.logger, level="ERROR"):
            self.assertFalse(utils.hub_connection.download_module("outputs.test.collector_1"))


class TestDownloadModules(_HubTestCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(utils.hub_connection, "download_module", return_value=True)
        self.download_module = patcher.start()
        self.addCleanup(patcher.stop)

    def test_each_selection_is_downloaded_from_its_endpoints(self):
        for selection, endpoints in utils.hub_connection.MODULE_ENDPOINTS.items():
            with self.subTest(selection=selection):
                hub = _Hub(lists={endpoint: [{"module_name": f"outputs.test.{endpoint}_1"}]
                                  for endpoint in endpoints})
                self._session(hub)
                self.download_module.reset_mock()

                utils.hub_connection.download_modules(requested_module_types=selection)

                self.assertEqual(hub.requests, [("GET", f"{config.HUB_MODULES_ADDRESS}/{endpoint}",
                                                 {"only_allowed": "true"}) for endpoint in endpoints])
                self.assertEqual([call.kwargs for call in self.download_module.call_args_list],
                                 [{"module_name": f"outputs.test.{endpoint}_1", "version": 0, "session": hub}
                                  for endpoint in endpoints])

    def test_an_unknown_selection_is_refused(self):
        create = self._session(_Hub())
        with self.assertLogs(utils.hub_connection.logger, level="ERROR"):
            utils.hub_connection.download_modules(requested_module_types="everything")
        create.assert_not_called()

    def test_without_a_session_nothing_is_downloaded(self):
        self._session(None)
        with self.assertLogs(utils.hub_connection.logger, level="ERROR"):
            utils.hub_connection.download_modules()
        self.download_module.assert_not_called()

    def test_a_failing_hub_is_reported(self):
        hub = _Hub()
        hub.get = mock.Mock(side_effect=requests.ConnectionError("The hub is not reachable."))
        self._session(hub)
        with self.assertLogs(utils.hub_connection.logger, level="ERROR") as logs:
            utils.hub_connection.download_modules()
        self.assertIn("The hub is not reachable.", logs.output[-1])


def _found(module_name: str, **latest) -> dict:
    """
    A module as the hub's search answers it (`ModuleMinimal`).
    """
    return {"id": f"id-of-{module_name}", "module_name": module_name, "official": True, "public": True,
            "is_input_module": module_name.startswith("inputs."),
            "is_output_module": module_name.startswith("outputs."),
            "is_processor_module": module_name.startswith("processors."),
            "latest_version": latest.get("version", 1),
            "latest": {"version": 1, "description": "A module.", "documentation": "# A module", "deprecated": False,
                       "malicious": False, "author": "Acme", "email": "info@acme.test",
                       "third_party_requirements": [], "parameters": [{"key": "interval"}], **latest}}


class TestSearchModules(GlobalStateTestCase):
    """
    What the editor may offer to download: the hub's modules this app lacks.
    """

    def setUp(self):
        super().setUp()
        os.environ["HUB_API_ACCESS_TOKEN"] = "the-apps-own-token"
        self.requests = []
        self.answer = _Response({"items": [], "total": 0, "page": 1, "size": 50, "pages": 0})

        def get(**request):
            self.requests.append(request)
            return self.answer

        patcher = mock.patch.object(utils.hub_connection.search_session, "get", side_effect=get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _answer(self, *modules: dict):
        self.answer = _Response({"items": list(modules), "total": len(modules), "page": 1, "size": 50, "pages": 1})

    def test_the_hub_is_asked_with_the_token_which_downloads(self):
        utils.hub_connection.search_modules("mqtt subscriber")

        (request,) = self.requests
        self.assertEqual(request["url"], f"{config.HUB_MODULES_ADDRESS}/search")
        self.assertEqual(request["headers"]["Authorization"], "Bearer the-apps-own-token")
        self.assertEqual(request["params"], {"search_keywords": "mqtt subscriber", "only_allowed": "true",
                                             "no_deprecated": "true", "size": config.HUB_MODULE_SEARCH_SIZE})

    def test_no_empty_word_is_sent_which_would_match_every_module(self):
        utils.hub_connection.search_modules("  mqtt   subscriber ")
        self.assertEqual(self.requests[0]["params"]["search_keywords"], "mqtt subscriber")

    def test_a_module_is_answered_in_the_words_of_the_installed_ones(self):
        self._answer(_found("processors.test.multiplier_1", version=3))

        (module,) = utils.hub_connection.search_modules("multiplier")

        self.assertEqual(module, {"module_name": "processors.test.multiplier_1", "module_type": "processor",
                                  "version": 3, "public": True, "author": "Acme", "email": "info@acme.test",
                                  "description": "A module.", "documentation": "# A module", "deprecated": False,
                                  "third_party_requirements": [], "parameters": [{"key": "interval"}],
                                  "hub_id": "id-of-processors.test.multiplier_1", "official": True})

    def test_the_type_follows_the_name_where_the_hub_does_not_say(self):
        self._answer({"module_name": "outputs.test.collector_1"}, {"module_name": "inputs.test.client_1"})

        found = utils.hub_connection.search_modules("test")

        self.assertEqual([(module["module_type"], module["version"], module["parameters"]) for module in found],
                         [("output", 1, []), ("input", 1, [])])

    def test_a_module_installed_here_is_left_out_in_whichever_version(self):
        data_layer.registered_modules["inputs.test.client_1.variable"] = SimpleNamespace(version=1)
        self._answer(_found("inputs.test.client_1", version=5), _found("outputs.test.collector_1"))

        found = utils.hub_connection.search_modules("test")

        self.assertEqual([module["module_name"] for module in found], ["outputs.test.collector_1"])

    def test_a_module_flagged_as_malicious_is_left_out(self):
        self._answer(_found("outputs.test.collector_1", malicious=True), {"id": "nameless"})
        self.assertEqual(utils.hub_connection.search_modules("collector"), [])

    def test_an_error_of_the_hub_is_raised(self):
        self.answer = _Response({"detail": "Not authenticated."}, status_code=401)
        with self.assertRaises(requests.HTTPError):
            utils.hub_connection.search_modules("collector")

    def test_an_answer_which_is_not_a_page_of_modules_is_raised(self):
        self.answer = _Response(["outputs.test.collector_1"])
        with self.assertRaises(ValueError):
            utils.hub_connection.search_modules("collector")

    def test_no_cookie_of_an_answer_is_kept(self):
        """
        The session is shared by every search, so nothing an answer sets may be sent with the next.
        """
        headers = http.client.parse_headers(io.BytesIO(b"Set-Cookie: session=of-the-last-answer; Path=/\r\n\r\n"))
        request = requests.Request("GET", f"{config.HUB_MODULES_ADDRESS}/search").prepare()
        utils.hub_connection.search_session.cookies.extract_cookies(requests.cookies.MockResponse(headers),
                                                                    requests.cookies.MockRequest(request))
        self.assertEqual(len(utils.hub_connection.search_session.cookies), 0)


class TestUpdateModules(_HubTestCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(utils.hub_connection, "download_module", return_value=True)
        self.download_module = patcher.start()
        self.addCleanup(patcher.stop)
        self.hub = _Hub()
        self._session(self.hub)

    def test_every_installed_module_is_updated_once(self):
        for name in ("outputs.test.collector_1", "inputs.test.client_1", "inputs.test.client_1.variable",
                     "inputs.test.client_1.tag"):
            data_layer.registered_modules[name] = SimpleNamespace(version=1)

        utils.hub_connection.update_modules()

        self.assertEqual([call.kwargs for call in self.download_module.call_args_list],
                         [{"module_name": "inputs.test.client_1", "session": self.hub},
                          {"module_name": "outputs.test.collector_1", "session": self.hub}])

    def test_the_given_modules_are_updated(self):
        utils.hub_connection.update_modules(module_names=["outputs.test.collector_1"])
        self.download_module.assert_called_once_with(module_name="outputs.test.collector_1", session=self.hub)

    def test_without_a_session_nothing_is_updated(self):
        self._session(None)
        with self.assertLogs(utils.hub_connection.logger, level="ERROR"):
            utils.hub_connection.update_modules(module_names=["outputs.test.collector_1"])
        self.download_module.assert_not_called()


class TestSendModules(_HubTestCase):
    """
    Publishing the modules of the custom module folder, or the ones named, to the hub.
    """

    def setUp(self):
        super().setUp()
        self.root = self.enter_app_directory()
        os.environ["CUSTOM_MODULE_FOLDER"] = "custom"
        self.code = self._write("modules/custom/outputs/test/collector_1.py", CODE.replace("2", "1"))
        self.hub = _Hub()
        self._session(self.hub)

    def _write(self, path: str, code: str) -> str:
        path = os.path.join(self.root, "src", path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write(code)
        return code

    def test_a_module_the_hub_does_not_know_is_created(self):
        utils.hub_connection.send_modules(module_names=["outputs.test.collector_1"])

        self.assertEqual(self.hub.sent("POST"), [(config.HUB_MODULES_ADDRESS, {"code": self.code, "official": False,
                                                                               "module_name": "outputs.test.collector_1"})])
        self.written.assert_called_once_with(module_name="outputs.test.collector_1", code=self.code)

    def test_a_changed_module_is_updated(self):
        self.hub.modules["outputs.test.collector_1"] = _module("outputs.test.collector_1", "version",
                                                                code="# Older code.\n")

        utils.hub_connection.send_modules(module_names=["outputs.test.collector_1"])

        self.assertEqual(self.hub.sent("PUT"), [(f"{config.HUB_MODULES_ADDRESS}/module-id",
                                                 {"code": self.code, "official": False})])
        self.assertEqual(self.hub.sent("POST"), [])

    def test_a_module_whose_version_line_alone_differs_is_not_sent(self):
        """
        The hub writes the version itself, so the line is never the same as here.
        """
        self.hub.modules["outputs.test.collector_1"] = _module("outputs.test.collector_1", "version",
                                                                code=CODE.replace("2", "7"))

        utils.hub_connection.send_modules(module_names=["outputs.test.collector_1"])

        self.assertEqual(self.hub.sent("PUT") + self.hub.sent("POST"), [])
        self.written.assert_not_called()

    def test_all_modules_of_the_custom_module_folder_are_sent_by_default(self):
        self._write("modules/custom/processors/test/multiplier_1.py", "# A processor.\n")
        self._write("modules/custom/README.py", "# Not a module.\n")

        utils.hub_connection.send_modules(module_names=None)

        self.assertEqual(sorted(body["module_name"] for _, body in self.hub.sent("POST")),
                         ["outputs.test.collector_1", "processors.test.multiplier_1"])

    def test_a_module_is_found_and_sent_however_the_case_of_its_name_is_written(self):
        self._write("modules/custom/processors/Test/Multiplier_1.py", "# A processor.\n")

        utils.hub_connection.send_modules(module_names=["Outputs.Test.Collector_1", "processors.test.multiplier_1"])

        self.assertEqual([body["module_name"] for _, body in self.hub.sent("POST")],
                         ["outputs.test.collector_1", "processors.test.multiplier_1"])

    def test_a_module_which_can_not_be_found_is_reported(self):
        with self.assertLogs(utils.hub_connection.logger, level="ERROR") as logs:
            utils.hub_connection.send_modules(module_names=["outputs.test.missing_1"])
        self.assertIn("Could not find module: outputs.test.missing_1", logs.output[0])

    def test_the_reason_the_hub_refuses_a_module_for_is_reported(self):
        """
        Both for a new module and for a new version of one.
        """
        reason = "A public module has to state its license."
        self.hub.refusal = _Response({"detail": reason}, status_code=400)
        older = _module("outputs.test.collector_1", "version", code="# Older code.\n")

        for known in ({}, {"outputs.test.collector_1": older}):
            with self.subTest(known=bool(known)):
                self.hub.modules = known
                with self.assertLogs(utils.hub_connection.logger, level="ERROR") as logs:
                    utils.hub_connection.send_modules(module_names=["outputs.test.collector_1"])

                self.assertIn("('outputs.test.collector_1'): 400 Error - " + reason, logs.output[0])
        self.written.assert_not_called()

    def test_without_a_custom_module_folder_the_modules_have_to_be_named(self):
        create = self._session(self.hub)
        os.environ.pop("CUSTOM_MODULE_FOLDER")
        with self.assertLogs(utils.hub_connection.logger, level="ERROR"):
            utils.hub_connection.send_modules(module_names=None)
        create.assert_not_called()


if __name__ == '__main__':
    unittest.main()
