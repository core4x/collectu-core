"""
The dashboard card of a module: a module declares the type of its card in `card` and shows something with
`show_card`. Every change of what the card shows is counted and announced, so the dashboard sends a card when it
changes rather than reading every card over and over. `latest_data` is the same value, under the name older module
versions and custom modules assign.
"""
import threading
import unittest
from types import SimpleNamespace

# Internal imports.
from modules.base import base
from modules.base.base import AbstractModule


class _Module(AbstractModule):
    pass


class _Card(AbstractModule):
    card = "bar"


def _module(module_id: str = "card") -> _Module:
    return _Module(SimpleNamespace(id=module_id, module_name="processors.dashboard.test", active=True, links=[]))


def _card(configuration=None) -> _Card:
    if configuration is None:
        configuration = SimpleNamespace(id="c1", module_name="processors.dashboard.test", active=True, links=[],
                                        dashboard="Main", name="Line 1", description="d", width=6, height=4,
                                        show_event=True, start_priority=2)
    return _Card(configuration)


class TestCard(unittest.TestCase):

    def setUp(self):
        # Put back as they were: the dashboard listens here for as long as the app runs.
        saved = list(base.CARD_LISTENERS)
        self.addCleanup(base.CARD_LISTENERS.extend, saved)
        self.addCleanup(base.CARD_LISTENERS.clear)
        base.CARD_LISTENERS.clear()

    def test_a_module_declares_no_card_by_default(self):
        self.assertIsNone(_Module.card)
        module = _module()

        self.assertIsNone(module.card_content)
        self.assertEqual(module.card_version, 0)

    def test_show_card_fills_the_common_fields_from_the_configuration(self):
        module = _card()

        module.show_card(points=10, data={"fields": {"v": 1}})

        self.assertEqual(module.card_content, {
            "id": "c1", "type": "bar", "dashboard": "Main", "name": "Line 1", "description": "d", "width": 6,
            "height": 4, "show_event": True, "start_priority": 2, "points": 10, "data": {"fields": {"v": 1}}})

    def test_show_card_leaves_out_what_the_configuration_lacks(self):
        module = _card(SimpleNamespace(id="c1", module_name="processors.dashboard.test", active=True, links=[],
                                       name="n"))

        module.show_card()

        self.assertEqual(module.card_content, {"id": "c1", "type": "bar", "name": "n"})

    def test_a_field_of_the_module_wins_except_id_and_type(self):
        module = _card()

        module.show_card(name="Other", id="x", type="y")

        self.assertEqual((module.card_content["name"], module.card_content["id"], module.card_content["type"]),
                         ("Other", "c1", "bar"))

    def test_every_show_card_is_a_new_dict_and_announced(self):
        module, heard = _card(), []
        base.CARD_LISTENERS.append(heard.append)

        module.show_card(v=1)
        first = module.card_content
        module.show_card(v=1)

        self.assertIsNot(module.card_content, first)
        self.assertEqual((module.card_version, heard), (2, [module, module]))

    def test_clear_card_takes_back_the_content_and_is_announced(self):
        module, heard = _card(), []
        module.show_card(v=1)
        base.CARD_LISTENERS.append(heard.append)

        module.clear_card()

        self.assertIsNone(module.card_content)
        self.assertEqual((module.card_version, heard), (2, [module]))

    def test_latest_data_is_the_card_content_both_ways(self):
        module = _card()

        module.latest_data = {"type": "text"}
        self.assertIs(module.card_content, module.latest_data)
        module.show_card(v=1)

        self.assertIs(module.latest_data, module.card_content)
        self.assertEqual(module.card_version, 2)

    def test_a_module_declaring_latest_data_in_its_class_shows_what_it_assigns(self):
        class _Custom(AbstractModule):
            latest_data = {}

        module, heard = _Custom(SimpleNamespace(id="old", module_name="processors.dashboard.custom", active=True,
                                                links=[])), []
        base.CARD_LISTENERS.append(heard.append)
        self.assertEqual(module.card_content, {})

        module.latest_data = {"id": "old", "type": "bar"}

        self.assertEqual(module.card_content, {"id": "old", "type": "bar"})
        self.assertEqual((module.card_version, heard), (1, [module]))

    def test_show_card_without_a_card_warns_once(self):
        module = _module()

        with self.assertLogs(module.logger, "WARNING") as logged:
            module.show_card(v=1)
            module.show_card(v=2)

        self.assertEqual(len(logged.records), 1)
        self.assertIn("declares no card", logged.output[0])
        self.assertEqual(module.card_content["v"], 2)

    def test_every_assignment_counts(self):
        module = _module()

        module.latest_data = {"type": "text", "value": 1}
        module.latest_data = {"type": "text", "value": 2}

        self.assertEqual(module.card_content, {"type": "text", "value": 2})
        self.assertEqual(module.card_version, 2)

    def test_a_listener_hears_of_every_assignment(self):
        module = _module()
        heard = []
        base.CARD_LISTENERS.append(heard.append)

        module.latest_data = {"type": "text"}

        self.assertEqual(heard, [module])

    def test_a_listener_raising_does_not_keep_the_module_from_showing_its_card(self):
        module = _card()

        def broken(_module):
            raise RuntimeError("broken listener")

        heard = []
        base.CARD_LISTENERS.extend([broken, heard.append])

        with self.assertLogs(module.logger, level="WARNING"):
            module.show_card(v=1)

        self.assertEqual(module.card_content["v"], 1)
        self.assertEqual(heard, [module], "A broken listener does not keep the others from hearing of it.")

    def test_a_change_on_another_thread_is_heard(self):
        module = _card()
        heard = threading.Event()
        base.CARD_LISTENERS.append(lambda _module: heard.set())

        thread = threading.Thread(target=module.show_card, kwargs={"v": 1})
        thread.start()
        thread.join()

        self.assertTrue(heard.is_set())
        self.assertEqual(module.card_version, 1)


if __name__ == "__main__":
    unittest.main()
