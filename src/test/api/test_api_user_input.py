"""
Who submitted user input, as told to a module which asks for it - e.g. an approval step recording who approved.
"""
import json
import os
import types
import unittest

# Internal imports.
from test.helpers import GlobalStateTestCase, JSONSCHEMA_AVAILABLE, assert_matches_its_schema

# Third party imports.
from pydantic_core import to_jsonable_python

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "routers", "auth.py")):
        raise ImportError("The interface submodule is not checked out.")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import interface.api_v1.routers.auth as auth
    import interface.api_v1.routers.v1.user_input as user_input
    from interface.api_v1.routers.v1 import api_router

    api_available = True
except ImportError:
    # `interface` is a submodule, which CI does not check out, and FastAPI is among the submodule's requirements
    # rather than this repository's.
    api_available = False


class AsksForTheUser:
    """A module whose store_data takes the user."""

    def __init__(self):
        self.received = []

    def store_data(self, data, user=None):
        self.received.append((data, user))


class DoesNotAsk:
    """A module whose store_data takes the data only, like every module before."""

    def __init__(self):
        self.received = []

    def store_data(self, data):
        self.received.append(data)


class Opaque:
    """A value JSON cannot hold, as a dynamic variable may give a field."""

    def __str__(self):
        return "opaque"


def _field(key, value, **flags) -> types.SimpleNamespace:
    """A field of a user input module's configuration; a flag not given has the module's default."""
    return types.SimpleNamespace(key=key, value=value,
                                 **{"is_field": True, "editable": True, "required": False, "data_type": "str", **flags})


