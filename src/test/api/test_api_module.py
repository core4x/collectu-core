"""
The routes about modules: the installed ones as the editor reads them, and the ones which reach the hub - what the
editor may offer to download, and whether it should.
"""
import datetime
import json
import os
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Optional
from unittest import mock

# Internal imports.
import data_layer
import models
import utils.hub_connection
import utils.logging
import utils.plugin_interface
from models.validations import OneOf, Range
from test.helpers import MODULES, FakeImage, GlobalStateTestCase, Multiplier, JSONSCHEMA_AVAILABLE, assert_matches_its_schema

# Third party imports.
import requests
from pydantic import TypeAdapter
from pydantic_core import to_jsonable_python

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "routers", "auth.py")):
        raise ImportError("The interface submodule is not checked out.")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import interface.api_v1.routers.v1.module as module_router
    from interface.api_v1.routers.v1 import api_router

    api_available = True
except ImportError:
    # `interface` is a submodule, which CI does not check out, and FastAPI is among the submodule's requirements
    # rather than this repository's.
    api_available = False

try:
    import jsonschema

    jsonschema_available = True
except ImportError:
    # Installed with fastmcp, an optional requirement of the interface submodule.
    jsonschema_available = False

if api_available:
    # Outside the try: a checked out interface without these models is a failure, not a reason to skip.
    from interface.api_v1.routers.schemas import (InputModuleParameters, ModuleDescription, ModuleParameter,
                                                  ModuleParameterEntry)

FOUND: dict = {"module_name": "outputs.test.collector_1", "module_type": "output", "version": 3, "public": True,
               "author": "Acme", "email": None, "description": "Collects.", "documentation": "# Collector",
               "deprecated": False, "third_party_requirements": [], "parameters": [{"key": "interval"}],
               "hub_id": "the-hubs-id", "official": True}
"""A module as utils.hub_connection.search_modules answers it."""

INTERVAL: dict = {"key": "interval", "data_type": "str", "required": False, "category": "basic", "description": "",
                  "secret": False, "default": None, "dynamic": False}
"""The parameter of FOUND, as it is answered: with the defaults of what the hub left out."""


@dataclass
class Entry:
    """
    An entry of a list parameter of Described.
    """
    name: str = field(metadata=dict(description="The name."), default="")


class Described(Multiplier):
    """
    A processor with a parameter of each kind the description of a module has: one with choices, one with a range or
    null, one with the parameters of the dataclass it holds, and one with a mapping.
    """

    @dataclass
    class Configuration(models.ProcessorModule):
        limit: Optional[int] = field(metadata=dict(description="The limit.", validate=Range(min=0, max=10)),
                                     default=None)
        mode: str = field(metadata=dict(description="The mode.", validate=OneOf(["a", "b"])), default="a")
        entries: list[Entry] = field(metadata=dict(description="The entries."), default_factory=list)
        labels: dict[str, Any] = field(metadata=dict(description="The labels."), default_factory=dict)


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class ModuleApiTestCase(GlobalStateTestCase):
    """
    The api of an app without authentication, which has a token of the hub.
    """

    def setUp(self):
        super().setUp()
        os.environ["API_AUTHENTICATION"] = "0"
        os.environ["HUB_API_ACCESS_TOKEN"] = "the-apps-own-token"
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.state.pipeline = self.pipeline
        self.client = TestClient(app, base_url="https://testserver")

    def _search(self, **search_modules):
        patcher = mock.patch.object(utils.hub_connection, "search_modules", **search_modules)
        self.addCleanup(patcher.stop)
        return patcher.start()


