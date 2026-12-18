"""
How a module passes data on to the modules it is linked to (AbstractModule._call_links): a copy to each of them, with
the flow it belongs to, and only while both the module and the app are running. What the linked module does with it is
up to its inbox, see test_module_inbox.
"""
import unittest
from types import SimpleNamespace

# Internal imports.
import data_layer
import models
from metrics import Flow, current_flow
from modules.base.base import AbstractModule
from test.helpers import GlobalStateTestCase


class _Module(AbstractModule):
    pass


class _Target:
    """
    A linked module. Records what it receives, with the flow and the sender it comes with.
    """

    def __init__(self, failing: set = None):
        self.active = True
        self.received: list[tuple[models.Data, Flow, str]] = []
        self._failing = failing or set()

    def run(self, data: models.Data, flow: Flow = None, sender: str = None):
        value = data.fields["value"]
        if value in self._failing:
            raise ValueError("Can not process {0}.".format(value))
        self.received.append((data, flow, sender))

    def values(self) -> list:
        return [data.fields["value"] for data, _, _ in self.received]


def _data(value: int, measurement: str = "test") -> models.Data:
    return models.Data(measurement=measurement, fields={"value": value})


class TestCallLinks(GlobalStateTestCase):

    def _source(self, links=("target",), module_id: str = "source", **parameters) -> _Module:
        source = _Module(SimpleNamespace(**{"id": module_id, "module_name": "inputs.test.source_1.variable",
                                            "active": True, "links": list(links), **parameters}))
        self.put(module_id, source)
        self.addCleanup(source.stop)
        return source

    def _target(self, module_id: str = "target", **kwargs) -> _Target:
        target = _Target(**kwargs)
        self.put(module_id, target)
        return target

    def _assert_nothing_forwarded(self, source: _Module, target: _Target):
        self.assertEqual(target.received, [])
        self.assertIsNone(source.last_data)
        self.assertEqual(self.pipeline.data_changes.version, 0)

    def test_each_linked_module_gets_a_copy_of_its_own(self):
        first, second = self._target("first"), self._target("second")
        data = _data(1)

        self._source(links=["first", "second"])._call_links(data)

        received = [first.received[0][0], second.received[0][0]]
        self.assertEqual(received, [data, data])
        self.assertTrue(all(copy is not data for copy in received))
        self.assertIsNot(received[0], received[1])

    def test_the_linked_module_learns_who_sent_the_data(self):
        target = self._target()
        self._source()._call_links(_data(1))
        self.assertEqual(target.received[0][2], "source")

    def test_the_forwarded_data_is_the_last_data_of_the_module(self):
        self._target()
        data, source = _data(1), self._source()
        source._call_links(data)
        self.assertIs(source.last_data, data)

    def test_new_last_data_is_announced_to_whoever_waits_for_it(self):
        self._target()
        source = self._source()

        source._call_links(_data(1))

        self.assertEqual(self.pipeline.data_changes.version, 1)

    def test_nothing_is_forwarded_while_the_module_is_inactive(self):
        target = self._target()
        source = self._source()
        source.active = False
        source._call_links(_data(1))
        self._assert_nothing_forwarded(source, target)

    def test_nothing_is_forwarded_while_the_app_stops(self):
        target = self._target()
        source = self._source()
        data_layer.running = False
        source._call_links(_data(1))
        self._assert_nothing_forwarded(source, target)

    def test_data_without_a_measurement_is_not_forwarded(self):
        target = self._target()
        source = self._source()
        for measurement in ("", "   "):
            source._call_links(_data(1, measurement=measurement))
        self._assert_nothing_forwarded(source, target)

    def test_none_is_not_forwarded(self):
        """
        None is what a processor returns to drop a data object, so a module passing it on forwards nothing instead of
        failing on it.
        """
        target = self._target()
        source = self._source()
        source._call_links(None)
        self._assert_nothing_forwarded(source, target)

    def test_a_module_which_was_removed_forwards_nothing(self):
        """
        A thread outliving the stop of its module can not be killed, but it must not feed data into a configuration
        the module no longer belongs to.
        """
        target = self._target()
        source = self._source()
        del self.pipeline.modules["source"]
        with self.assertLogs(source.logger, level="ERROR"):
            source._call_links(_data(1))
        self.assertEqual(target.received, [])

    def test_a_module_which_was_removed_is_reported_once(self):
        """
        Such a module is stuck in a loop of its own, so it went on passing data on: an error for every data object.
        """
        self._target()
        source = self._source()
        del self.pipeline.modules["source"]

        with self.assertLogs(source.logger, level="ERROR") as logs:
            for value in range(5):
                source._call_links(_data(value))

        self.assertEqual(len(logs.output), 1)
        self.assertIn("Could not find module 'source' (inputs.test.source_1.variable) in its pipeline.", logs.output[0])

    def test_a_module_replaced_by_a_newer_instance_forwards_nothing(self):
        target = self._target()
        source = self._source()
        self.put("source", _Module(source.configuration))
        source._call_links(_data(1))
        self.assertEqual(target.received, [])

    def test_a_link_to_a_module_which_is_gone_is_reported_once(self):
        source = self._source(links=["missing"])
        with self.assertLogs(source.logger, level="ERROR") as logs:
            for value in range(3):
                source._call_links(_data(value))
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Could not find linked module 'missing'", logs.output[0])

    def test_a_link_to_a_module_which_is_back_is_reported_again_once_it_is_gone_again(self):
        source = self._source(links=["target"])
        with self.assertLogs(source.logger, level="ERROR"):
            source._call_links(_data(0))
        self._target()
        source._call_links(_data(1))
        del self.pipeline.modules["target"]
        with self.assertLogs(source.logger, level="ERROR"):
            source._call_links(_data(2))

    def test_a_link_added_while_the_module_runs_is_used_at_once(self):
        first, second = self._target("first"), self._target("second")
        source = self._source(links=["first"])
        source._call_links(_data(0))

        source.configuration.links = ["first", "second"]
        source._call_links(_data(1))

        self.assertEqual((first.values(), second.values()), ([0, 1], [1]))

    def test_a_link_removed_while_the_module_runs_is_left_at_once(self):
        first, second = self._target("first"), self._target("second")
        source = self._source(links=["first", "second"])
        source._call_links(_data(0))

        source.configuration.links = ["first"]
        source._call_links(_data(1))

        self.assertEqual((first.values(), second.values()), ([0, 1], [0]))

    def test_an_inactive_linked_module_is_skipped(self):
        target = self._target()
        target.active = False
        source = self._source()

        source._call_links(_data(0))
        target.active = True
        source._call_links(_data(1))

        self.assertEqual(target.values(), [1])

    def test_an_error_of_a_linked_module_does_not_keep_the_others_from_their_data(self):
        failing, other = self._target("failing", failing={0}), self._target("other")
        source = self._source(links=["failing", "other"])

        with self.assertLogs(source.logger, level="ERROR") as logs:
            source._call_links(_data(0))

        self.assertEqual(other.values(), [0])
        self.assertIn("Can not process 0.", logs.output[0])


class TestFlows(GlobalStateTestCase):
    """
    The flow a data object belongs to travels with it: started by the first module passing it on, and carried on by
    every module passing on what it processes.
    """

    def _module(self, module_id: str, links: list[str]) -> _Module:
        module = _Module(SimpleNamespace(id=module_id, module_name="processors.test.module_1", active=True,
                                         links=links))
        self.put(module_id, module)
        self.addCleanup(module.stop)
        return module

    def test_a_module_passing_on_data_of_no_flow_starts_one(self):
        target = _Target()
        self.put("target", target)

        self._module("source", ["target"])._call_links(_data(1))

        flow = target.received[0][1]
        self.assertEqual((flow.source_id, flow.visited), ("source", frozenset({"source"})))

    def test_the_flow_is_carried_on_from_module_to_module(self):
        target = _Target()
        self.put("target", target)
        started = Flow(source_id="source", started=12.5, visited=frozenset({"source"}))

        token = current_flow.set(started)
        try:
            self._module("hop", ["target"])._call_links(_data(1))
        finally:
            current_flow.reset(token)

        self.assertEqual(target.received[0][1], Flow(source_id="source", started=12.5,
                                                    visited=frozenset({"source", "hop"})))


if __name__ == '__main__':
    unittest.main()
