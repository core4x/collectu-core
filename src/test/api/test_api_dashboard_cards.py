"""
Every dashboard card on a WebSocket of its own: a card that cannot keep up skips its own outdated frames, and holds up
no other card.
"""
import asyncio
import json
import os
import struct
import unittest
import urllib.parse
from types import SimpleNamespace
from unittest import mock

# Internal imports.
from modules.base.base import AbstractModule
from modules.base.card import Card
from test.helpers import GlobalStateTestCase

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

try:
    if not os.path.isfile(os.path.join(SRC, "interface", "api_v1", "dashboard_cards.py")):
        raise ImportError("The interface submodule is not checked out.")
    import interface.api_v1.dashboard_cards as dashboard_cards
    import interface.api_v1.routers.v1.dashboard as dashboard
    from interface.api_v1.origins import origin_allowed
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.testclient import WebSocketDenialResponse
    from starlette.websockets import WebSocketDisconnect

    from interface.api_v1.routers.v1 import api_router

    api_available = True
except ImportError:
    api_available = False


class _CardTestCase(GlobalStateTestCase):
    """
    Runs each test with modules showing a card, made by `card`.
    """

    def card(self, module_id: str, content: dict | None = None, card_type: str = "text") -> Card:
        """
        The own card of a running module whose class declares one of `card_type`, showing `content` if it is given.
        """
        module_class = type("_Card", (AbstractModule,), {"card": card_type})
        module = module_class(SimpleNamespace(id=module_id, module_name="processors.dashboard.test", active=True,
                                              links=[], dashboard="Robot", width=4, height=3, start_priority=0,
                                              name=module_id, description=""))
        if content is not None:
            module.own_card.content = content
        self.put(module_id, module)
        return module.own_card


def header(frame: bytes) -> dict:
    (length,) = struct.unpack_from("<I", frame, 0)
    return json.loads(frame[4:4 + length].decode("utf-8"))


