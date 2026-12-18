"""
The dashboard stream: the layout of every card. The data of each card comes on a socket of its own
(see `test_api_dashboard_cards.py`).
"""
import asyncio
import dataclasses
import json
import os
import threading
import time
import types
import unittest

# Internal imports.
import data_layer
from models.validations import Range
from modules.base.card import Card, CardSettings
from test.configuration.test_configuration_dashboard_layout import MODULES, PIPELINE
from test.helpers import AppTestCase, GlobalStateTestCase, wait_for

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "routers", "auth.py")):
        raise ImportError("The interface submodule is not checked out.")
    import interface.api_v1.routers.v1.dashboard as dashboard
    import interface.api_v1.routers.v1.streaming as streaming
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from interface.api_v1.routers.v1 import api_router

    api_available = True
except ImportError:
    # `interface` is a submodule, which CI does not check out, and FastAPI is among the submodule's requirements
    # rather than this repository's.
    api_available = False


def visualization(module_id: str, card: str | None = "text", **configuration):
    """
    A dashboard module, as the stream reads it.

    :param module_id: The id of the module.
    :param card: The type of its own card; None for a module without one.
    :param configuration: Parameters of the configuration besides the ones every dashboard module has.
    """
    values = dict(id=module_id, dashboard="Default", width=6, height=4, start_priority=0, active=True,
                  name=module_id, description="")
    values.update(configuration)
    configuration = types.SimpleNamespace(**values)
    return types.SimpleNamespace(configuration=configuration,
                                 cards={module_id: Card(module_id, card, configuration)} if card else {})


def layout_of(*modules) -> list[dict]:
    """
    :returns: The layout of the cards of modules.
    """
    return dashboard.dashboard_layout([card for module in modules for card in module.cards.values()])["modules"]


def run(pipeline, *modules):
    """
    Make the modules the ones running in a pipeline.
    """
    pipeline.modules = {module.configuration.id: module for module in modules}


class Request:
    """
    A connection that stays open for a number of rounds of the stream.

    :param rounds: The rounds after which the client disconnects.
    :param before_round: Called with the number of the round before it runs, to change what is registered.
    """

    def __init__(self, rounds: int, before_round=None):
        self.rounds = rounds
        self.before_round = before_round
        self.round = 0

    async def is_disconnected(self) -> bool:
        if self.round >= self.rounds:
            return True
        if self.before_round is not None:
            self.before_round(self.round)
        self.round += 1
        return False


