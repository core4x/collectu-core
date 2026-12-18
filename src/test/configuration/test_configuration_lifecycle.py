"""
Running a configuration: the order modules are started and stopped in, data flowing through a pipeline, starting and
stopping single modules, and changing the configuration while it runs.
"""
import asyncio
import json
import threading
import time
import unittest
from dataclasses import dataclass, field
from typing import Any, Optional
from unittest import mock

# Internal imports.
import data_layer
import models
from pipeline import Pipeline
from modules.base.processors.base import AbstractProcessorModule
from metrics import metrics_registry
from test.helpers import (TIMEOUT, AppTestCase, Client, ClientTag, Collector, GlobalStateTestCase,
                          module_config, wait_for)

PIPELINE: list[dict] = [
    module_config("client", "inputs.test.client_1", host="plc-7"),
    module_config("tag", "inputs.test.client_1.tag", input_module="client", is_tag=True, is_field=False,
                  links=["multiplier"]),
    module_config("source", "inputs.test.source_1.variable", links=["tag"]),
    module_config("multiplier", "processors.test.multiplier_1", links=["collector"]),
    module_config("collector", "outputs.test.collector_1"),
]
"""A source whose data is tagged with the host of a client, multiplied and stored."""


def _created(create_module: mock.Mock) -> list[str]:
    """
    :param create_module: The mock standing in for Pipeline._create_module.
    :returns: The ids of the modules it was asked to create, in order.
    """
    return [(call.kwargs.get("module_config") or call.args[0]).id for call in create_module.call_args_list]


class TestStartAndStopOrder(AppTestCase):
    """
    Modules are started from the end of a pipeline to its beginning, so nothing produces data before the modules it
    is sent to exist - and stopped the other way round.
    """

    def setUp(self):
        super().setUp()
        self.create_pipeline()

    def test_modules_are_created_in_the_order_of_their_types(self):
        content = [module_config("source", "inputs.test.source_1.variable", links=["tag"]),
                   module_config("tag", "inputs.test.client_1.tag", input_module="client", links=["multiplier"]),
                   module_config("client", "inputs.test.client_1"),
                   module_config("multiplier", "processors.test.multiplier_1", links=["collector"]),
                   module_config("collector", "outputs.test.collector_1", buffered=True),
                   module_config("buffer", "outputs.test.buffer_1", is_buffer=True)]

        with mock.patch.object(Pipeline, "_create_module") as create_module:
            self.assertEqual(self.pipeline.load(json.dumps(content)), {})

        self.assertEqual(_created(create_module), ["buffer", "collector", "multiplier", "client", "tag", "source"])

    def test_a_higher_start_priority_starts_first_within_a_type(self):
        content = [module_config("low", "outputs.test.collector_1", start_priority=1),
                   module_config("default", "outputs.test.collector_1"),
                   module_config("high", "outputs.test.collector_1", start_priority=5),
                   module_config("source", "inputs.test.source_1.variable", start_priority=9,
                                 links=["low", "default", "high"])]

        with mock.patch.object(Pipeline, "_create_module") as create_module:
            self.assertEqual(self.pipeline.load(json.dumps(content)), {})

        self.assertEqual(_created(create_module), ["high", "low", "default", "source"],
                         "Outputs before inputs, whatever their priority.")

    def test_a_negative_start_priority_starts_after_the_regular_order(self):
        content = [module_config("late", "outputs.test.collector_1", start_priority=-2),
                   module_config("default", "outputs.test.collector_1"),
                   module_config("later", "outputs.test.collector_1", start_priority=-5),
                   module_config("early", "outputs.test.collector_1", start_priority=1)]

        with mock.patch.object(Pipeline, "_create_module") as create_module:
            self.assertEqual(self.pipeline.load(json.dumps(content)), {})

        self.assertEqual(_created(create_module), ["early", "default", "late", "later"])

    def test_modules_are_stopped_in_the_reverse_order_of_their_types(self):
        self.pipeline.load(json.dumps(PIPELINE))

        with mock.patch.object(Pipeline, "_spawn_stop_threads",
                               wraps=Pipeline._spawn_stop_threads) as spawn_stop_threads:
            self.pipeline.stop()

        self.assertEqual([list(call.args[0]) for call in spawn_stop_threads.call_args_list],
                         [["source"], ["tag"], ["client"], ["multiplier"], ["collector"]])