class FakeSocket:
    """
    The side of a WebSocket `serve_card` uses, with the page played by the test.
    """

    def __init__(self):
        self.sent: asyncio.Queue[bytes] = asyncio.Queue()
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed: int | None = None

    async def send_bytes(self, data: bytes):
        await self.sent.put(data)

    async def receive_text(self) -> str:
        message = await self.incoming.get()
        if message is None:
            raise WebSocketDisconnect(code=1000)
        return message

    async def close(self, code: int = 1000, reason: str | None = None):
        self.closed = code

    def say(self, **message):
        self.incoming.put_nowait(json.dumps(message))

    async def frame(self, timeout: float = 2) -> dict:
        return header(await asyncio.wait_for(self.sent.get(), timeout))

    async def nothing(self, timeout: float = 0.2) -> bool:
        try:
            await asyncio.wait_for(self.sent.get(), timeout)
        except asyncio.TimeoutError:
            return True
        return False


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestServeCard(_CardTestCase):

    def run_page(self, module_id: str, page):
        """
        Serve a card to a page, played by `page(socket)`, until it is done.
        """

        async def scenario():
            socket = FakeSocket()
            served = asyncio.create_task(dashboard_cards.serve_card(socket, self.pipeline, module_id))
            try:
                await page(socket)
            finally:
                socket.incoming.put_nowait(None)
                await asyncio.wait_for(served, 2)
            return socket

        return asyncio.run(scenario())

    def test_a_card_which_can_not_be_sent_is_named_in_the_log(self):
        self.card("camera", {"type": "text", "value": 1})
        socket = FakeSocket()
        socket.send_bytes = mock.AsyncMock(side_effect=RuntimeError("gone"))

        with self.assertLogs(dashboard_cards.logger, level="DEBUG") as logs:
            asyncio.run(asyncio.wait_for(dashboard_cards.serve_card(socket, self.pipeline, "camera"), 2))

        self.assertIn("The card 'camera' (processors.dashboard.test, 'camera') is no longer sent: gone",
                      "\n".join(logs.output))

    def test_the_first_frame_carries_the_private_keys_and_later_ones_do_not(self):
        camera = self.card("camera", {"type": "text", "value": 1, "_history": [1, 2]})

        async def page(socket):
            first = await socket.frame()
            self.assertEqual(first["payload"]["_history"], [1, 2])
            socket.say(ack=first["version"])
            camera.content = {"type": "text", "value": 2, "_history": [1, 2, 3]}
            second = await socket.frame()
            self.assertEqual(second["payload"], {"type": "text", "value": 2})

        self.run_page("camera", page)

    def test_no_more_than_two_frames_wait_for_their_ack(self):
        camera = self.card("camera", {"type": "text", "value": 1})

        async def page(socket):
            await socket.frame()
            camera.content = {"type": "text", "value": 2}
            await socket.frame()
            camera.content = {"type": "text", "value": 3}
            self.assertTrue(await socket.nothing(), "A third frame went out before the first was drawn.")

        self.run_page("camera", page)

    def test_an_ack_releases_the_newest_frame_skipping_those_between(self):
        camera = self.card("camera", {"type": "text", "value": 1})

        async def page(socket):
            first = await socket.frame()
            camera.content = {"type": "text", "value": 2}
            await socket.frame()
            for value in (3, 4, 5):
                camera.content = {"type": "text", "value": value}
            socket.say(ack=first["version"])
            self.assertEqual((await socket.frame())["payload"]["value"], 5)

        self.run_page("camera", page)

    def test_a_paused_card_is_sent_nothing_and_resuming_sends_the_newest(self):
        camera = self.card("camera", {"type": "text", "value": 1})

        async def page(socket):
            first = await socket.frame()
            socket.say(paused=True, ack=first["version"])
            await asyncio.sleep(0.05)
            camera.content = {"type": "text", "value": 2}
            self.assertTrue(await socket.nothing())
            camera.content = {"type": "text", "value": 3}
            socket.say(paused=False)
            self.assertEqual((await socket.frame())["payload"]["value"], 3)

        self.run_page("camera", page)

    def test_a_card_no_module_shows_is_closed_with_4404(self):
        async def page(socket):
            await asyncio.sleep(0.05)

        self.assertEqual(self.run_page("missing", page).closed, 4404)

    def test_a_card_whose_module_goes_away_is_closed_with_4404(self):
        camera = self.card("camera", {"type": "text", "value": 1})

        async def page(socket):
            await socket.frame()
            # What a module's going away looks like to the socket: no assignment, just gone. It is noticed with the
            # next check.
            del self.pipeline.modules["camera"]
            for _ in range(40):
                if socket.closed is not None:
                    break
                await asyncio.sleep(0.05)

        with mock.patch.object(dashboard_cards, "CHECK_INTERVAL_SECONDS", 0.05):
            self.assertEqual(self.run_page("camera", page).closed, 4404)

    def test_a_module_restarted_under_the_same_id_is_followed(self):
        old = self.card("camera", {"type": "text", "value": 1})

        async def page(socket):
            first = await socket.frame()
            socket.say(ack=first["version"])
            del self.pipeline.modules["camera"]
            new = self.card("camera")
            new.content = {"type": "text", "value": 2}
            self.assertEqual((await socket.frame())["payload"]["value"], 2)
            self.assertIsNone(socket.closed)

        self.run_page("camera", page)

    def test_a_card_a_module_added_is_sent_until_its_module_goes_away(self):
        self.card("camera")
        added = self.pipeline.modules["camera"].add_card("faces", type="text")

        async def page(socket):
            added.show(value=1)
            first = await socket.frame()
            self.assertEqual((first["payload"]["id"], first["payload"]["value"]), ("camera-faces", 1))
            del self.pipeline.modules["camera"]
            for _ in range(40):
                if socket.closed is not None:
                    break
                await asyncio.sleep(0.05)

        with mock.patch.object(dashboard_cards, "CHECK_INTERVAL_SECONDS", 0.05):
            self.assertEqual(self.run_page("camera-faces", page).closed, 4404)

    def test_a_card_added_again_is_followed(self):
        self.card("camera")
        module = self.pipeline.modules["camera"]
        module.add_card("faces", type="text").show(value=1)

        async def page(socket):
            first = await socket.frame()
            socket.say(ack=first["version"])
            module.add_card("faces", type="text").show(value=2)
            second = await socket.frame()
            self.assertEqual(second["payload"]["value"], 2)
            self.assertGreater(second["version"], first["version"])

        self.run_page("camera-faces", page)

    def test_an_unchanged_picture_is_not_sent_again(self):
        camera = self.card("camera", {"type": "text", "value": 1})

        async def page(socket):
            first = await socket.frame()
            socket.say(ack=first["version"])
            camera.content = {"type": "text", "value": 1}
            self.assertTrue(await socket.nothing())

        self.run_page("camera", page)

    def test_a_module_changing_its_data_in_place_is_noticed_with_the_next_check(self):
        camera = self.card("camera", {"type": "text", "value": 1})

        async def page(socket):
            first = await socket.frame()
            socket.say(ack=first["version"])
            # No assignment, so nothing is announced.
            camera.content["value"] = 2
            self.assertEqual((await socket.frame(timeout=1))["payload"]["value"], 2)

        with mock.patch.object(dashboard_cards, "CHECK_INTERVAL_SECONDS", 0.05):
            self.run_page("camera", page)

    def test_two_pages_cost_one_encode_per_change(self):
        camera = self.card("camera", {"type": "text", "value": 1})
        before = dashboard_cards.REGISTRY.encodes

        async def scenario():
            pages = [FakeSocket(), FakeSocket()]
            served = [asyncio.create_task(dashboard_cards.serve_card(socket, self.pipeline, "camera")) for socket in pages]
            for socket in pages:
                socket.say(ack=(await socket.frame())["version"])
            camera.content = {"type": "text", "value": 2}
            for socket in pages:
                await socket.frame()
            for socket in pages:
                socket.incoming.put_nowait(None)
            await asyncio.wait_for(asyncio.gather(*served), 2)

        asyncio.run(scenario())
        # The first frame, with the private keys, and the change, without them.
        self.assertEqual(dashboard_cards.REGISTRY.encodes - before, 2)


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestCardEndpoint(_CardTestCase):

    def setUp(self):
        super().setUp()
        os.environ["API_AUTHENTICATION"] = "0"
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        app.state.pipeline = self.pipeline
        self.client = TestClient(app)

    def test_a_card_is_sent_on_its_own_socket(self):
        self.card("camera", {"type": "text", "value": 1})

        with self.client.websocket_connect("/api/v1/dashboard/cards/camera") as socket:
            frame = header(socket.receive_bytes())

        self.assertEqual(frame["payload"], {"type": "text", "value": 1})

    def test_the_key_of_an_added_card_may_be_any_text(self):
        self.card("camera")
        self.pipeline.modules["camera"].add_card("belt 1/speed in m/s", type="text").show(value=1)

        with self.client.websocket_connect("/api/v1/dashboard/cards/" +
                                           urllib.parse.quote("camera-belt 1/speed in m/s", safe="")) as socket:
            frame = header(socket.receive_bytes())

        self.assertEqual(frame["payload"]["id"], "camera-belt 1/speed in m/s")

    def test_without_a_token_the_socket_is_closed_with_4401(self):
        os.environ["API_AUTHENTICATION"] = "1"
        self.card("camera", {"type": "text", "value": 1})

        with self.client.websocket_connect("/api/v1/dashboard/cards/camera") as socket:
            with self.assertRaises(WebSocketDisconnect) as closed:
                socket.receive_bytes()

        self.assertEqual(closed.exception.code, 4401)

    def test_a_page_of_another_origin_is_refused(self):
        self.card("camera", {"type": "text", "value": 1})

        with self.assertRaises((WebSocketDisconnect, WebSocketDenialResponse)):
            with self.client.websocket_connect("/api/v1/dashboard/cards/camera",
                                               headers={"origin": "http://elsewhere.example"}) as socket:
                socket.receive_bytes()


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestOrigins(unittest.TestCase):

    def test_a_client_that_names_no_origin_is_no_page_and_allowed(self):
        self.assertTrue(origin_allowed(None, "core:8181"))

    def test_the_cores_own_pages_are_allowed(self):
        self.assertTrue(origin_allowed("http://192.168.1.20:8181", "192.168.1.20:8181"))

    def test_the_development_servers_are_allowed(self):
        with mock.patch.dict(os.environ, {"CORS_ORIGINS": ""}):
            self.assertTrue(origin_allowed("http://localhost:5174", "core:8181"))

    def test_another_site_is_refused(self):
        with mock.patch.dict(os.environ, {"CORS_ORIGINS": ""}):
            self.assertFalse(origin_allowed("http://elsewhere.example", "core:8181"))
            # Same host, other port: another site's page on the same machine.
            self.assertFalse(origin_allowed("http://core:9000", "core:8181"))

    def test_the_configured_pattern_is_allowed(self):
        with mock.patch.dict(os.environ, {"CORS_ORIGINS": "", "CORS_ORIGIN_REGEX": r"https?://plant-\d+:\d+"}):
            self.assertTrue(origin_allowed("http://plant-7:8181", "core:8181"))


@unittest.skipUnless(api_available, "The interface submodule or FastAPI is not available.")
class TestCardTypesInTheLayout(_CardTestCase):

    def test_the_layout_names_the_type_each_card_declares_before_its_first_data(self):
        self.card("camera", card_type="image")
        self.card("chart", {"type": "bar"}, card_type="bar")

        layout = dashboard.dashboard_layout(self.pipeline.cards())

        self.assertEqual([(module["id"], module["type"]) for module in layout["modules"]],
                         [("camera", "image"), ("chart", "bar")])


if __name__ == "__main__":
    unittest.main()
