"""
The dashboard cards of a module: a module declares the type of its own card in `card` and shows something with
`show_card`, and adds further ones with `add_card`. Every change of what a card shows is counted and announced, so the
dashboard sends a card when it changes rather than reading every card over and over.
"""
import threading
import unittest
from types import SimpleNamespace

# Internal imports.
from modules.base import card as card_module
from modules.base.base import AbstractModule
from models.validations import ValidationError
from modules.base.card import CARD_TYPES, INPUT_CARD_TYPES, CardSettings
from pipeline import Pipeline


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


class _CardTestCase(unittest.TestCase):

    def setUp(self):
        # Put back as they were: the dashboard listens here for as long as the app runs.
        saved = list(card_module.CARD_LISTENERS)
        self.addCleanup(card_module.CARD_LISTENERS.extend, saved)
        self.addCleanup(card_module.CARD_LISTENERS.clear)
        card_module.CARD_LISTENERS.clear()


class TestOwnCard(_CardTestCase):

    def test_a_module_declares_no_card_by_default(self):
        self.assertIsNone(_Module.card)
        module = _module()

        self.assertEqual(module.cards, {})
        self.assertIsNone(module.own_card)
        self.assertIsNone(module.card_content)

    def test_a_module_declaring_a_card_has_it_before_it_shows_anything(self):
        module = _card()

        self.assertEqual(module.cards, {"c1": module.own_card})
        self.assertEqual((module.own_card.id, module.own_card.type, module.own_card.version), ("c1", "bar", 0))
        self.assertIs(module.own_card.settings, module.configuration)
        self.assertIsNone(module.card_content)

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
        card_module.CARD_LISTENERS.append(heard.append)

        module.show_card(v=1)
        first = module.card_content
        module.show_card(v=1)

        self.assertIsNot(module.card_content, first)
        self.assertEqual((module.own_card.version, heard), (2, [module.own_card, module.own_card]))

    def test_clear_card_takes_back_the_content_and_is_announced(self):
        module, heard = _card(), []
        module.show_card(v=1)
        card_module.CARD_LISTENERS.append(heard.append)

        module.clear_card()

        self.assertIsNone(module.card_content)
        self.assertEqual((module.own_card.version, heard), (2, [module.own_card]))

    def test_show_card_without_a_card_warns_once(self):
        module = _module()

        with self.assertLogs(module.logger, "WARNING") as logged:
            module.show_card(v=1)
            module.show_card(v=2)

        self.assertEqual(len(logged.records), 1)
        self.assertIn("declares no card", logged.output[0])
        self.assertIsNone(module.card_content)

    def test_clear_card_without_a_card_does_nothing(self):
        module = _module()

        module.clear_card()

        self.assertIsNone(module.card_content)

    def test_a_listener_raising_does_not_keep_the_module_from_showing_its_card(self):
        module = _card()

        def broken(_module):
            raise RuntimeError("broken listener")

        heard = []
        card_module.CARD_LISTENERS.extend([broken, heard.append])

        with self.assertLogs(card_module.logger, level="WARNING") as logs:
            module.show_card(v=1)

        self.assertIn("A listener of the card {0} failed: broken listener".format(module.own_card.describe()),
                      logs.output[0])
        self.assertEqual(module.card_content["v"], 1)
        self.assertEqual(heard, [module.own_card], "A broken listener does not keep the others from hearing of it.")

    def test_a_change_on_another_thread_is_heard(self):
        module = _card()
        heard = threading.Event()
        card_module.CARD_LISTENERS.append(lambda _card: heard.set())

        thread = threading.Thread(target=module.show_card, kwargs={"v": 1})
        thread.start()
        thread.join()

        self.assertTrue(heard.is_set())
        self.assertEqual(module.own_card.version, 1)


    def test_a_module_declaring_an_unknown_card_runs_with_a_warning(self):
        # A module of the hub may be newer than the Core. It still does its work, the dashboard just can not draw it.
        class Newer(AbstractModule):
            card = "hologram"

        with self.assertLogs("collectu", "WARNING") as logged:
            module = Newer(_card().configuration)
            module.show_card(v=1)

        self.assertEqual(len(logged.records), 1)
        self.assertIn("'hologram'", logged.output[0])
        self.assertEqual((module.own_card.type, module.card_content["v"]), ("hologram", 1))

    def test_a_module_declaring_a_known_card_gives_no_warning(self):
        with self.assertNoLogs("collectu", "WARNING"):
            _card()