def _user_input(fields, **configuration) -> types.SimpleNamespace:
    """A user input module as the masks read it: its configuration, and a `_dyn` that hands back what it is given."""
    return types.SimpleNamespace(
        configuration=types.SimpleNamespace(module_name="inputs.general.user_input_1.variable", fields=fields,
                                            **configuration),
        _dyn=lambda input_data, data_type=None: input_data)


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestInputMasks(GlobalStateTestCase):
    """
    GET /user_input: the forms of the user input modules, described by a typed model.
    """

    def setUp(self):
        super().setUp()
        os.environ["API_AUTHENTICATION"] = "0"
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.state.pipeline = self.pipeline
        self.client = TestClient(app, base_url="https://testserver")
        self.put("temperature", _user_input(
            [_field("measured", 21.5, required=True, data_type="float"),
             _field("sensor", "pt100", is_field=False, editable=False)],
            name="Temperature", dashboard="Plant", width=4, height=0, dashboard_column=6, dashboard_row=None,
            start_priority=1, active=True, measurement="temperature"))
        # A version of the module predating the card position, the measurement and the required flag of a field.
        self.put("batch", _user_input([types.SimpleNamespace(key="batch", value="", editable=True, data_type="str")],
                                      name="Batch", dashboard="Plant", width=3, height=0, start_priority=0, active=True))
        # Not a user input module: no mask.
        self.put("source", types.SimpleNamespace(
            configuration=types.SimpleNamespace(module_name="inputs.test.source_1.variable")))

    def _masks(self) -> dict[str, dict]:
        response = self.client.get("/api/v1/user_input")
        self.assertEqual(200, response.status_code, response.text)
        return {mask["module_id"]: mask for mask in response.json()}

    def test_the_masks_are_typed(self):
        spec = self.client.app.openapi()
        schema = spec["paths"]["/api/v1/user_input"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual("#/components/schemas/UserInputMask", schema["items"]["$ref"])
        self.assertIn("UserInputField",
                      json.dumps(spec["components"]["schemas"]["UserInputMask"]["properties"]["fields"]))

    def test_the_masks_answer_what_they_did_before(self):
        """
        Key for key what `input_masks` builds: the model adds no key, not even as null.
        """
        expected = to_jsonable_python(user_input.input_masks(self.pipeline))
        self.assertEqual(["temperature", "batch"], [mask["module_id"] for mask in expected])
        self.assertEqual(expected, self.client.get("/api/v1/user_input").json())

    def test_a_mask_predating_the_position_has_none(self):
        """
        The dashboard offers to move a card only if its mask has the position keys - null while it has no position.
        """
        masks = self._masks()
        self.assertNotIn("dashboard_column", masks["batch"])
        self.assertNotIn("dashboard_row", masks["batch"])
        self.assertEqual({"dashboard_column": 6, "dashboard_row": None},
                         {key: masks["temperature"][key] for key in ("dashboard_column", "dashboard_row")})

    def test_a_mask_keeps_its_place_and_width_in_half_columns(self):
        """
        The modules declare both as float: without the column, the dashboard would take the mask for one that can not
        be placed.
        """
        for column, width in ((0.0, 3.0), (1.5, 4.5)):
            with self.subTest(column=column, width=width):
                self.put("half", _user_input([_field("note", "")], name="Half", dashboard="Plant", width=width,
                                             height=0, dashboard_column=column, dashboard_row=2, start_priority=0,
                                             active=True))
                self.assertEqual({"dashboard_column": column, "dashboard_row": 2, "width": width},
                                 {key: self._masks()["half"].get(key)
                                  for key in ("dashboard_column", "dashboard_row", "width")})

    def test_odd_values_do_not_fail_the_masks(self):
        """
        A value JSON cannot hold is served as its str(); a width of the wrong type is left out.
        """
        self.put("odd", _user_input([_field("note", Opaque()), _field(None, 1)], name="Odd", dashboard="Plant",
                                    width="wide", height=0, start_priority=0, active=True))
        odd = self._masks()["odd"]
        self.assertNotIn("width", odd)
        self.assertEqual([{"key": "note", "value": "opaque", "editable": True, "required": False, "type": "str"},
                          {"key": None, "value": 1, "editable": True, "required": False, "type": "str"}],
                         odd["fields"])

    @unittest.skipUnless(JSONSCHEMA_AVAILABLE, "jsonschema is not installed.")
    def test_the_masks_match_their_schema(self):
        self.put("odd", _user_input([_field("note", Opaque())], name="Odd", dashboard="Plant", width="wide",
                                    height=0, start_priority=0, active=True))
        assert_matches_its_schema(self.client.app.openapi(), "/api/v1/user_input", "get",
                                  self.client.get("/api/v1/user_input").json())


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestUserInputUser(GlobalStateTestCase):
    """
    A module asking for the user learns who submitted the data, and one which does not ask is called as before.
    """

    def setUp(self):
        super().setUp()
        os.environ.update({"API_AUTHENTICATION": "1", "APP_ID": "11111111-1111-1111-1111-111111111111"})
        self.app = FastAPI()
        self.app.include_router(api_router, prefix="/api/v1")
        self.app.state.pipeline = self.pipeline
        self.client = TestClient(self.app, base_url="https://testserver")
        self.asks = AsksForTheUser()
        self.does_not_ask = DoesNotAsk()
        self.put("asks", self.asks)
        self.put("does_not_ask", self.does_not_ask)

    def _as(self, caller):
        self.app.dependency_overrides[auth.get_identity] = lambda: caller

    def _send(self, module_id: str):
        response = self.client.post("/api/v1/user_input", json={"module_id": module_id, "measurement": "m",
                                                                 "fields": {"decision": "approved"}, "tags": {}})
        self.assertEqual(response.status_code, 204)

    def test_the_local_administrator(self):
        self._as(auth._identity(username="admin", held=(), unrestricted=True, authentication_required=True))
        self._send("asks")
        data, user = self.asks.received[0]
        self.assertEqual(data.fields, {"decision": "approved"})
        self.assertEqual(user, {"username": "admin", "authenticated": True})

    def test_a_hub_account_is_named_only_where_a_module_needs_it(self):
        self._as(auth._identity(username="max@bau.de", held=("app:read",), unrestricted=False,
                                authentication_required=True, owner_id="owner", hub_token="hub-token"))
        self._send("does_not_ask")
        self._send("asks")
        self.assertEqual(self.asks.received[0][1], {"username": "max@bau.de", "authenticated": True})
        self.assertEqual(len(self.does_not_ask.received), 1)

    def test_a_module_which_takes_no_input_is_named_rather_than_failing(self):
        self._as(auth._identity(username="admin", held=(), unrestricted=True, authentication_required=True))
        self.put("output", types.SimpleNamespace())
        response = self.client.post("/api/v1/user_input", json={"module_id": "output", "measurement": "m",
                                                                 "fields": {}, "tags": {}})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json(), {"detail": "Module output takes no user input."})

    def test_without_authentication_the_user_is_unknown(self):
        self._as(auth._identity(username="", held=(), unrestricted=True, authentication_required=False))
        self._send("asks")
        self.assertEqual(self.asks.received[0][1], {"username": "", "authenticated": False})


if __name__ == "__main__":
    unittest.main()