class TestPipeline(AppTestCase):
    """
    Data produced by a variable module passes every module it is linked to, in order.
    """

    def setUp(self):
        super().setUp()
        self.create_pipeline()

    def _load(self, content: list[dict]):
        self.assertEqual(self.pipeline.load(json.dumps(content)), {})

    def test_data_flows_from_the_source_to_the_output(self):
        self._load(PIPELINE)

        self.instance("source").emit(value=21)

        collector = self.instance("collector")
        self.assertTrue(collector.received.wait_for(1), "Nothing arrived at the output.")
        (data,) = collector.received.items
        self.assertEqual((data.measurement, data.fields, data.tags), ("test", {"value": 42}, {"host": "plc-7"}))

    def test_every_module_sees_its_own_copy(self):
        content = [module_config("source", "inputs.test.source_1.variable", links=["multiplier", "collector"]),
                   module_config("multiplier", "processors.test.multiplier_1", links=["doubled"]),
                   module_config("collector", "outputs.test.collector_1"),
                   module_config("doubled", "outputs.test.collector_1")]
        self._load(content)

        emitted = self.instance("source").emit(value=1)

        self.assertTrue(self.instance("doubled").received.wait_for(1))
        self.assertTrue(self.instance("collector").received.wait_for(1))
        self.assertEqual(self.instance("doubled").received.items[0].fields, {"value": 2})
        self.assertEqual(self.instance("collector").received.items[0].fields, {"value": 1},
                         "One branch changed the data of the other.")
        self.assertEqual(emitted.fields, {"value": 1})

    def test_the_flow_is_measured_from_the_source_to_the_output(self):
        self._load(PIPELINE)

        self.instance("source").emit(value=1)

        self.assertTrue(wait_for(lambda: "source->collector" in metrics_registry.snapshot()["flows"]))
        self.assertEqual(list(metrics_registry.snapshot()["flows"]), ["source->collector"])
        self.assertTrue(wait_for(lambda: metrics_registry.get("collector").snapshot()["throughput"]
                                 ["processed_total"] == 1))
        for module_id in ("source", "tag", "multiplier", "collector"):
            with self.subTest(module=module_id):
                throughput = metrics_registry.get(module_id).snapshot()["throughput"]
                self.assertEqual((throughput["received_total"], throughput["processed_total"]), (1, 1))

    def test_a_dynamic_variable_reads_the_latest_data_of_another_module(self):
        content = [module_config("source", "inputs.test.source_1.variable", links=["multiplier"]),
                   module_config("multiplier", "processors.test.multiplier_1", factor="${source.factor}",
                                 links=["collector"]),
                   module_config("collector", "outputs.test.collector_1")]
        self._load(content)

        self.instance("source").emit(value=2, factor=5)

        self.assertTrue(self.instance("collector").received.wait_for(1))
        self.assertEqual(self.instance("collector").received.items[0].fields["value"], 10)

    def test_a_variable_module_uses_the_connection_of_its_input_module(self):
        content = [module_config("client", "inputs.test.client_1", host="plc-9"),
                   module_config("variable", "inputs.test.client_1.variable", input_module="client",
                                 links=["collector"]),
                   module_config("collector", "outputs.test.collector_1")]
        self._load(content)
        variable = self.instance("variable")
        self.assertIs(variable.input_module_instance, self.instance("client"))
        self.assertTrue(wait_for(variable.started.is_set))

        variable.emit(value=1)

        self.assertTrue(self.instance("collector").received.wait_for(1))
        self.assertEqual(self.instance("collector").received.items[0].tags, {"host": "plc-9"})

    def test_stopping_ends_every_module(self):
        self._load(PIPELINE)
        self.instance("source").emit(value=1)
        self.assertTrue(self.instance("collector").received.wait_for(1))
        modules = dict(self.pipeline.modules)

        self.pipeline.stop()

        self.assertEqual(self.pipeline.modules, {})
        for module_id, module in modules.items():
            with self.subTest(module=module_id):
                self.assertFalse(module.active)
                self.assertFalse(module.started.is_set())
        self.assertIsNone(modules["client"].connection, "The stop routine of the client did not run.")
        self.assertTrue(wait_for(lambda: Pipeline._alive_module_threads(list(modules)) == []),
                        "A thread of a module outlived the stop routine.")

    def test_the_buffer_module_is_known_while_it_runs(self):
        self._load([module_config("buffer", "outputs.test.buffer_1", is_buffer=True),
                    module_config("collector", "outputs.test.collector_1", buffered=True)])
        self.assertIs(self.pipeline.buffer, self.instance("buffer"))

        self.pipeline.stop()

        self.assertIsNone(self.pipeline.buffer)