def records(pipeline, request: Request) -> list[tuple[str, dict]]:
    """
    Everything the stream sends until the client disconnects.

    :param pipeline: The pipeline whose modules the stream shows.
    :param request: The connection.
    :returns: The event name and the parsed payload of each record, in order.
    """

    async def collect():
        return [record async for record in dashboard.dashboard_stream_generator(request, pipeline)]

    parsed = []
    for record in asyncio.run(collect()):
        lines = record.strip().split("\n")
        event = lines[0].removeprefix("event: ")
        payload = "".join(line.removeprefix("data: ") for line in lines[1:])
        parsed.append((event, json.loads(payload)))
    return parsed


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestDashboardLayout(GlobalStateTestCase):
    """
    Every card is known to the dashboard before it has data, and a card of a module that is gone is not.
    """

    def setUp(self):
        super().setUp()
        # One round of the stream is enough to read what it sends, and the tests need several: each round looks
        # at once, as it does for a change nobody announced.
        self.addCleanup(setattr, dashboard, "MIN_INTERVAL_SECONDS", dashboard.MIN_INTERVAL_SECONDS)
        dashboard.MIN_INTERVAL_SECONDS = 0
        self.addCleanup(setattr, streaming, "WAIT_SECONDS", streaming.WAIT_SECONDS)
        streaming.WAIT_SECONDS = 0

    def test_a_module_without_data_is_in_the_layout(self):
        run(self.pipeline, visualization("image", card="image", dashboard="Line 1", width=8, height=6,
                                         start_priority=3, name="Camera", description="The camera."))

        sent = records(self.pipeline, Request(rounds=1))

        self.assertEqual(sent, [("layout", {"modules": [{"id": "image", "dashboard": "Line 1", "type": "image",
                                                         "width": 8, "height": 6, "width_limits": None,
                                                         "height_limits": None, "start_priority": 3, "active": True,
                                                         "name": "Camera", "description": "The camera."}]})])

    def test_a_card_a_module_added_is_in_the_layout_and_can_not_be_placed(self):
        trainer = visualization("ae", card=None)
        trainer.cards["ae-loss"] = Card("ae-loss", "xy_list", CardSettings(dashboard="Training", name="Loss", width=4))
        run(self.pipeline, trainer)

        sent = records(self.pipeline, Request(rounds=1))

        # No position, not even None: the dashboard offers no way to move it, since nothing would keep it.
        self.assertEqual(sent, [("layout", {"modules": [{"id": "ae-loss", "dashboard": "Training", "type": "xy_list",
                                                         "width": 4, "height": 6, "width_limits": [1, 12],
                                                         "height_limits": [1, 50], "start_priority": 0, "active": True,
                                                         "name": "Loss", "description": ""}]})])

    def test_the_stream_sends_no_data_of_a_card(self):
        text = visualization("text")
        text.cards["text"].show(value=1)
        run(self.pipeline, text)

        sent = records(self.pipeline, Request(rounds=3))

        self.assertEqual([event for event, _ in sent], ["layout"])
        self.assertEqual(sent[0][1]["modules"][0]["type"], "text")

    def test_the_type_of_a_card_is_known_before_its_first_data(self):
        self.assertEqual(layout_of(visualization("camera", card="image"))[0]["type"], "image")

    def test_a_module_without_a_card_is_not_in_the_layout(self):
        run(self.pipeline, visualization("source", card=None), visualization("text"))

        sent = records(self.pipeline, Request(rounds=1))

        self.assertEqual([module["id"] for module in sent[0][1]["modules"]], ["text"])

    def test_the_layout_is_sent_again_only_when_it_changes(self):
        image = visualization("image")
        text = visualization("text")
        run(self.pipeline, image, text)

        def before_round(number: int):
            if number == 2:
                # The text module is removed from the configuration.
                del self.pipeline.modules["text"]

        sent = records(self.pipeline, Request(rounds=4, before_round=before_round))

        layouts = [[module["id"] for module in payload["modules"]] for event, payload in sent if event == "layout"]
        self.assertEqual(layouts, [["image", "text"], ["image"]])

    def test_a_change_of_the_pipeline_is_sent_at_once(self):
        """
        Not with the next look the stream takes anyway, half a minute later here: the pipeline tells it.
        """
        streaming.WAIT_SECONDS = 30
        run(self.pipeline, visualization("image"), visualization("text"))

        async def two_layouts() -> list[str]:
            sent = []
            async for record in dashboard.dashboard_stream_generator(Request(rounds=10), self.pipeline):
                sent.append(record)
                if len(sent) == 2:
                    return sent
                threading.Timer(0.05, self.pipeline._forget_module, args=("text",)).start()

        started = time.monotonic()
        sent = asyncio.run(asyncio.wait_for(two_layouts(), timeout=10))

        self.assertLess(time.monotonic() - started, 5)
        layouts = [[module["id"] for module in json.loads(record.split("data: ", 1)[1])["modules"]] for record in sent]
        self.assertEqual(layouts, [["image", "text"], ["image"]])

    def test_an_empty_dashboard_still_gets_a_layout(self):
        # So the cards of a configuration that had dashboard modules are dropped by a dashboard still showing them.
        self.assertEqual(records(self.pipeline, Request(rounds=1)), [("layout", {"modules": []})])

    def test_a_module_without_a_height_is_laid_out_without_one(self):
        module = visualization("old")
        del module.configuration.height

        self.assertIsNone(layout_of(module)[0]["height"])

    def test_a_card_placed_by_the_user_is_laid_out_where_it_was_placed(self):
        modules = layout_of(visualization("text", dashboard_column=6, dashboard_row=2),
                            visualization("free", dashboard_column=None, dashboard_row=None))
        placed = {module["id"]: (module["dashboard_column"], module["dashboard_row"]) for module in modules}

        self.assertEqual(placed, {"text": (6, 2), "free": (None, None)})

    def test_a_version_of_a_module_which_cannot_be_placed_says_so_by_sending_no_position(self):
        # It predates the position: the dashboard places its card by its priority, and offers no way to move it.
        modules = layout_of(visualization("old"))

        self.assertNotIn("dashboard_column", modules[0])
        self.assertNotIn("dashboard_row", modules[0])

    def test_a_card_may_be_resized_as_far_as_its_module_allows(self):
        @dataclasses.dataclass
        class Configuration:
            id: str = "chart"
            width: int = dataclasses.field(default=6, metadata=dict(validate=Range(min=1, max=12, exclusive=False)))
            height: int = dataclasses.field(default=4, metadata=dict(validate=Range(min=0, max=13)))
            start_priority: int = 0
            active: bool = True
            name: str = ""
            description: str = ""

        modules = dashboard.dashboard_layout([Card("chart", "bar", Configuration())])["modules"]

        self.assertEqual((modules[0]["width_limits"], modules[0]["height_limits"]), ([1, 12], [1, 12]))

    def test_a_card_without_a_range_has_no_limits(self):
        @dataclasses.dataclass
        class Configuration:
            id: str = "chart"
            width: int = 6

        self.assertEqual(dashboard.size_limits(Configuration(), "width"), None)
        self.assertEqual(dashboard.size_limits(Configuration(), "height"), None)

    def test_an_inactive_module_is_laid_out_as_inactive(self):
        # Registered all the same, but it never runs: the dashboard must not wait for its data.
        modules = layout_of(visualization("on"), visualization("off", active=False))

        self.assertEqual([(module["id"], module["active"]) for module in modules], [("on", True), ("off", False)])


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestUpdateLayout(AppTestCase):
    """
    PUT /dashboard/layout: cards are moved and resized, and the layout is saved.
    """

    def setUp(self):
        super().setUp()
        os.environ["API_AUTHENTICATION"] = "0"
        data_layer.registered_modules.update(MODULES)
        self.create_pipeline()
        self.assertEqual(self.pipeline.load(json.dumps(PIPELINE)), {})
        self.assertTrue(wait_for(lambda: self.instance("gauge").starts == 1))
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.state.pipeline = self.pipeline
        self.client = TestClient(app, base_url="https://testserver")

    def test_the_cards_are_moved_and_the_stream_follows(self):
        response = self.client.put("/api/v1/dashboard/layout", json={"cards": [
            {"id": "gauge", "dashboard_column": 4, "dashboard_row": 0, "width": 8, "height": 6},
            {"id": "old", "width": 4}]})

        self.assertEqual(response.status_code, 204)
        layout = dashboard.dashboard_layout(self.pipeline.cards())
        modules = {module["id"]: module for module in layout["modules"]}
        self.assertEqual((modules["gauge"]["dashboard_column"], modules["gauge"]["height"]), (4, 6))
        self.assertEqual(modules["gauge"]["height_limits"], [1, 12])
        self.assertEqual((modules["old"]["width"], modules["old"]["height"]), (4, None))
        self.assertNotIn("dashboard_column", modules["old"])
        self.assertEqual(self.instance("gauge").starts, 1, "Moving a card does not restart its module.")

    def test_a_position_of_null_is_removed_while_a_parameter_left_out_is_kept(self):
        self.client.put("/api/v1/dashboard/layout", json={"cards": [
            {"id": "gauge", "dashboard_column": 4, "dashboard_row": 0, "height": 6}]})

        response = self.client.put("/api/v1/dashboard/layout", json={"cards": [
            {"id": "gauge", "dashboard_column": None, "dashboard_row": None}]})

        self.assertEqual(response.status_code, 204)
        configuration = self.instance("gauge").configuration
        self.assertEqual((configuration.dashboard_column, configuration.height), (None, 6))

    def test_an_input_mask_is_moved_and_lists_where_it_is(self):
        response = self.client.put("/api/v1/dashboard/layout", json={"cards": [
            {"id": "mask", "dashboard_column": 0, "dashboard_row": 4}]})

        self.assertEqual(response.status_code, 204)
        masks = self.client.get("/api/v1/user_input").json()
        self.assertEqual((masks[0]["dashboard_column"], masks[0]["dashboard_row"]), (0, 4))
        self.assertEqual(masks[0]["height_limits"], [0, 12])

    def test_a_refused_card_is_reported_under_its_module(self):
        response = self.client.put("/api/v1/dashboard/layout", json={"cards": [
            {"id": "gauge", "dashboard_column": 0, "dashboard_row": 0},
            {"id": "old", "height": 3}]})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], [{"loc": ["body", "old"], "type": "value_error",
                                                      "msg": "The module does not declare 'height'. A newer version "
                                                             "of it may: update the module to place or resize its "
                                                             "card."}])
        self.assertIsNone(self.instance("gauge").configuration.dashboard_column)

    def test_only_numbers_and_known_parameters_are_taken(self):
        for card in ({"id": "gauge", "width": "4"}, {"id": "gauge", "width": True}, {"id": "gauge", "colour": "red"}):
            with self.subTest(card=card):
                response = self.client.put("/api/v1/dashboard/layout", json={"cards": [card]})
                self.assertEqual(response.status_code, 422)

    def test_a_card_spans_half_columns(self):
        response = self.client.put("/api/v1/dashboard/layout", json={"cards": [{"id": "gauge", "width": 4.5}]})

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.instance("gauge").configuration.width, 4.5)
        self.assertEqual(self.client.put("/api/v1/dashboard/layout", json={"cards": [
            {"id": "gauge", "width": 4.25}]}).status_code, 400)

    def test_some_card_has_to_be_given(self):
        self.assertEqual(self.client.put("/api/v1/dashboard/layout", json={"cards": []}).status_code, 422)


if __name__ == "__main__":
    unittest.main()