class TestTypedModules(ModuleApiTestCase):
    """
    GET /module and GET /processor: the installed modules, described by typed models.
    """

    def setUp(self):
        super().setUp()
        data_layer.registered_modules.update(MODULES)
        data_layer.registered_modules["processors.test.described_1"] = Described

    def test_the_module_list_is_typed(self):
        spec = self.client.app.openapi()
        response = spec["paths"]["/api/v1/module"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual("#/components/schemas/ModuleDescription", response["items"]["$ref"])
        parameter = spec["components"]["schemas"]["ModuleParameter"]["properties"]
        self.assertIn("ParameterSchema", json.dumps(parameter["schema"]))
        hub_module = spec["components"]["schemas"]["HubModule"]["properties"]
        self.assertIn("ModuleParameter", json.dumps(hub_module["parameters"]))

    def test_the_processor_list_is_typed(self):
        spec = self.client.app.openapi()
        response = spec["paths"]["/api/v1/processor"]["get"]["responses"]["200"]["content"]["application/json"]
        self.assertEqual("#/components/schemas/ModuleDescription", response["schema"]["items"]["$ref"])

    def test_the_module_list_keeps_its_shape(self):
        modules = {m["module_name"]: m for m in self.client.get("/api/v1/module").json()}
        processor = modules["processors.test.multiplier_1"]
        self.assertIn("field_requirements", processor)
        self.assertNotIn("can_be_buffer", processor)
        factor = next(p for p in processor["parameters"] if p["key"] == "factor")
        self.assertNotIn("parameters", factor)
        self.assertNotIn(None, factor["schema"].values())
        self.assertIn("default", factor)

    def test_the_lists_answer_what_they_did_before(self):
        """
        Key for key what `get_all_modules` describes: the models add no key, not even as null.
        """
        # The default of a module's id is random.
        with mock.patch("random.choice", return_value="x"):
            for path, filters in (("/api/v1/module", {}), ("/api/v1/processor", {"processors": True})):
                with self.subTest(path=path):
                    expected = json.loads(json.dumps(utils.plugin_interface.get_all_modules(**filters)))
                    self.assertEqual(expected, self.client.get(path).json())

        described = next(module for module in expected if module["module_name"] == "processors.test.described_1")
        limit, mode, entries, labels = described["parameters"][-4:]
        self.assertEqual({"anyOf": [{"type": "integer", "exclusiveMinimum": 0, "exclusiveMaximum": 10},
                                    {"type": "null"}]}, limit["schema"])
        self.assertEqual({"type": "string", "enum": ["a", "b"]}, mode["schema"])
        self.assertEqual(["name"], [parameter["key"] for parameter in entries["parameters"]])
        self.assertEqual({"type": "object", "additionalProperties": True}, labels["schema"])

    def test_odd_metadata_does_not_fail_the_list(self):
        parameter = ModuleParameter.model_validate(
            {"key": "a", "required": None, "description": None, "secret": "yes", "parameters": "x", "schema": 5})
        self.assertEqual((False, "", False, None, None),
                         (parameter.required, parameter.description, parameter.secret, parameter.parameters,
                          parameter.schema_))

    def test_a_schema_it_cannot_read_resets_only_the_schema(self):
        parameter = ModuleParameter.model_validate({"key": "a", "secret": True,
                                                    "schema": {"type": "foo", "minimum": 1}})
        self.assertEqual(("a", True, None), (parameter.key, parameter.secret, parameter.schema_))

    def test_a_nested_parameter_without_a_key_resets_only_the_parameters(self):
        parameter = ModuleParameter.model_validate({"key": "a", "dynamic": True, "parameters": [{"secret": True}]})
        self.assertEqual(("a", True, None), (parameter.key, parameter.dynamic, parameter.parameters))

    def test_odd_module_metadata_does_not_fail_the_list(self):
        module = ModuleDescription.model_validate(
            {"module_name": "processors.test.odd_1", "module_type": "processor", "version": "3", "public": None,
             "author": 5, "email": None, "description": None, "documentation": None, "documentation_html": 1,
             "deprecated": "no", "third_party_requirements": "requests", "parameters": None,
             "field_requirements": ["(key value)", 7], "tag_requirements": None})
        self.assertEqual((1, True, None, None, "", "", "", False, [], [], None, None),
                         (module.version, module.public, module.author, module.email, module.description,
                          module.documentation, module.documentation_html, module.deprecated,
                          module.third_party_requirements, module.parameters, module.field_requirements,
                          module.tag_requirements))

    def test_module_metadata_of_the_wrong_type_gets_the_defaults(self):
        module = ModuleDescription.model_validate({"module_name": "processors.test.odd_1", "module_type": "processor",
                                                  "author": "Acme", "third_party_requirements": "x",
                                                  "description": None})
        self.assertEqual(("Acme", [], ""), (module.author, module.third_party_requirements, module.description))

    def test_a_module_with_odd_metadata_is_listed(self):
        class Odd(Multiplier):
            public = "yes"
            description = None
            third_party_requirements = None

        data_layer.registered_modules["processors.test.odd_1"] = Odd

        response = self.client.get("/api/v1/module")

        self.assertEqual(response.status_code, 200)
        odd = next(module for module in response.json() if module["module_name"] == "processors.test.odd_1")
        self.assertEqual((True, "", []), (odd["public"], odd["description"], odd["third_party_requirements"]))

    def test_a_module_without_a_key_of_a_parameter_is_refused(self):
        for value in ({}, {"key": None}, {"key": 5}, "a"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    ModuleParameter.model_validate(value)

    def test_a_hub_module_keeps_its_input_flavours(self):
        entries = TypeAdapter(list[ModuleParameterEntry]).validate_python([{"InputModule": [{"key": "a"}]},
                                                                           {"key": "b"}])
        self.assertEqual([InputModuleParameters, ModuleParameter], [type(entry) for entry in entries])
        self.assertEqual({"InputModule": [{"key": "a", "data_type": "str", "required": False, "category": "basic",
                                           "description": "", "secret": False, "default": None, "dynamic": False}]},
                         entries[0].model_dump(mode="json", by_alias=True))

    def test_input_flavours_of_the_wrong_type_get_the_defaults(self):
        entries = TypeAdapter(list[ModuleParameterEntry]).validate_python([{"InputModule": "x",
                                                                            "TagModule": [{"key": "t"}]}])
        self.assertEqual({"TagModule": [{"key": "t", "data_type": "str", "required": False, "category": "basic",
                                         "description": "", "secret": False, "default": None, "dynamic": False}]},
                         entries[0].model_dump(mode="json", by_alias=True))

    def test_input_flavours_allow_no_other_keys(self):
        """
        Else a parameter would match the flavours too: they are all optional.
        """
        spec = self.client.app.openapi()
        self.assertIs(False, spec["components"]["schemas"]["InputModuleParameters"]["additionalProperties"])

    @unittest.skipUnless(jsonschema_available, "jsonschema is not installed.")
    def test_a_parameter_list_matches_its_schema(self):
        """
        An mcp client checks what a tool answers against the tool's output schema: each entry of a parameter list must
        match exactly one of a parameter and an input module's flavours.
        """
        adapter = TypeAdapter(list[ModuleParameterEntry])
        entries = adapter.validate_python([
            {"key": "plain", "default": 1},
            {"key": "entries", "parameters": [{"key": "name", "schema": {"type": "string"}}],
             "schema": {"type": "array", "items": {"type": "object", "additionalProperties": True}}},
            {"InputModule": [{"key": "a"}], "VariableModule": [{"key": "b", "parameters": [{"key": "c"}]}]}])

        served = adapter.dump_python(entries, mode="json", by_alias=True)

        jsonschema.Draft202012Validator(adapter.json_schema(mode="serialization")).validate(served)


class TestSearchHub(ModuleApiTestCase):
    """
    GET /module/hub: the hub's modules this app could download.
    """

    def test_the_modules_found_are_answered(self):
        search = self._search(return_value=[FOUND])

        response = self.client.get("/api/v1/module/hub", params={"search_keywords": "collector"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [dict(FOUND, parameters=[INTERVAL])])
        search.assert_called_once_with(search_keywords="collector")

    def test_without_a_token_of_the_hub_nothing_is_searched(self):
        os.environ["HUB_API_ACCESS_TOKEN"] = ""
        search = self._search(return_value=[FOUND])

        response = self.client.get("/api/v1/module/hub", params={"search_keywords": "collector"})

        self.assertEqual(response.status_code, 400)
        search.assert_not_called()

    def test_what_went_wrong_at_the_hub_is_answered_as_what_it_is(self):
        """
        The hub refusing this app's own token is never a 401: a client reads that as its own session having ended.
        """
        refused = requests.HTTPError(response=mock.Mock(status_code=401))
        failed = requests.HTTPError(response=mock.Mock(status_code=500))
        cases = [(refused, 502), (failed, 502), (ValueError("Not a page."), 502),
                 (requests.JSONDecodeError("Expecting value", "<html>", 0), 502),
                 (requests.ConnectionError(), 503)]
        for error, status_code in cases:
            with self.subTest(error=error):
                self._search(side_effect=error)
                with self.assertLogs(level="WARNING"):
                    response = self.client.get("/api/v1/module/hub", params={"search_keywords": "collector"})
                self.assertEqual(response.status_code, status_code)
                if error is refused:
                    self.assertIn("HUB_API_ACCESS_TOKEN", response.json()["detail"])


class TestCapabilities(ModuleApiTestCase):
    """
    GET /capabilities: whether the editor should offer the hub's modules at all.
    """

    def _auto_download(self) -> bool:
        return self.client.get("/api/v1/capabilities").json()["auto_download"]

    def test_the_hubs_modules_are_offered_where_starting_downloads_them(self):
        os.environ["AUTO_DOWNLOAD"] = "1"
        self.assertTrue(self._auto_download())

    def test_not_while_auto_download_is_switched_off(self):
        os.environ["AUTO_DOWNLOAD"] = "0"
        self.assertFalse(self._auto_download())

    def test_not_without_a_token_of_this_app_to_download_them_with(self):
        os.environ["AUTO_DOWNLOAD"] = "1"
        os.environ["HUB_API_ACCESS_TOKEN"] = ""
        self.assertFalse(self._auto_download())

    def test_a_value_which_is_not_a_number_does_not_fail_the_answer(self):
        os.environ["AUTO_DOWNLOAD"] = "yes"
        self.assertFalse(self._auto_download())


class Opaque:
    """A value JSON cannot hold, as a module may put one into a data object."""

    def __str__(self):
        return "opaque"


class TestModuleData(ModuleApiTestCase):
    """
    What a running module passed on last, and its last log, as the module data routes answer them.
    """

    def setUp(self):
        super().setUp()
        self.put("source", SimpleNamespace(
            configuration=models.ProcessorModule(id="source", module_name="processors.test.module_1"),
            last_data=models.Data(measurement="pressure", fields={"value": 7}, tags={"line": "1"},
                                  time=datetime.datetime(2026, 12, 13, 10, tzinfo=datetime.timezone.utc))))
        utils.logging._last_log_of["source"] = models.Data(
            measurement="Logs", fields={"level": "INFO", "message": "Started.", "name": "source", "module": "pipeline"},
            tags={"level": "INFO", "hostname": "edge-1", "name": "source", "module": "pipeline"},
            time=datetime.datetime(2026, 12, 13, 9, tzinfo=datetime.timezone.utc))
        self.addCleanup(utils.logging._last_log_of.pop, "source", None)
        self.addCleanup(utils.logging._last_log_of.pop, "odd", None)

    def _put_odd(self):
        odd = models.Data(measurement="pressure", fields={"value": Opaque(), "raw": b"\xff", "image": FakeImage()})
        odd.tags = "not a dict"
        self.put("odd", SimpleNamespace(
            configuration=models.ProcessorModule(id="odd", module_name="processors.test.module_1"), last_data=odd))

    def test_the_data_of_a_module_is_its_last_data(self):
        body = self.client.get("/api/v1/module/data/source").json()

        self.assertEqual(body["last_data"]["fields"], {"value": 7})

    def test_the_data_of_all_modules_is_their_last_data(self):
        body = self.client.get("/api/v1/module/data").json()

        self.assertEqual([entry["last_data"]["fields"] for entry in body], [{"value": 7}])

    def test_module_data_is_typed(self):
        properties = self.client.app.openapi()["components"]["schemas"]["ModuleData"]["properties"]
        self.assertEqual("#/components/schemas/ModuleDataObject", properties["last_data"]["$ref"])
        self.assertEqual("#/components/schemas/ModuleDataObject", properties["last_log"]["$ref"])

    def test_module_data_answers_what_it_did_before(self):
        """
        Key for key what `_module_data` builds, as the untyped dicts were served.
        """
        expected = to_jsonable_python({"id": "source", **module_router._module_data("source", self.instance("source"))})
        self.assertEqual(expected, self.client.get("/api/v1/module/data/source").json())
        self.assertEqual([expected], self.client.get("/api/v1/module/data").json())

    def test_a_module_without_data_answers_empty_objects(self):
        self.put("idle", SimpleNamespace(
            configuration=models.ProcessorModule(id="idle", module_name="processors.test.module_1"), last_data=None))
        body = self.client.get("/api/v1/module/data/idle").json()
        self.assertEqual(({}, {}), (body["last_data"], body["last_log"]))

    def test_odd_module_data_does_not_fail_the_answer(self):
        """
        A value JSON cannot hold is served as its str(), as the data stream sends it; tags that are no dict are left out.
        """
        self._put_odd()
        response = self.client.get("/api/v1/module/data/odd")
        self.assertEqual(200, response.status_code, response.text)
        last_data = response.json()["last_data"]
        self.assertEqual({"value": "opaque", "raw": "<1 B of binary data>", "image": "<FakeImage uint8 1080x1920x3>"},
                         last_data["fields"])
        self.assertEqual("pressure", last_data["measurement"])
        self.assertNotIn("tags", last_data)

    def _put_data(self, module_id, **data):
        last_data = models.Data(measurement="pressure", fields={"value": 1})
        for name, value in data.items():
            setattr(last_data, name, value)
        self.put(module_id, SimpleNamespace(
            configuration=models.ProcessorModule(id=module_id, module_name="processors.test.module_1"),
            last_data=last_data))
        self.addCleanup(utils.logging._last_log_of.pop, module_id, None)

    def test_a_key_which_is_no_string_is_served_as_one(self):
        """
        `{1: 2, "a": 3}` was served as `{"1": 2, "a": 3}`: the key must not drop the whole fields (or tags).
        """
        self._put_data("keys", fields={1: 2, "a": 3}, tags={2: "x", "b": "y"})
        response = self.client.get("/api/v1/module/data/keys")
        self.assertEqual(200, response.status_code, response.text)
        last_data = response.json()["last_data"]
        self.assertEqual({"1": 2, "a": 3}, last_data["fields"])
        self.assertEqual({"2": "x", "b": "y"}, last_data["tags"])
        if JSONSCHEMA_AVAILABLE:
            assert_matches_its_schema(self.client.app.openapi(), "/api/v1/module/data/{id}", "get",
                                      response.json())

    def test_the_schema_of_fields_and_tags_stays_an_open_object(self):
        schema = self.client.app.openapi()["components"]["schemas"]["ModuleDataObject"]["properties"]
        for name in ("fields", "tags"):
            self.assertIn({"additionalProperties": True, "type": "object"}, schema[name]["anyOf"])

    def test_an_epoch_time_is_served_unchanged(self):
        """
        A module may pass a time through which is no ISO string (the old route served `1734080000.5` as it was).
        """
        for time in (1734080000, 1734080000.5):
            with self.subTest(time=time):
                self._put_data("epoch", time=time)
                response = self.client.get("/api/v1/module/data/epoch")
                self.assertEqual(200, response.status_code, response.text)
                served = response.json()["last_data"]["time"]
                self.assertEqual(time, served)
                self.assertIs(type(time), type(served))
                if JSONSCHEMA_AVAILABLE:
                    assert_matches_its_schema(self.client.app.openapi(), "/api/v1/module/data/{id}", "get",
                                              response.json())

    def test_a_bool_is_no_time(self):
        self._put_data("flag", time=True)
        last_data = self.client.get("/api/v1/module/data/flag").json()["last_data"]
        self.assertNotIn("time", last_data)

    @unittest.skipUnless(JSONSCHEMA_AVAILABLE, "jsonschema is not installed.")
    def test_module_data_matches_its_schema(self):
        self._put_odd()
        spec = self.client.app.openapi()
        assert_matches_its_schema(spec, "/api/v1/module/data", "get", self.client.get("/api/v1/module/data").json())
        assert_matches_its_schema(spec, "/api/v1/module/data/{id}", "get",
                                  self.client.get("/api/v1/module/data/odd").json())


class TestModuleCode(ModuleApiTestCase):
    """
    The source code of a module, by its module name - which is not case sensitive.
    """

    def setUp(self):
        super().setUp()
        files = {"outputs.test.collector_1": {"code": "# The collector.\n", "path": "collector_1.py"}}
        for name, answer in (("get_all_module_files", files), ("get_all_custom_module_files", {})):
            patcher = mock.patch.object(utils.plugin_interface, name, return_value=dict(answer))
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_code_is_found_however_the_case_of_the_name_is_written(self):
        for name in ("outputs.test.collector_1", "Outputs.Test.Collector_1"):
            with self.subTest(name=name):
                response = self.client.get(f"/api/v1/module/{name}/code")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"module_name": "outputs.test.collector_1",
                                                   "code": "# The collector.\n"})

    def test_an_unknown_module_has_no_code(self):
        self.assertEqual(self.client.get("/api/v1/module/outputs.test.missing_1/code").status_code, 404)


if __name__ == '__main__':
    unittest.main()