class TestStartAndStopModule(AppTestCase):
    """
    Pipeline.start_module and stop_module: one module at a time, while the others keep running.
    """

    def setUp(self):
        super().setUp()
        self.create_pipeline()

    def _load(self, content: list[dict] = None):
        content = content or [module_config("client", "inputs.test.client_1"),
                              module_config("source", "inputs.test.source_1.variable", links=["collector"]),
                              module_config("collector", "outputs.test.collector_1")]
        self.assertEqual(self.pipeline.load(json.dumps(content)), {})

    def test_a_stopped_module_keeps_its_place_in_the_configuration(self):
        self._load()
        collector = self.instance("collector")

        self.assertEqual(self.pipeline.stop_module("collector"), {})

        self.assertFalse(collector.active)
        self.assertIs(self.instance("collector"), collector)
        self.assertIn("collector", [module["id"] for module in self.pipeline.configuration_dict])
        self.assertTrue(self.instance("source").active, "Another module was stopped as well.")

    def test_stopping_an_unknown_module_is_no_error(self):
        with self.assertLogs("collectu.pipeline", level="WARNING"):
            self.assertEqual(self.pipeline.stop_module("unknown"), {})

    def test_a_stop_routine_which_does_not_return_is_reported(self):
        release = threading.Event()

        class Stuck(Collector):
            def stop(self):
                release.wait(TIMEOUT)

        data_layer.registered_modules["outputs.test.collector_1"] = Stuck
        self._load()
        self.addCleanup(release.set)
        self.patch_config(STOP_TIMEOUT=0.2)

        with self.assertLogs("collectu.pipeline", level="ERROR"):
            errors = self.pipeline.stop_module("collector")

        self.assertEqual(errors, {"collector": ["Could not stop module within time."]})

    def test_a_stopped_module_is_started_again_in_place(self):
        self._load()
        client = self.instance("client")
        self.assertTrue(wait_for(client.started.is_set))
        self.pipeline.stop_module("client")
        self.assertIsNone(client.connection)

        self.assertEqual(self.pipeline.start_module(module_id="client"), {})

        self.assertIs(self.instance("client"), client)
        self.assertTrue(client.active)
        self.assertTrue(wait_for(lambda: client.started.is_set() and client.start_calls == 2))
        self.assertEqual(client.connection, {"host": "localhost"})

    def test_a_module_whose_previous_start_still_runs_is_not_started_twice(self):
        release = threading.Event()

        class Slow(Client):
            def start(self):
                super().start()
                release.wait(TIMEOUT)

        data_layer.registered_modules["inputs.test.client_1"] = Slow
        self._load()
        self.addCleanup(release.set)
        self.assertTrue(wait_for(lambda: self.instance("client").start_calls == 1))
        with self.assertLogs("collectu.pipeline", level="WARNING"):
            self.pipeline.stop_module("client")

        with self.assertLogs("collectu.pipeline", level="ERROR"):
            errors = self.pipeline.start_module(module_id="client")

        self.assertEqual(errors, {"client": ["The previous start routine of the module is still running. "
                                             "Please try again."]})
        self.assertEqual(self.instance("client").start_calls, 1)

    def test_a_module_is_restarted_while_one_whose_id_begins_with_its_id_still_starts(self):
        release = threading.Event()

        class Slow(Client):
            def start(self):
                super().start()
                if self.configuration.id == "client_10":
                    release.wait(TIMEOUT)

        data_layer.registered_modules["inputs.test.client_1"] = Slow
        self._load([module_config("client_1", "inputs.test.client_1"),
                    module_config("client_10", "inputs.test.client_1")])
        self.addCleanup(release.set)
        client = self.instance("client_1")
        # The start routine of client_1 has ended, the one of client_10 still runs.
        self.assertTrue(wait_for(lambda: client.started.is_set() and self.instance("client_10").start_calls == 1 and
                                 "Start_client_1" not in [thread.name for thread in threading.enumerate()]))
        with self.assertNoLogs("collectu.pipeline", level="WARNING"):
            self.assertEqual(self.pipeline.stop_module("client_1"), {})

        self.assertEqual(self.pipeline.start_module(module_id="client_1"), {})

        self.assertTrue(wait_for(lambda: client.started.is_set() and client.start_calls == 2))

    def test_a_module_is_restarted_with_a_new_configuration(self):
        self._load()
        collector = self.instance("collector")
        changed = module_config("collector", "outputs.test.collector_1", name="renamed")

        self.assertEqual(self.pipeline.start_module(module_config=changed), {})

        self.assertIsNot(self.instance("collector"), collector)
        self.assertFalse(collector.active)
        self.assertEqual(self.instance("collector").configuration.name, "renamed")
        self.assertIn(changed, self.pipeline.configuration_dict)
        # The links of the other modules lead to the new instance.
        self.instance("source").emit(value=1)
        self.assertTrue(self.instance("collector").received.wait_for(1))

    def test_a_new_configuration_of_an_input_module_restarts_its_tag_and_variable_modules(self):
        self._load([module_config("client", "inputs.test.client_1", host="plc-7"),
                    module_config("variable", "inputs.test.client_1.variable", input_module="client",
                                  links=["collector"]),
                    module_config("collector", "outputs.test.collector_1")])
        variable, collector = self.instance("variable"), self.instance("collector")

        self.assertEqual(self.pipeline.start_module(
            module_config=module_config("client", "inputs.test.client_1", host="plc-8")), {})

        self.assertIsNot(self.instance("variable"), variable, "The variable module still holds the stopped client.")
        self.assertFalse(variable.active)
        self.assertIs(self.instance("variable").input_module_instance, self.instance("client"))
        self.assertIs(self.instance("collector"), collector, "A module which does not depend on the client was restarted.")
        self.assertTrue(wait_for(self.instance("variable").started.is_set))
        self.instance("variable").emit(value=1)
        self.assertTrue(collector.received.wait_for(1))
        self.assertEqual(collector.received.items[0].tags, {"host": "plc-8"})

    def test_a_module_restarted_with_a_new_configuration_keeps_its_place(self):
        """
        It was moved to the end of the configuration, so the next save reordered the file.
        """
        self._load()

        self.pipeline.start_module(module_config=module_config("source", "inputs.test.source_1.variable",
                                                               name="renamed", links=["collector"]))

        self.assertEqual([module["id"] for module in self.pipeline.configuration_dict],
                         ["client", "source", "collector"])

    def test_restarting_a_stopped_module_keeps_the_version_of_the_configuration(self):
        """
        The configuration is unchanged, so the hub is not told about a new version.
        """
        self._load()
        self.pipeline.stop_module("collector")
        version = self.pipeline.version

        self.assertEqual(self.pipeline.start_module(module_id="collector"), {})

        self.assertEqual(self.pipeline.version, version)

    def test_the_given_id_wins_over_the_one_in_the_configuration(self):
        self._load()
        changed = module_config("whatever", "outputs.test.collector_1", name="renamed")

        self.assertEqual(self.pipeline.start_module(module_id="collector", module_config=changed), {})

        self.assertEqual(self.instance("collector").configuration.name, "renamed")
        self.assertNotIn("whatever", self.pipeline.modules)
        self.assertEqual(changed["id"], "whatever", "The configuration of the caller was changed.")

    def test_a_new_module_is_added_and_started(self):
        self._load()

        self.assertEqual(self.pipeline.start_module(
            module_config=module_config("second", "outputs.test.collector_1")), {})

        self.assertTrue(wait_for(lambda: self.instance("second").started.is_set()))
        self.assertEqual(len(self.pipeline.configuration_dict), 4)

    def test_an_invalid_module_configuration_is_refused(self):
        self._load()
        collector = self.instance("collector")

        errors = self.pipeline.start_module(
            module_config=module_config("collector", "outputs.test.collector_1", x="left"))

        self.assertIn("Expected field x", errors["collector"][0])
        self.assertIs(self.instance("collector"), collector)
        self.assertTrue(collector.active)

    def test_a_module_is_named_by_an_id(self):
        self._load()
        self.assertEqual(self.pipeline.start_module(),
                         {"-": ["Either module_id or module_config must be provided."]})
        self.assertEqual(self.pipeline.start_module(module_config={"module_name": "outputs.test.collector_1"}),
                         {"-": ["module_config must contain an 'id' field."]})
        self.assertEqual(self.pipeline.start_module(module_id="unknown"),
                         {"unknown": ["Module 'unknown' does not exist. Please provide a module_config to start it."]})