class TestAddedCards(_CardTestCase):
    """
    The cards a module adds while it runs, beside its own one or without having one.
    """

    def test_an_added_card_shows_its_settings_and_what_it_is_given(self):
        module = _module("ae")

        card = module.add_card("loss", type="xy_list", dashboard="Training", name="Loss", width=4)
        card.show(y_keys=["loss"])

        self.assertEqual(card.content, {
            "id": "ae-loss", "type": "xy_list", "dashboard": "Training", "name": "Loss", "description": "", "width": 4,
            "height": 6, "show_event": True, "start_priority": 0, "y_keys": ["loss"]})

    def test_a_module_has_its_added_cards_beside_its_own(self):
        module = _card()

        added = [module.add_card(key, type="text") for key in ("a", "b")]

        self.assertEqual(list(module.cards.values()), [module.own_card, *added])
        self.assertIsNone(module.card_content, "An added card is not the own one.")

    def test_adding_a_card_again_replaces_it(self):
        module = _module("ae")
        module.add_card("loss", type="text", name="Old").show(v=1)

        card = module.add_card("loss", type="xy_list", name="New")

        self.assertEqual(module.cards, {"ae-loss": card})
        self.assertEqual((card.type, card.settings, card.content), ("xy_list", CardSettings(name="New"), None))

    def test_an_unknown_setting_is_refused(self):
        with self.assertRaises(TypeError):
            _module().add_card("loss", type="text", colour="red")

    def test_a_wrong_setting_is_refused(self):
        module = _module("ae")
        for setting, message in (({"width": 0}, "'width'"), ({"width": 12.5}, "'width'"), ({"width": "wide"}, "width"),
                                 ({"height": 0}, "'height'"), ({"height": 51}, "'height'"),
                                 ({"height": 2.5}, "height"), ({"width": None}, "width"),
                                 ({"dashboard": None}, "dashboard"), ({"show_event": "maybe"}, "show_event"),
                                 ({"start_priority": "first"}, "start_priority")):
            with self.subTest(setting), self.assertRaises(ValidationError) as raised:
                module.add_card("loss", type="text", **setting)
            self.assertIn(message, raised.exception.args[0][0])
        self.assertEqual(module.cards, {}, "A refused card is not added.")

    def test_the_limits_of_the_size_are_allowed(self):
        for setting in ({"width": 1}, {"width": 4.5}, {"width": 12}, {"height": 1}, {"height": 50}):
            with self.subTest(setting):
                _module().add_card("loss", type="text", **setting)

    def test_a_refused_card_keeps_the_one_it_would_replace(self):
        module = _module("ae")
        card = module.add_card("loss", type="text")

        with self.assertRaises(ValidationError):
            module.add_card("loss", type="text", width=13)

        self.assertEqual(module.cards, {"ae-loss": card})

    def test_an_unknown_type_is_refused_naming_the_possible_ones(self):
        module = _module("ae")

        with self.assertRaises(ValidationError) as raised:
            module.add_card("loss", type="xylist")

        message = raised.exception.args[0][0]
        self.assertIn("'xylist'", message)
        self.assertIn("'xy_list'", message)
        self.assertNotIn("'button'", message, "It could not be added either.")
        self.assertEqual(module.cards, {})

    def test_a_card_taking_input_is_refused(self):
        # What a user enters is sent to the module with the id of the card, and there is none.
        for card_type in sorted(INPUT_CARD_TYPES):
            with self.subTest(card_type), self.assertRaises(ValidationError) as raised:
                _module().add_card("ask", type=card_type)
            self.assertIn("takes input", raised.exception.args[0][0])

    def test_every_other_type_can_be_added(self):
        module = _module("ae")

        for card_type in CARD_TYPES - INPUT_CARD_TYPES:
            self.assertEqual(module.add_card(card_type, type=card_type).type, card_type)

    def test_every_change_of_an_added_card_is_announced(self):
        heard = []
        card_module.CARD_LISTENERS.append(heard.append)

        card = _module().add_card("loss", type="text")
        card.show(v=1)
        card.clear()

        self.assertEqual((card.content, card.version, heard), (None, 2, [card, card]))


class TestCardsOfThePipeline(_CardTestCase):

    def setUp(self):
        super().setUp()
        self.pipeline = Pipeline()

    def put(self, module: AbstractModule) -> AbstractModule:
        module.pipeline = self.pipeline
        self.pipeline.modules[module.configuration.id] = module
        return module

    def test_the_cards_are_those_of_all_modules(self):
        chart, trainer = self.put(_card()), self.put(_module("ae"))

        loss = trainer.add_card("loss", type="xy_list")

        self.assertEqual(self.pipeline.cards(), [chart.own_card, loss])

    def test_a_card_is_found_by_its_id(self):
        chart, trainer = self.put(_card()), self.put(_module("ae"))
        loss = trainer.add_card("loss", type="xy_list")

        self.assertIs(self.pipeline.card("c1"), chart.own_card)
        self.assertIs(self.pipeline.card("ae-loss"), loss)
        self.assertIsNone(self.pipeline.card("ae"), "A module without a card of its own.")
        self.assertIsNone(self.pipeline.card("missing"))

    def test_adding_a_card_is_a_change_of_the_pipeline(self):
        trainer = self.put(_module("ae"))
        before = self.pipeline.changes.version

        trainer.add_card("loss", type="xy_list")

        self.assertEqual(self.pipeline.changes.version, before + 1)

    def test_the_added_cards_go_with_their_module(self):
        self.put(_module("ae")).add_card("loss", type="xy_list")

        self.pipeline._forget_module("ae")

        self.assertEqual(self.pipeline.cards(), [])
        self.assertIsNone(self.pipeline.card("ae-loss"))

    def test_an_added_card_can_not_be_placed_by_the_user(self):
        self.put(_module("ae")).add_card("loss", type="xy_list")

        self.assertIn("ae-loss", self.pipeline.update_dashboard_layout([{"id": "ae-loss", "width": 4}]))


if __name__ == "__main__":
    unittest.main()