class TestChangingTheRunningConfiguration(AppTestCase):
    """
    Adding, removing and replacing modules while the others keep running.
    """

    INITIAL: list[dict] = [module_config("source", "inputs.test.source_1.variable", links=["collector"]),
                           module_config("collector", "outputs.test.collector_1"),
                           module_config("spare", "outputs.test.collector_1")]

    def setUp(self):
        super().setUp()
        self.create_pipeline()
        self.assertEqual(self.pipeline.load(json.dumps(self.INITIAL)), {})

    def test_modules_are_added(self):
        source = self.instance("source")

        errors = self.pipeline.add_modules(
            json.dumps([module_config("added", "outputs.test.collector_1")]))

        self.assertEqual(errors, {})
        self.assertTrue(wait_for(lambda: self.instance("added").started.is_set()))
        self.assertIs(self.instance("source"), source, "A running module was restarted.")
        self.assertEqual(self.pipeline.configuration_dict[-1]["id"], "added")

    def test_an_invalid_module_is_not_added(self):
        errors = self.pipeline.add_modules(
            json.dumps([module_config("source", "outputs.test.collector_1")]))

        self.assertIn("The module id is not unique.", errors["source"])
        self.assertEqual(self.pipeline.configuration_dict, self.INITIAL)

    def test_content_which_is_not_a_configuration_is_not_added(self):
        errors = self.pipeline.add_modules("{'not': 'a list'")
        self.assertEqual(list(errors), ["-"])
        self.assertEqual(self.pipeline.configuration_dict, self.INITIAL)

    def test_modules_are_removed(self):
        spare = self.instance("spare")

        self.assertEqual(self.pipeline.remove_modules(["spare", "unknown"]), {})

        self.assertNotIn("spare", self.pipeline.modules)
        self.assertTrue(wait_for(lambda: not spare.active))
        self.assertEqual(self.pipeline.configuration_dict, self.INITIAL[:2])

    def test_adding_and_removing_modules_is_announced_to_whoever_waits_for_it(self):
        version = self.pipeline.changes.version

        self.pipeline.add_modules(json.dumps([module_config("added", "outputs.test.collector_1")]))
        added = self.pipeline.changes.version
        self.assertEqual(self.pipeline.remove_modules(["added"]), {})

        self.assertGreater(added, version)
        self.assertGreater(self.pipeline.changes.version, added)

    def test_stopping_the_pipeline_is_announced_to_whoever_waits_for_it(self):
        version = self.pipeline.changes.version

        self.pipeline.stop()

        self.assertEqual(self.pipeline.modules, {})
        self.assertGreater(self.pipeline.changes.version, version)

    def test_a_module_others_link_to_is_not_removed(self):
        errors = self.pipeline.remove_modules(["collector"])

        self.assertEqual(errors, {"source": ["A linked module with the id 'collector' does not exist."]})
        self.assertTrue(self.instance("collector").active)
        self.assertEqual(self.pipeline.configuration_dict, self.INITIAL)

    def test_removing_the_buffer_forgets_it(self):
        self.pipeline.add_modules(
            json.dumps([module_config("buffer", "outputs.test.buffer_1", is_buffer=True)]))
        self.assertIs(self.pipeline.buffer, self.instance("buffer"))

        self.assertEqual(self.pipeline.remove_modules(["buffer"]), {})

        self.assertIsNone(self.pipeline.buffer)

    def test_an_update_restarts_changed_modules_and_keeps_the_others(self):
        collector, spare = self.instance("collector"), self.instance("spare")
        updated = [dict(self.INITIAL[0], measurement="pressure"),
                   self.INITIAL[1],
                   module_config("added", "outputs.test.collector_1", name="Line 1")]

        with self.assertLogs("collectu.pipeline", level="INFO") as logs:
            self.assertEqual(self.pipeline.update(json.dumps(updated)), {})

        self.assertIn("(removed: 'spare' (outputs.test.collector_1), "
                      "restarted: 'source' (inputs.test.source_1.variable), "
                      "added: 'added' (outputs.test.collector_1, 'Line 1'))", "\n".join(logs.output))
        self.assertEqual(self.instance("source").configuration.measurement, "pressure")
        self.assertIs(self.instance("collector"), collector, "An unchanged module was restarted.")
        self.assertNotIn("spare", self.pipeline.modules)
        self.assertTrue(wait_for(lambda: not spare.active))
        self.assertIn("added", self.pipeline.modules)
        self.instance("source").emit(value=1)
        self.assertTrue(collector.received.wait_for(1))
        self.assertEqual(collector.received.items[0].measurement, "pressure")

    def test_an_update_restarts_a_changed_module_an_unchanged_one_links_to(self):
        source, collector = self.instance("source"), self.instance("collector")
        updated = [self.INITIAL[0], dict(self.INITIAL[1], description="changed"), self.INITIAL[2]]

        self.assertEqual(self.pipeline.update(json.dumps(updated)), {})

        self.assertEqual(self.pipeline.configuration_dict, updated)
        self.assertIsNot(self.instance("collector"), collector, "The changed module was not restarted.")
        self.assertEqual(self.instance("collector").configuration.description, "changed")
        self.assertTrue(wait_for(lambda: not collector.active))
        self.assertIs(self.instance("source"), source, "An unchanged module was restarted.")
        self.instance("source").emit(value=1)
        self.assertTrue(self.instance("collector").received.wait_for(1), "Nothing arrived at the restarted module.")

    def test_an_update_restarts_the_unchanged_variable_modules_of_a_changed_input_module(self):
        content = [module_config("client", "inputs.test.client_1", host="plc-7"),
                   module_config("variable", "inputs.test.client_1.variable", input_module="client",
                                 links=["collector"]),
                   module_config("collector", "outputs.test.collector_1")]
        self.assertEqual(self.pipeline.load(json.dumps(content)), {})
        variable, collector = self.instance("variable"), self.instance("collector")
        updated = [dict(content[0], host="plc-8"), *content[1:]]

        self.assertEqual(self.pipeline.update(json.dumps(updated)), {})

        self.assertEqual(self.pipeline.configuration_dict, updated)
        self.assertIsNot(self.instance("variable"), variable, "The variable module still holds the stopped client.")
        self.assertIs(self.instance("variable").input_module_instance, self.instance("client"))
        self.assertIs(self.instance("collector"), collector, "An unchanged module was restarted.")
        self.assertTrue(wait_for(self.instance("variable").started.is_set))
        self.instance("variable").emit(value=1)
        self.assertTrue(collector.received.wait_for(1))
        self.assertEqual(collector.received.items[0].tags, {"host": "plc-8"})

    def test_an_update_without_changes_restarts_nothing(self):
        modules = dict(self.pipeline.modules)

        self.assertEqual(self.pipeline.update(json.dumps(self.INITIAL)), {})

        self.assertEqual(self.pipeline.modules, modules)

    def test_an_invalid_update_changes_nothing(self):
        modules = dict(self.pipeline.modules)

        errors = self.pipeline.update(json.dumps([dict(self.INITIAL[0], links=["missing"])]))

        self.assertIn("source", errors)
        self.assertEqual(self.pipeline.modules, modules)
        self.assertEqual(self.pipeline.configuration_dict, self.INITIAL)


class TestStartRoutine(AppTestCase):
    """
    Pipeline._start_module: a module is started in a thread of its own, retried until its start succeeds, and
    a tag or variable module only once its input module is ready.
    """

    def setUp(self):
        super().setUp()
        self.create_pipeline()

    def _load(self, content: list[dict]):
        self.assertEqual(self.pipeline.load(json.dumps(content)), {})

    def test_a_module_which_can_not_be_created_does_not_stop_the_others(self):
        class Broken(Collector):
            def __init__(self, configuration):
                raise RuntimeError("The driver is missing.")

        data_layer.registered_modules["outputs.test.broken_1"] = Broken
        with self.assertLogs("collectu.pipeline", level="CRITICAL") as logs:
            self._load([module_config("broken", "outputs.test.broken_1"),
                        module_config("collector", "outputs.test.collector_1")])

        self.assertIn("The driver is missing.", logs.output[0])
        self.assertEqual(list(self.pipeline.modules), ["collector"])
        self.assertTrue(wait_for(self.instance("collector").started.is_set))

    def test_a_module_whose_requirements_can_not_be_imported_is_reported(self):
        class Unimportable(Collector):
            def __init__(self, configuration):
                raise ImportError("No module named 'pyodbc'")

        data_layer.registered_modules["outputs.test.collector_1"] = Unimportable
        with self.assertLogs("collectu.pipeline", level="CRITICAL") as logs:
            self._load([module_config("collector", "outputs.test.collector_1")])
        self.assertIn("Import of third party packages failed.", logs.output[0])
        self.assertEqual(self.pipeline.modules, {})

    def test_a_deprecated_module_is_reported_when_it_is_started(self):
        class Deprecated(Collector):
            deprecated = True

        data_layer.registered_modules["outputs.test.collector_1"] = Deprecated
        with self.assertLogs("collectu.pipeline", level="WARNING") as logs:
            self._load([module_config("collector", "outputs.test.collector_1")])
        self.assertIn("is deprecated", logs.output[0])

    def test_a_module_whose_stop_fails_is_stopped_anyway(self):
        class Failing(Collector):
            def stop(self):
                raise ConnectionError("Already disconnected.")

        data_layer.registered_modules["outputs.test.collector_1"] = Failing
        self._load([module_config("collector", "outputs.test.collector_1")])
        collector = self.instance("collector")

        with self.assertLogs("collectu.pipeline", level="ERROR") as logs:
            self.pipeline.stop()

        self.assertIn("Already disconnected.", "\n".join(logs.output))
        self.assertFalse(collector.active)
        self.assertEqual(self.pipeline.modules, {})

    def test_a_failing_start_is_retried_until_it_succeeds(self):
        class Flaky(Client):
            def start(self):
                super().start()
                if self.start_calls < 3:
                    raise ConnectionError("Connection refused.")

        data_layer.registered_modules["inputs.test.client_1"] = Flaky
        with self.assertLogs("collectu.pipeline", level="ERROR") as logs:
            self._load([module_config("client", "inputs.test.client_1")])
            self.assertTrue(wait_for(self.instance("client").started.is_set))

        self.assertEqual(self.instance("client").start_calls, 3)
        self.assertIn("Connection refused.", logs.output[0])

    def _state(self, module_id: str) -> tuple[str, Optional[str]]:
        state = next(state for state in self.pipeline.module_states() if state["id"] == module_id)
        return state["state"], state["start_error"]

    def test_the_state_of_a_module_tells_why_its_start_is_retried(self):
        reachable = threading.Event()
        self.addCleanup(reachable.set)

        class Refused(Client):
            def start(self):
                super().start()
                if not reachable.is_set():
                    raise ConnectionError("Connection refused.")

        data_layer.registered_modules["inputs.test.client_1"] = Refused
        with self.assertLogs("collectu.pipeline", level="ERROR"):
            self._load([module_config("client", "inputs.test.client_1"),
                        module_config("collector", "outputs.test.collector_1"),
                        module_config("idle", "outputs.test.collector_1", active=False)])
            self.assertTrue(wait_for(lambda: self._state("client") == ("retrying", "Connection refused.")))
            self.assertEqual(self.instance("client").start_error, "Connection refused.")
            self.assertEqual(self._state("collector"), ("running", None))
            self.assertEqual(self._state("idle"), ("stopped", None))
            self.assertEqual(self.pipeline.module_states()[1],
                             {"id": "collector", "module_name": "outputs.test.collector_1", "version": 1,
                             "state": "running", "start_error": None})

            reachable.set()
            self.assertTrue(wait_for(self.instance("client").started.is_set))
        self.assertEqual(self._state("client"), ("running", None))

    def test_an_inactive_module_is_not_started(self):
        self._load([module_config("client", "inputs.test.client_1", active=False)])

        client = self.instance("client")
        self.assertTrue(wait_for(lambda: Pipeline._alive_module_threads(["client"]) == []))
        self.assertEqual(client.start_calls, 0)
        self.assertFalse(client.started.is_set())

    def test_a_tag_module_starts_once_its_input_module_is_ready(self):
        release = threading.Event()
        self.addCleanup(release.set)

        class Slow(Client):
            def start(self):
                release.wait(TIMEOUT)
                super().start()

        data_layer.registered_modules["inputs.test.client_1"] = Slow
        self._load([module_config("client", "inputs.test.client_1"),
                    module_config("tag", "inputs.test.client_1.tag", input_module="client")])
        tag = self.instance("tag")

        self.assertFalse(tag.started.wait(0.2), "The tag module was started before its input module.")
        release.set()
        self.assertTrue(wait_for(tag.started.is_set))
        self.assertIsNotNone(self.instance("client").connection)

    def test_a_start_which_raises_because_its_module_was_stopped_is_not_retried(self):
        class Blocking(Client):
            def start(self):
                super().start()
                self.started.set()
                while self.active:
                    time.sleep(0.01)
                # As a start method does whose connection was closed by its stop method.
                raise ConnectionError("The connection was closed.")

        data_layer.registered_modules["inputs.test.client_1"] = Blocking
        self._load([module_config("client", "inputs.test.client_1")])
        client = self.instance("client")
        self.assertTrue(wait_for(client.started.is_set))

        with self.assertNoLogs("collectu.pipeline", level="ERROR"):
            self.pipeline.stop()
            self.assertTrue(wait_for(lambda: Pipeline._alive_module_threads(["client"]) == []))

        self.assertEqual(client.start_calls, 1)

    def test_a_tag_module_starts_anyway_when_its_input_module_never_gets_ready(self):
        self.patch_config(START_TIMEOUT=1)
        release = threading.Event()
        self.addCleanup(release.set)

        class Stuck(Client):
            def start(self):
                release.wait(TIMEOUT)

        data_layer.registered_modules["inputs.test.client_1"] = Stuck
        with self.assertLogs("collectu.inputs.test.client_1.tag.tag", level="WARNING") as logs:
            self._load([module_config("client", "inputs.test.client_1"),
                        module_config("tag", "inputs.test.client_1.tag", input_module="client")])
            self.assertTrue(wait_for(self.instance("tag").started.is_set))
        self.assertIn("did not report to be ready", logs.output[0])


class _AsyncClient(Client):
    """
    The client with an async connection, which only works on the event loop that created it - like an aiohttp session
    or an asyncpg connection. Its tag module reads the host through it.
    """
    loop: Optional[asyncio.AbstractEventLoop] = None
    """The event loop the connection was created on."""

    async def start(self):
        self.start_calls += 1
        self.loop = asyncio.get_running_loop()
        self.connection = {"host": self.configuration.host}

    async def read_host(self) -> str:
        self._check_event_loop()
        await asyncio.sleep(0)
        return self.connection["host"]

    async def stop(self):
        self._check_event_loop()
        self.connection = None

    def _check_event_loop(self):
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("The connection is attached to a different event loop.")


class _AsyncClientTag(ClientTag):
    """
    The tag module of the client, reading the host through its async connection.
    """

    async def _run(self) -> dict[str, Any]:
        return {self._dyn(self.configuration.key, "str"): await self.input_module_instance.read_host()}


class TestAsyncModules(AppTestCase):
    """
    The async methods of an input module and its tag module run on one event loop, whichever thread calls them - so
    a connection the start method of the input module creates works in the tag module and in its stop method.
    """

    def setUp(self):
        super().setUp()
        data_layer.registered_modules["inputs.test.client_1"] = _AsyncClient
        data_layer.registered_modules["inputs.test.client_1.tag"] = _AsyncClientTag
        self.create_pipeline()

    def _load(self, content: list[dict]):
        self.assertEqual(self.pipeline.load(json.dumps(content)), {})

    def test_the_tag_module_uses_the_async_connection_of_its_input_module(self):
        self._load(PIPELINE)
        self.assertTrue(wait_for(self.instance("tag").started.is_set))

        self.instance("source").emit(value=21)

        collector = self.instance("collector")
        self.assertTrue(collector.received.wait_for(1), "Nothing arrived at the output.")
        (data,) = collector.received.items
        self.assertEqual((data.fields, data.tags), ({"value": 42}, {"host": "plc-7"}))

    def test_the_async_connection_is_closed_by_the_stop_method_and_the_event_loop_with_the_configuration(self):
        self._load(PIPELINE)
        client = self.instance("client")
        self.assertTrue(wait_for(client.started.is_set))

        with self.assertNoLogs("collectu.pipeline", level="ERROR"):
            self.pipeline.stop()

        self.assertIsNone(client.connection)
        self.assertTrue(wait_for(lambda: not [thread for thread in threading.enumerate()
                                              if thread.name.startswith("Loop_")]))

    def test_an_async_start_method_cancelled_since_its_module_was_stopped_is_not_retried(self):
        self.patch_config(STOP_TIMEOUT=0.3)

        class Stuck(_AsyncClient):
            async def start(self):
                await super().start()
                self.started.set()
                # Ignores that the module is stopped, so the event loop cancels it once it is closed.
                await asyncio.sleep(TIMEOUT * 10)

        data_layer.registered_modules["inputs.test.client_1"] = Stuck
        self._load([module_config("client", "inputs.test.client_1")])
        client = self.instance("client")
        self.assertTrue(wait_for(client.started.is_set))

        with self.assertNoLogs("collectu.pipeline", level="ERROR"):
            self.pipeline.stop()
            self.assertTrue(wait_for(lambda: Pipeline._alive_module_threads(["client"]) == []))

        self.assertEqual(client.start_calls, 1)


class TestLeakedThreads(GlobalStateTestCase):
    """
    Python can not kill a thread, so a thread of a module which does not end is reported by name.
    """

    def _thread(self, name: str) -> threading.Thread:
        release = threading.Event()
        thread = threading.Thread(target=release.wait, args=(TIMEOUT,), name=name, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(release.set)
        return thread

    def test_the_threads_of_a_module_are_found_by_their_names(self):
        threads = [self._thread(name) for name in ("Start_m1", "Stop_m1", "Inbox_m1")]
        self._thread("Inbox_m2")
        self._thread("Start_m2")

        self.assertCountEqual(Pipeline._alive_module_threads(["m1"]), threads)
        self.assertEqual(Pipeline._alive_module_threads([]), [])

    def test_the_threads_of_a_module_whose_id_begins_with_the_id_are_not_found(self):
        for name in ("Start_m10", "Stop_m10", "Inbox_m10"):
            self._thread(name)

        self.assertEqual(Pipeline._alive_module_threads(["m1"]), [])
        self.assertEqual(Pipeline()._report_leaked_threads(module_ids=["m1"], timeout=3), [])

    def test_a_leaked_thread_is_reported(self):
        self.patch_config(EXC_INFO=False)
        self._thread("Start_m1")

        with self.assertLogs("collectu.pipeline", level="WARNING") as logs:
            leaked = Pipeline()._report_leaked_threads(module_ids=["m1"], timeout=3)

        self.assertEqual(leaked, ["Start_m1"])
        self.assertIn("Thread 'Start_m1' of module 'm1' did not end within 3 s", logs.output[0])
        self.assertIn("Set the environment variable EXC_INFO", logs.output[-1])

    def test_where_a_leaked_thread_is_stuck_is_reported_with_exc_info(self):
        self.patch_config(EXC_INFO=True)
        self._thread("Start_m1")

        with self.assertLogs("collectu.pipeline", level="WARNING") as logs:
            Pipeline()._report_leaked_threads(module_ids=["m1"], timeout=3)

        self.assertEqual(len(logs.output), 1)
        self.assertIn("It is currently at:", logs.output[0])
        self.assertIn("wait", logs.output[0])

    def test_nothing_is_reported_without_a_leaked_thread(self):
        self.assertEqual(Pipeline()._report_leaked_threads(module_ids=["m1"], timeout=3), [])


class TestRetryOfAFailingStart(AppTestCase):

    def test_a_module_stopped_while_its_start_is_retried_ends_at_once(self):
        """
        The retry slept its interval out, so its thread outlived the stop and was reported as leaked.
        """
        self.patch_config(RETRY_INTERVAL=TIMEOUT * 4)

        class Refused(Client):
            def start(self):
                super().start()
                raise ConnectionError("Connection refused.")

        data_layer.registered_modules["inputs.test.client_1"] = Refused
        pipeline = self.create_pipeline()
        with self.assertLogs("collectu.pipeline", level="ERROR"):
            pipeline.load(json.dumps([module_config("client", "inputs.test.client_1")]))
            client = self.instance("client")
            self.assertTrue(wait_for(lambda: client.start_error == "Connection refused."))

        started = time.monotonic()
        with self.assertNoLogs("collectu.pipeline", level="WARNING"):
            self.assertEqual(pipeline.stop_module("client"), {})
            self.assertTrue(wait_for(lambda: not Pipeline._alive_module_threads(["client"])))

        self.assertLess(time.monotonic() - started, TIMEOUT)
        self.assertEqual(client.start_calls, 1)

    def test_a_module_stopped_while_its_start_is_retried_can_be_started_again_at_once(self):
        """
        Its start routine slept the retry interval out, so starting it again was refused: it was still running.
        """
        self.patch_config(RETRY_INTERVAL=TIMEOUT * 4)
        reachable = threading.Event()
        self.addCleanup(reachable.set)

        class Refused(Client):
            def start(self):
                super().start()
                if not reachable.is_set():
                    raise ConnectionError("Connection refused.")

        data_layer.registered_modules["inputs.test.client_1"] = Refused
        pipeline = self.create_pipeline()
        with self.assertLogs("collectu.pipeline", level="ERROR"):
            pipeline.load(json.dumps([module_config("client", "inputs.test.client_1")]))
            client = self.instance("client")
            self.assertTrue(wait_for(lambda: client.start_error == "Connection refused."))
        reachable.set()

        self.assertEqual(pipeline.stop_module("client"), {})
        self.assertEqual(pipeline.start_module(module_id="client"), {})

        self.assertTrue(wait_for(client.started.is_set))
        self.assertEqual(client.start_calls, 2)


class TestChangesByModules(AppTestCase):
    """
    A module may change the pipeline it runs in (e.g. add or remove modules), from its start routine or while it
    handles data. The pipeline takes one change at a time, and none from a module which was stopped.
    """

    def setUp(self):
        super().setUp()
        self.create_pipeline()
        data_layer.registered_modules["outputs.test.manager_1"] = Collector
        self.assertEqual(self.pipeline.load(json.dumps(
            [module_config("source", "inputs.test.source_1.variable", links=["manager"]),
             module_config("manager", "outputs.test.manager_1")])), {})

    def _manager(self, action):
        """
        Register an output module which does something with the pipeline for every data object it receives.
        """
        pipeline = self.pipeline
        results = []

        class Manager(Collector):
            def _run(self, data: models.Data):
                results.append(action(pipeline))
                super()._run(data)

        data_layer.registered_modules["outputs.test.manager_1"] = Manager
        return results

    def test_a_running_module_changes_the_pipeline(self):
        results = self._manager(lambda pipeline: pipeline.add_modules(
            json.dumps([module_config("added", "outputs.test.collector_1")])))
        self.pipeline.restart()

        self.instance("source").emit(value=1)

        self.assertTrue(wait_for(lambda: results))
        self.assertEqual(results, [{}])
        self.assertIn("added", self.pipeline.modules)

    def test_a_stopped_module_can_no_longer_change_the_pipeline(self):
        """
        Its inbox works off what it had received, after the module was stopped or replaced: it removed or re-added
        modules of the configuration which had replaced it.
        """
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def add_later(pipeline):
            entered.set()
            release.wait(TIMEOUT)
            return pipeline.add_modules(json.dumps([module_config("added", "outputs.test.collector_1")]))

        results = self._manager(add_later)
        self.pipeline.restart()
        self.instance("source").emit(value=1)
        self.assertTrue(entered.wait(TIMEOUT))
        # The stop waits a share of this for the data object the module is busy with.
        self.patch_config(STOP_TIMEOUT=0.3)

        with self.assertLogs("collectu.pipeline", level="WARNING") as logs:
            self.pipeline.stop_module("manager")
            release.set()
            self.assertTrue(wait_for(lambda: results))

        self.assertEqual(results, [{"manager": ["The module was stopped, so it can no longer change the pipeline."]}])
        self.assertNotIn("added", self.pipeline.modules)
        self.assertIn("Module 'manager' (outputs.test.manager_1) was stopped, so it can no longer change the "
                      "pipeline.", "\n".join(logs.output))

    def test_changes_from_several_threads_are_taken_one_at_a_time(self):
        """
        The api, the hub and modules change the pipeline from threads of their own. Without a lock, the version of
        the configuration was counted from a stale value, and modules of one change were dropped by another.
        """
        errors = []

        def add(index: int):
            errors.append(self.pipeline.add_modules(json.dumps([module_config(f"added_{index}", "outputs.test.collector_1")])))

        threads = [threading.Thread(target=add, args=(index,)) for index in range(6)]
        version = self.pipeline.version
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(TIMEOUT)

        self.assertEqual(errors, [{}] * 6)
        self.assertEqual({f"added_{index}" for index in range(6)} - set(self.pipeline.modules), set())
        self.assertEqual(len(self.pipeline.configuration_dict), 8)
        self.assertEqual(self.pipeline.version, version + 6)


class TestModulesWhichAreNotStarted(AppTestCase):

    def test_a_module_name_in_another_case_is_started(self):
        """
        The validation found the module whatever the case of its name, but the pipeline did not - and skipped it
        without a word.
        """
        pipeline = self.create_pipeline()

        self.assertEqual(pipeline.load(json.dumps([module_config("collector", "Outputs.Test.Collector_1")])), {})

        self.assertIn("collector", pipeline.modules)
        self.assertEqual(pipeline.configuration_dict[0]["module_name"], "outputs.test.collector_1")

    def test_a_module_which_is_neither_kind_is_reported(self):
        data_layer.registered_modules["outputs.test.neither_1"] = type(
            "Neither", (), {"Configuration": models.OutputModule, "version": 1, "can_be_buffer": False,
                           "deprecated": False})
        pipeline = self.create_pipeline()

        with self.assertLogs("collectu.pipeline", level="ERROR") as logs:
            pipeline.load(json.dumps([module_config("neither", "outputs.test.neither_1")]))

        self.assertNotIn("neither", pipeline.modules)
        self.assertIn("it is neither an input, variable, tag, processor nor output module.", "\n".join(logs.output))


class TestStopWithAModuleWhichDoesNotStop(AppTestCase):
    """
    A stop routine which does not return can not hold up the stop of the configuration.
    """

    def test_the_configuration_is_stopped_anyway(self):
        release = threading.Event()

        class Stuck(Collector):
            def stop(self):
                release.wait(TIMEOUT)

        data_layer.registered_modules["outputs.test.collector_1"] = Stuck
        pipeline = self.create_pipeline()
        pipeline.load(json.dumps(
            [module_config("collector", "outputs.test.collector_1"),
             module_config("other", "outputs.test.buffer_1")]))
        self.addCleanup(release.set)
        self.patch_config(STOP_TIMEOUT=0.3)

        with self.assertLogs("collectu.pipeline", level="ERROR") as logs:
            pipeline.stop()

        self.assertIn("did not return within 0.3 s: 'collector' (outputs.test.collector_1).", "\n".join(logs.output))
        self.assertEqual(self.pipeline.modules, {})


class _Card(AbstractProcessorModule):
    """
    A processor showing a dashboard card.
    """
    description = "A card of the tests."
    card = "bar"

    @dataclass
    class Configuration(models.ProcessorModule):
        """
        The configuration model of the module.
        """
        dashboard: str = field(
            metadata=dict(description="The dashboard the card is on.",
                          required=False),
            default="Default")

    def _run(self, data: models.Data) -> models.Data:
        self.show_card(data=data.__dict__)
        return data


class _Trainer(AbstractProcessorModule):
    """
    A processor without a card of its own, which adds one per result it has.
    """
    description = "A trainer of the tests."

    @dataclass
    class Configuration(models.ProcessorModule):
        """
        The configuration model of the module.
        """

    def _run(self, data: models.Data) -> models.Data:
        for key in data.fields:
            self.add_card(key, type="xy_list", dashboard="Training").show(y_keys=[key], data=data.__dict__)
        return data


class _Mask(_Card):
    """
    A processor with a dashboard parameter but no card, as an input mask has.
    """
    description = "An input mask of the tests."
    card = None


class TestCards(AppTestCase):
    """
    The cards of the dashboards are those of the running modules, and only those.
    """

    def setUp(self):
        super().setUp()
        data_layer.registered_modules.update({"processors.test.card_1": _Card, "processors.test.mask_1": _Mask,
                                              "processors.test.trainer_1": _Trainer})
        self.create_pipeline()

    def test_adding_a_card_module_lists_it_and_removing_it_takes_it_away(self):
        self.assertEqual(self.pipeline.load(json.dumps([])), {})

        errors = self.pipeline.add_modules(json.dumps(
            [module_config("card", "processors.test.card_1"), module_config("mask", "processors.test.mask_1")]))

        self.assertEqual(errors, {})
        self.assertEqual(self.pipeline.cards(), [self.instance("card").own_card])
        self.assertEqual(self.pipeline.remove_modules(["card"]), {})
        self.assertEqual(self.pipeline.cards(), [])

    def test_a_card_module_switched_off_is_listed(self):
        content = [module_config("card", "processors.test.card_1", active=False)]

        self.assertEqual(self.pipeline.load(json.dumps(content)), {})

        self.assertEqual([card.id for card in self.pipeline.cards()], ["card"])

    def test_reloading_lists_each_card_once_with_the_new_instance(self):
        content = json.dumps([module_config("card", "processors.test.card_1")])
        self.assertEqual(self.pipeline.load(content), {})
        first = self.instance("card")

        self.assertEqual(self.pipeline.load(content), {})

        self.assertEqual(self.pipeline.cards(), [self.instance("card").own_card])
        self.assertIsNot(self.instance("card"), first)

    def test_a_module_adds_cards_while_it_processes_data(self):
        self.assertEqual(self.pipeline.load(json.dumps([module_config("trainer", "processors.test.trainer_1")])), {})
        configuration = list(self.pipeline.configuration_dict)

        for _ in range(2):
            processed = self.pipeline.data_changes.version
            self.instance("trainer").run(models.Data(measurement="m", fields={"loss": [3, 2, 1]}))
            self.assertTrue(wait_for(lambda: self.pipeline.data_changes.version > processed))

        self.assertEqual([card.id for card in self.pipeline.cards()], ["trainer-loss"], "Training again adds none.")
        self.assertEqual(self.pipeline.card("trainer-loss").content["data"]["fields"], {"loss": [3, 2, 1]})
        self.assertEqual(self.pipeline.configuration_dict, configuration, "The configuration is the user's.")

        self.pipeline.stop()

        self.assertEqual(self.pipeline.cards(), [])


if __name__ == '__main__':
    unittest.main()
