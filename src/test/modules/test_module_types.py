"""
What each type of module does with a data object: a tag module enriches it, a processor transforms it and an output
module stores it - each only once it is ready, and counting what happened in its metrics. And what all of them have
in common: waiting for readiness, cleaning up their inbox when stopped, and installing their third-party
requirements.
"""
import asyncio
import concurrent.futures
import threading
import time
import unittest
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Optional
from unittest import mock

# Internal imports.
import data_layer
import models
import modules.base.base
import utils.plugin_interface
from metrics import Flow, current_flow, metrics_registry
from modules.base.base import AbstractModule
from modules.base.inputs.base import AbstractInputModule, AbstractTagModule, AbstractVariableModule
from modules.base.outputs.base import AbstractOutputModule, DestinationUnreachable
from modules.base.processors.base import AbstractProcessorModule
from test.helpers import TIMEOUT, Buffer, GlobalStateTestCase, Received, wait_for


def _data(value=1, measurement: str = "test", **tags) -> models.Data:
    return models.Data(measurement=measurement, fields={"value": value}, tags=dict(tags))


def _flow(source_id: str = "source") -> Flow:
    """The flow of a data object, as the module passing it on hands it on."""
    return Flow(source_id=source_id, started=time.monotonic(), visited=frozenset({source_id}))


def _totals(module_id: str) -> dict[str, int]:
    snapshot = metrics_registry.get(module_id).snapshot()
    return {"received": snapshot["throughput"]["received_total"],
            "processed": snapshot["throughput"]["processed_total"],
            "errors": snapshot["errors"]["error_total"],
            "drops": snapshot["errors"]["drop_total"]}


def _handled(module_id: str, count: int = 1) -> bool:
    """
    :returns: True once the module processed the given number of data objects, or failed on them.
    """
    return wait_for(lambda: _totals(module_id)["processed"] + _totals(module_id)["errors"] >= count)


class _Tag(AbstractTagModule):

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.seen: list = []

    def _run(self) -> dict:
        self.seen.append(self.current_input_data)
        return {"site": "Stuttgart"}


class TestTagModule(GlobalStateTestCase):
    """
    A tag module adds what its _run returns to the fields or the tags of the data object, and forwards it.
    """

    def _tag(self, cls=_Tag, **parameters):
        tag = cls(models.TagModule(id="tag", module_name="inputs.test.client_1.tag", **parameters))
        tag.started.set()
        self.addCleanup(tag._release_event_loop)
        self.addCleanup(_deactivate, tag)
        patcher = mock.patch.object(tag, "_call_links")
        self.forwarded = patcher.start()
        self.addCleanup(patcher.stop)
        return tag

    def _tagged(self, data: models.Data, cls=_Tag, **parameters) -> models.Data:
        """
        :returns: The data object, once a tag module made of the given parameters processed it.
        """
        self._tag(cls, **parameters).run(data)
        self.assertTrue(_handled("tag"))
        return data

    def test_the_values_are_added_to_the_fields(self):
        data = self._tagged(_data(1, unit="bar"))
        self.assertEqual((data.fields, data.tags), ({"value": 1, "site": "Stuttgart"}, {"unit": "bar"}))
        self.forwarded.assert_called_once_with(data)

    def test_the_values_are_added_to_the_tags(self):
        data = self._tagged(_data(1, unit="bar"), is_tag=True, is_field=False)
        self.assertEqual((data.fields, data.tags), ({"value": 1}, {"unit": "bar", "site": "Stuttgart"}))

    def test_the_values_are_added_to_both(self):
        data = self._tagged(_data(1), is_tag=True, is_field=True)
        self.assertEqual((data.fields, data.tags), ({"value": 1, "site": "Stuttgart"}, {"site": "Stuttgart"}))

    def test_the_existing_fields_are_replaced_if_asked(self):
        data = self._tagged(_data(1, unit="bar"), replace_existing=True)
        self.assertEqual((data.fields, data.tags), ({"site": "Stuttgart"}, {"unit": "bar"}))

    def test_the_existing_tags_are_replaced_if_asked(self):
        data = self._tagged(_data(1, unit="bar"), replace_existing=True, is_tag=True, is_field=False)
        self.assertEqual((data.fields, data.tags), ({"value": 1}, {"site": "Stuttgart"}))

    def test_the_data_object_is_available_while_the_module_runs(self):
        tag, data = self._tag(), _data(1)
        tag.run(data)
        self.assertTrue(_handled("tag"))
        self.assertEqual(tag.seen, [data])

    def test_an_async_run_is_awaited(self):
        class AsyncTag(_Tag):
            async def _run(self) -> dict:
                await asyncio.sleep(0)
                return {"site": "Berlin"}

        data = self._tagged(_data(1), AsyncTag)
        self.assertEqual(data.fields["site"], "Berlin")

    def test_an_inactive_module_does_nothing(self):
        tag = self._tag(active=False)
        tag.run(_data(1))
        self.assertEqual(len(tag.inbox), 0)
        self.assertEqual(tag.seen, [])
        self.forwarded.assert_not_called()

    def test_an_error_is_logged_and_counted_and_nothing_is_forwarded(self):
        class Failing(_Tag):
            def _run(self) -> dict:
                raise KeyError("site")

        tag = self._tag(Failing)
        with self.assertLogs(tag.logger, level="ERROR"):
            tag.run(_data(1))
            self.assertTrue(_handled("tag"))
        self.forwarded.assert_not_called()
        self.assertEqual(_totals("tag"), {"received": 1, "processed": 0, "errors": 1, "drops": 0})

    def test_what_was_received_and_processed_is_counted(self):
        tag = self._tag()
        tag.run(_data(1), flow=_flow())
        self.assertTrue(_handled("tag"))
        self.assertEqual(_totals("tag"), {"received": 1, "processed": 1, "errors": 0, "drops": 0})
        self.assertEqual(metrics_registry.get("tag").snapshot()["queue_wait_ms"]["sample_count"], 1)


class _Processor(AbstractProcessorModule):
    field_requirements = ["(key value with int)"]
    tag_requirements = ["(keys == 0)"]

    def __init__(self, configuration, thread_safe: bool = False):
        super().__init__(configuration=configuration, thread_safe=thread_safe)
        self.received = Received()
        self.threads: set[int] = set()

    def _run(self, data: models.Data) -> models.Data:
        self.threads.add(threading.get_ident())
        self.received.append(data.fields["value"])
        data.fields["value"] += 1
        return data


class TestProcessorModule(GlobalStateTestCase):
    """
    A processor transforms the data objects meeting its requirements and forwards what its _run returns.
    """

    def _processor(self, cls=_Processor, **kwargs):
        processor = cls(models.ProcessorModule(id="processor", module_name="processors.test.module_1"), **kwargs)
        processor.started.set()
        self.addCleanup(processor._release_event_loop)
        self.addCleanup(_deactivate, processor)
        patcher = mock.patch.object(processor, "_call_links")
        self.forwarded = patcher.start()
        self.addCleanup(patcher.stop)
        return processor

    def test_the_transformed_data_is_forwarded(self):
        data = _data(1)
        self._processor().run(data)
        self.assertTrue(_handled("processor"))
        self.forwarded.assert_called_once_with(data)
        self.assertEqual(data.fields["value"], 2)
        self.assertEqual(_totals("processor"), {"received": 1, "processed": 1, "errors": 0, "drops": 0})

    def test_what_is_forwarded_carries_on_the_flow_of_the_data_object(self):
        class Replacing(_Processor):
            def _run(self, data: models.Data) -> models.Data:
                return models.Data(measurement="replaced", fields={"value": 0})

        flow = _flow()
        processor = self._processor(Replacing)
        flows = []
        self.forwarded.side_effect = lambda data: flows.append(current_flow.get())
        processor.run(_data(1), flow=flow)
        self.assertTrue(_handled("processor"))
        (replacement,) = self.forwarded.call_args.args
        self.assertEqual(replacement.measurement, "replaced")
        self.assertEqual(flows, [flow])

    def test_an_async_run_sees_the_flow_of_its_data_object(self):
        flows = []

        class AsyncProcessor(_Processor):
            async def _run(self, data: models.Data) -> models.Data:
                await asyncio.sleep(0)
                flows.append(current_flow.get())
                return data

        flow = _flow()
        self._processor(AsyncProcessor).run(_data(1), flow=flow)
        self.assertTrue(_handled("processor"))
        self.assertEqual(flows, [flow])

    def test_the_sender_of_the_data_object_is_known_while_it_is_processed(self):
        senders = []

        class Recording(_Processor):
            def _run(self, data: models.Data) -> models.Data:
                senders.append(self.current_sender)
                return data

        class AsyncRecording(_Processor):
            async def _run(self, data: models.Data) -> models.Data:
                await asyncio.sleep(0)
                senders.append(self.current_sender)
                return data

        for cls in (Recording, AsyncRecording):
            with self.subTest(cls.__name__):
                senders.clear()
                processor = self._processor(cls)
                processor.run(_data(1), sender="first")
                processor.run(_data(2))
                self.assertTrue(wait_for(lambda: len(senders) == 2))
                self.assertEqual(senders, ["first", None])
                self.assertIsNone(processor.current_sender, "The sender is only known while processing.")

    def _assert_returning_none_drops_the_data_object(self, thread_safe: bool):
        class Dropping(_Processor):
            def _run(self, data: models.Data) -> Optional[models.Data]:
                return None

        processor = self._processor(Dropping, thread_safe=thread_safe)
        with self.assertNoLogs(processor.logger, level="ERROR"):
            processor.run(_data(1))
            self.assertTrue(_handled("processor"))
        self.forwarded.assert_not_called()
        self.assertEqual(_totals("processor"), {"received": 1, "processed": 1, "errors": 0, "drops": 0})

    def test_returning_none_drops_the_data_object(self):
        self._assert_returning_none_drops_the_data_object(thread_safe=False)

    def test_returning_none_drops_the_data_object_of_a_thread_safe_processor(self):
        self._assert_returning_none_drops_the_data_object(thread_safe=True)

    def test_data_not_meeting_the_field_requirements_is_not_processed(self):
        processor = self._processor()
        with self.assertLogs(processor.logger, level="ERROR") as logs:
            processor.run(_data("1"))
        self.assertIn("Invalid field input data", logs.output[0])
        self.assertEqual(len(processor.inbox), 0)
        self.assertEqual(_totals("processor")["errors"], 1)

    def test_data_not_meeting_the_tag_requirements_is_not_processed(self):
        processor = self._processor()
        with self.assertLogs(processor.logger, level="ERROR") as logs:
            processor.run(_data(1, unit="bar"))
        self.assertIn("Invalid tag input data", logs.output[0])
        self.assertEqual(len(processor.inbox), 0)

    def test_data_without_a_measurement_is_not_processed(self):
        processor = self._processor()
        processor.run(_data(1, measurement=""))
        self.assertEqual(len(processor.inbox), 0)
        self.assertEqual(processor._consumers, {}, "A thread was started for nothing.")

    def test_an_async_run_is_awaited(self):
        class AsyncProcessor(_Processor):
            async def _run(self, data: models.Data) -> models.Data:
                await asyncio.sleep(0)
                data.fields["value"] *= 10
                return data

        data = _data(2)
        self._processor(AsyncProcessor).run(data)
        self.assertTrue(_handled("processor"))
        self.assertEqual(data.fields["value"], 20)

    def test_an_inactive_module_does_nothing(self):
        processor = self._processor()
        processor.active = False
        processor.run(_data(1))
        self.assertEqual(len(processor.inbox), 0)
        self.assertIsNone(metrics_registry.get("processor").snapshot()["processing_time_ms"]["mean"])

    def test_an_error_is_logged_and_counted(self):
        class Failing(_Processor):
            def _run(self, data: models.Data) -> models.Data:
                raise ZeroDivisionError("division by zero")

        processor = self._processor(Failing)
        with self.assertLogs(processor.logger, level="ERROR"):
            processor.run(_data(1))
            self.assertTrue(_handled("processor"))
        self.forwarded.assert_not_called()
        self.assertEqual(_totals("processor")["errors"], 1)

    def test_the_data_is_processed_on_a_thread_of_the_module(self):
        processor = self._processor()
        processor.run(_data(1))
        self.assertTrue(processor.received.wait_for(1))
        self.assertNotIn(threading.get_ident(), processor.threads, "_run was called on the calling thread.")

    def test_a_thread_safe_processor_works_off_its_inbox_in_order_on_one_thread(self):
        processor = self._processor(thread_safe=True)
        processor.configuration.worker_count = 3

        for value in range(20):
            processor.run(_data(value))

        self.assertTrue(processor.received.wait_for(20))
        self.assertEqual(processor.received.items, list(range(20)))
        self.assertEqual(len(processor.threads), 1)
        self.assertTrue(wait_for(lambda: self.forwarded.call_count == 20))

    def test_a_thread_safe_processor_resolves_local_variables_against_the_data_object_it_processes(self):
        class Resolving(_Processor):
            def __init__(self, configuration, thread_safe: bool = False):
                super().__init__(configuration=configuration, thread_safe=thread_safe)
                self.running = threading.Event()
                self.proceed = threading.Event()

            def _run(self, data: models.Data) -> models.Data:
                self.running.set()
                self.proceed.wait(TIMEOUT)
                self.received.append(self.dyn_value("${local.value}"))
                return data

        processor = self._processor(Resolving, thread_safe=True)

        processor.run(_data(1))
        self.assertTrue(processor.running.wait(TIMEOUT))
        # Arrives while _run is still busy with the first data object, so it waits in the inbox.
        processor.run(_data(2))
        processor.proceed.set()

        self.assertTrue(processor.received.wait_for(2))
        self.assertEqual(processor.received.items, [1, 2], "A waiting data object was resolved instead.")

    def _assert_local_variables_are_those_of_the_own_data_object(self, cls):
        """
        Two threads of the module process a data object each at the same time, and resolve ${local.value} only once
        both of them have started.

        :param cls: The processor. It waits for `both` in _run, before it appends the given and the resolved value.
        """
        processor = self._processor(cls)
        processor.configuration.worker_count = 2
        processor.run(_data(1))
        processor.run(_data(2))
        self.assertTrue(processor.received.wait_for(2))
        self.assertEqual(sorted(processor.received.items), [(1, 1), (2, 2)])

    def test_local_variables_are_those_of_the_own_data_object_with_several_threads(self):
        class Resolving(_Processor):
            both = threading.Barrier(2)

            def _run(self, data: models.Data) -> None:
                self.both.wait(TIMEOUT)
                self.received.append((data.fields["value"], self.dyn_value("${local.value}", int)))

        self._assert_local_variables_are_those_of_the_own_data_object(Resolving)

    def test_local_variables_are_those_of_the_own_data_object_in_an_async_run(self):
        class Resolving(_Processor):
            started_runs = 0

            async def _run(self, data: models.Data) -> None:
                self.started_runs += 1
                while self.started_runs < 2:
                    await asyncio.sleep(0.001)
                self.received.append((data.fields["value"], self.dyn_value("${local.value}", int)))

        self._assert_local_variables_are_those_of_the_own_data_object(Resolving)

    def test_a_module_may_name_the_data_object_local_variables_are_resolved_against(self):
        class Splitting(_Processor):
            def _run(self, data: models.Data) -> None:
                for value in (10, 20):
                    self.current_input_data = _data(value)
                    self.received.append(self.dyn_value("${local.value}", int))

        processor = self._processor(Splitting)
        processor.run(_data(1))
        self.assertTrue(processor.received.wait_for(2))
        self.assertEqual(processor.received.items, [10, 20])

    def test_a_thread_of_its_own_resolves_local_variables_against_the_last_data_object(self):
        """
        E.g. the one of a module which collects data objects and writes them once in a while.
        """
        processor = self._processor()
        processor.run(_data(1, measurement="temperature"))
        processor.run(_data(2, measurement="pressure"))
        self.assertTrue(_handled("processor", 2))
        self.assertEqual(processor.dyn_value("${local.measurement}"), "pressure")

    def test_a_buffer_module_does_not_see_the_data_object_of_the_module_it_buffers_for(self):
        """
        It is called on the thread of that module.
        """
        class Resolving(Buffer):
            seen = "nothing"

            def store_buffer_data(self, module_id: str, data: models.Data) -> bool:
                self.seen = self.current_input_data
                return super().store_buffer_data(module_id, data)

        class Unreachable(_Output):
            def _run(self, data: models.Data):
                self.received.append(data)
                raise DestinationUnreachable("The broker does not answer.")

        buffer = Resolving(models.OutputModule(id="buffer", module_name="outputs.test.buffer_1", is_buffer=True))
        self.pipeline.buffer = buffer
        self.addCleanup(buffer._release_event_loop)
        output = Unreachable(models.OutputModule(id="output", module_name="outputs.test.collector_1", buffered=True))
        self.put("output", output)
        self.addCleanup(output._release_event_loop)
        self.addCleanup(_deactivate, output)
        output.started.set()

        output.run(_data(1))

        self.assertTrue(wait_for(lambda: buffer.stored["output_buffer"]))
        self.assertIsNone(buffer.seen)


def _deactivate(module):
    """
    Lets the threads working off the inbox of a module leave. They notice at once and are not waited for: they touch
    nothing a later test uses.
    """
    module.active = False
    if module.inbox is not None:
        module.inbox.wake()


class _Output(AbstractOutputModule):
    field_requirements = ["(key value with int)"]

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.received = Received()
        self.failing: set = set()

    def _run(self, data: models.Data):
        if data.fields["value"] in self.failing:
            raise ConnectionError("The database is not reachable.")
        self.received.append(data.fields["value"])


class _Unreachable(_Output):
    """
    An output module whose destination is down until it is said to be reachable. Says so meanwhile, as the documentation
    of _run asks for.
    """

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.reachable = False
        self.attempts = Received()

    def _run(self, data: models.Data):
        self.attempts.append(data.fields["value"])
        if not self.reachable:
            raise DestinationUnreachable("The broker does not answer.")
        self.received.append(data.fields["value"])


class _AsyncBuffer(Buffer):
    """
    A buffer module whose buffer methods are async, as those of a buffer with an async client are.
    """

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.threads: set[str] = set()
        """The names of the threads the buffer methods ran on."""

    async def store_buffer_data(self, module_id: str, data: models.Data) -> bool:
        self.threads.add(threading.current_thread().name)
        await asyncio.sleep(0)
        return Buffer.store_buffer_data(self, module_id, data)

    async def get_buffer_data(self, module_id: str) -> Optional[models.Data]:
        self.threads.add(threading.current_thread().name)
        await asyncio.sleep(0)
        return Buffer.get_buffer_data(self, module_id)


class _Polling(AbstractVariableModule):
    """
    A variable module reading its source - what the test left in `readings` - again and again.
    """

    @dataclass
    class Configuration(models.VariableModule):
        """
        The configuration model of the module.
        """
        interval: float = field(metadata=dict(description="The interval in seconds.", required=False), default=0.0)
        only_forward_on_change: bool = field(metadata=dict(description="Only changes?", required=False), default=False)

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.readings: list = []
        """What the next calls of _run return, or raise. The last one is repeated."""
        self.reads: list[float] = []
        """When _run was called."""

    def _run(self):
        self.reads.append(time.monotonic())
        reading = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        if isinstance(reading, Exception):
            raise reading
        return reading() if callable(reading) else reading


class TestPollingVariableModule(GlobalStateTestCase):
    """
    A variable module implementing _run is read every `interval` seconds, or once without an interval.
    """

    def _variable(self, *readings, cls: type[_Polling] = _Polling, **parameters) -> _Polling:
        variable = cls(cls.Configuration(id="variable", module_name="inputs.test.polling_1.variable",
                                         measurement="machine", **parameters))
        variable.readings = list(readings)
        self.put("variable", variable)
        self.addCleanup(variable._release_event_loop)
        self.forwarded = Received()
        self.enterContext(mock.patch.object(AbstractModule, "_call_links",
                                            lambda module, data: self.forwarded.append(data)))
        return variable

    def _start(self, variable: _Polling) -> threading.Thread:
        """Starts the module on a thread of its own, as the pipeline does, and stops it when the test ends."""
        thread = threading.Thread(target=variable._invoke, args=(variable.start,))
        self.addCleanup(thread.join, TIMEOUT)
        self.addCleanup(setattr, variable, "active", False)
        thread.start()
        return thread

    def _fields(self) -> list[dict]:
        return [data.fields for data in self.forwarded.items]

    def test_without_an_interval_it_is_read_once(self):
        variable = self._variable({"speed": 5})
        variable.start()
        self.assertEqual(self._fields(), [{"speed": 5}])
        self.assertEqual(self.forwarded.items[0].measurement, "machine")

    def test_it_is_read_again_after_the_interval(self):
        variable = self._variable({"speed": 1}, {"speed": 2}, {"speed": 3}, interval=0.02)
        self._start(variable)
        self.assertTrue(self.forwarded.wait_for(3))
        self.assertEqual(self._fields()[:3], [{"speed": 1}, {"speed": 2}, {"speed": 3}])

    def test_a_data_object_is_forwarded_as_it_is(self):
        data = _data(1, measurement="own")
        self._variable(data).start()
        self.assertIs(self.forwarded.items[0], data)

    def test_several_data_objects_are_forwarded_one_by_one(self):
        self._variable([_data(1), {"value": 2}]).start()
        self.assertEqual(self._fields(), [{"value": 1}, {"value": 2}])

    def test_a_run_may_yield_its_data_objects(self):
        def rows():
            yield _data(1)
            self.assertEqual(len(self.forwarded.items), 1, "The first one waited for the second one.")
            yield _data(2)

        self._variable(rows).start()
        self.assertEqual(self._fields(), [{"value": 1}, {"value": 2}])

    def test_nothing_is_forwarded_if_there_is_nothing(self):
        self._variable(None).start()
        self.assertEqual(self.forwarded.items, [])

    def test_only_changes_are_forwarded_if_configured(self):
        variable = self._variable({"speed": 1}, {"speed": 1}, {"speed": 2}, None, {"speed": 2}, {"speed": 1},
                                  {"speed": 1}, interval=0.01, only_forward_on_change=True)
        self._start(variable)
        self.assertTrue(wait_for(lambda: len(variable.reads) > 8))
        self.assertEqual(self._fields(), [{"speed": 1}, {"speed": 2}, {"speed": 1}])

    def _changes(self, *readings) -> list:
        """
        :param readings: What each reading returns, a list of data objects each.
        :returns: The data objects forwarded if only changes are.
        """
        variable = self._variable(*[(lambda reading=reading: iter(reading)) for reading in readings], interval=0.01,
                                  only_forward_on_change=True)
        self._start(variable)
        self.assertTrue(wait_for(lambda: len(variable.reads) > len(readings) + 1))
        return self.forwarded.items

    def _values(self, *readings) -> list:
        """The same with a value for each data object."""
        return [data.fields["value"] for data in self._changes(*[[_data(value) for value in reading]
                                                                 for reading in readings])]

    def test_only_the_changed_ones_of_several_data_objects_are_forwarded(self):
        self.assertEqual(self._values([1, 2, 3], [1, 2, 3], [1, 5, 3]), [1, 2, 3, 5])

    def test_an_added_data_object_is_a_change_whatever_its_values_are(self):
        self.assertEqual(self._values([1], [1, 1], [1, 1, 1]), [1, 1, 1])

    def test_a_data_object_which_was_gone_is_forwarded_again(self):
        self.assertEqual(self._values([1, 2], [1], [1, 2]), [1, 2, 2])

    def test_a_reading_without_data_is_no_change(self):
        self.assertEqual(self._values([1, 2], [], [1, 2], [1, 3]), [1, 2, 3])

    def test_another_tag_or_measurement_is_a_change_and_another_time_is_not(self):
        def data(**values):
            return models.Data(**{"measurement": "machine", "fields": {"value": 1}, **values})

        first, tagged, renamed = data(), data(tags={"tool": 2}), data(tags={"tool": 2}, measurement="other")
        self.assertEqual(self._changes([first], [data()], [tagged], [renamed]), [first, tagged, renamed])

    def test_a_change_which_was_not_forwarded_is_forwarded_with_the_next_reading(self):
        def failing():
            yield _data(1)
            raise ConnectionError("The machine does not answer.")

        variable = self._variable(failing, lambda: iter([_data(1), _data(2)]), interval=0.01,
                                  only_forward_on_change=True)
        with self.assertLogs(variable.logger, level="ERROR"):
            self._start(variable)
            self.assertTrue(wait_for(lambda: len(variable.reads) > 3))
        self.assertEqual([fields["value"] for fields in self._fields()], [1, 2])

    def test_a_change_is_forwarded_before_the_next_data_object_is_requested(self):
        def rows():
            yield _data(1)
            self.assertEqual(len(self.forwarded.items), 1, "The first one waited for the second one.")
            yield _data(2)

        self._variable(rows, only_forward_on_change=True).start()
        self.assertEqual([fields["value"] for fields in self._fields()], [1, 2])

    def test_a_change_within_the_same_dict_is_a_change(self):
        class Counting(_Polling):
            state = {"count": 0}

            def _run(self):
                self.state["count"] += 1
                return self.state

        variable = self._variable(cls=Counting, interval=0.01, only_forward_on_change=True)
        self._start(variable)
        self.assertTrue(self.forwarded.wait_for(3))

    def test_a_module_may_have_a_read_method_of_its_own(self):
        class Reading(_Polling):
            def _read(self):
                raise AssertionError("This one is not the method of the base class.")

        self._variable({"speed": 5}, cls=Reading).start()
        self.assertEqual(self._fields(), [{"speed": 5}])

    def test_an_error_is_reported_and_it_is_read_again(self):
        variable = self._variable(ConnectionError("The machine does not answer."), {"speed": 1}, interval=0.01)
        with self.assertLogs(variable.logger, level="ERROR") as logs:
            self._start(variable)
            self.assertTrue(self.forwarded.wait_for(1))
        self.assertIn("The machine does not answer.", logs.output[0])
        self.assertEqual(_totals("variable")["errors"], 1)

    def test_an_async_run_is_awaited(self):
        class AsyncPolling(_Polling):
            async def _run(self):
                await asyncio.sleep(0)
                return super()._run()

        self._variable({"speed": 5}, cls=AsyncPolling).start()
        self.assertEqual(self._fields(), [{"speed": 5}])

    def test_the_time_reading_takes_is_part_of_the_interval(self):
        def slow():
            time.sleep(0.05)
            return {"speed": 1}

        variable = self._variable(slow, interval=0.1)
        self._start(variable)
        self.assertTrue(wait_for(lambda: len(variable.reads) > 5))
        self.assertAlmostEqual((variable.reads[5] - variable.reads[0]) / 5, 0.1, delta=0.03)

    def test_a_reading_longer_than_the_interval_is_reported_once(self):
        def slow():
            time.sleep(0.02)
            return {"speed": 1}

        variable = self._variable(slow, interval=0.01)
        with self.assertLogs(variable.logger, level="WARNING") as logs:
            self._start(variable)
            self.assertTrue(self.forwarded.wait_for(4))
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("The interval", logs.output[0])

    def test_it_is_ready_as_soon_as_it_is_read(self):
        variable = self._variable({"speed": 1}, interval=60)
        self._start(variable)
        self.assertTrue(variable.started.wait(TIMEOUT))

    def test_the_stop_does_not_wait_for_the_interval(self):
        variable = self._variable({"speed": 1}, interval=60)
        thread = self._start(variable)
        self.assertTrue(self.forwarded.wait_for(1))
        variable.active = False
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())

    def test_a_module_stopped_while_reading_forwards_nothing(self):
        def stopped():
            variable.active = False
            return {"speed": 1}

        variable = self._variable(stopped, interval=0.01)
        variable.start()
        self.assertEqual(self.forwarded.items, [])

    def test_an_error_due_to_the_stop_is_not_reported(self):
        """
        The input module closes its connection while the variable module reads with it.
        """
        def closed():
            variable.active = False
            raise ConnectionError("The connection is closed.")

        variable = self._variable(closed, interval=0.01)
        with self.assertNoLogs(variable.logger, level="WARNING"):
            variable.start()

    def test_a_module_without_a_run_is_not_read(self):
        """
        E.g. one forwarding the messages of a broker, from the callback of its client.
        """
        variable = AbstractVariableModule(models.VariableModule(id="variable", module_name="inputs.test.a_1.variable"))
        variable.start()
        self.assertFalse(variable.started.is_set(), "It is ready once its start method returned.")


class TestOutputModule(GlobalStateTestCase):
    """
    An output module takes the data objects meeting its requirements into its inbox and stores them on a thread of its
    own. What can not be stored is handed to the buffer module, if the output module is buffered and there is one.
    """

    def _output(self, ready: bool = True, cls: type[_Output] = _Output, buffered: bool = True) -> _Output:
        output = cls(models.OutputModule(id="output", module_name="outputs.test.collector_1", buffered=buffered))
        self.put("output", output)
        self.addCleanup(output._release_event_loop)
        self.addCleanup(_deactivate, output)
        if ready:
            output.started.set()
        return output

    def _buffer(self, cls: type[Buffer] = Buffer) -> Buffer:
        buffer = cls(models.OutputModule(id="buffer", module_name="outputs.test.buffer_1", is_buffer=True))
        self.put("buffer", buffer)
        self.pipeline.buffer = buffer
        # An async buffer opens an event loop of its own, which is closed in the background.
        self.addCleanup(lambda: wait_for(lambda: not _event_loop_threads("buffer")))
        self.addCleanup(buffer._release_event_loop)
        self.addCleanup(_deactivate, buffer)
        return buffer

    def test_data_is_stored_once_the_module_is_ready(self):
        output = self._output(ready=False)
        output.run(_data(1))

        self.assertFalse(output.received.wait_for(1, timeout=0.2), "Data was stored before the module was ready.")
        output.started.set()
        self.assertTrue(output.received.wait_for(1))
        self.assertTrue(wait_for(lambda: _totals("output")["processed"] == 1))

    def test_the_last_data_is_kept_by_the_module(self):
        output, data = self._output(), _data(1)
        output.run(data)
        self.assertIs(output.last_data, data)

    def test_data_arriving_while_the_module_is_being_removed_is_still_stored(self):
        output, data = self._output(), _data(1)
        del self.pipeline.modules["output"]
        output.run(data)
        self.assertTrue(output.received.wait_for(1))
        self.assertIs(output.last_data, data)

    def test_an_async_run_is_awaited(self):
        class AsyncOutput(_Output):
            async def _run(self, data: models.Data):
                await asyncio.sleep(0)
                self.received.append(data.fields["value"] * 10)

        output = AsyncOutput(models.OutputModule(id="output", module_name="outputs.test.collector_1"))
        self.addCleanup(output._release_event_loop)
        self.addCleanup(_deactivate, output)
        output.started.set()
        output.run(_data(1))
        self.assertTrue(output.received.wait_for(1))
        self.assertEqual(output.received.items, [10])

    def test_data_not_meeting_the_requirements_is_not_stored(self):
        output = self._output()
        with self.assertLogs(output.logger, level="ERROR") as logs:
            output.run(_data("1"))
        self.assertIn("Invalid field input data", logs.output[0])
        self.assertEqual(len(output.inbox), 0)
        self.assertEqual(_totals("output")["errors"], 1)

    def test_data_without_a_measurement_is_not_stored(self):
        output = self._output()
        output.run(_data(1, measurement=""))
        self.assertEqual(len(output.inbox), 0)
        self.assertEqual(_totals("output")["received"], 1)

    def test_an_inactive_module_does_nothing(self):
        output = self._output()
        output.active = False
        output.run(_data(1))
        self.assertEqual(len(output.inbox), 0)
        self.assertEqual(output._consumers, {})

    def test_a_data_object_which_fails_does_not_stop_the_others(self):
        output = self._output()
        output.failing = {2}
        with self.assertLogs(output.logger, level="ERROR") as logs:
            for value in (1, 2, 3):
                output.run(_data(value))
            self.assertTrue(output.received.wait_for(2))
        self.assertEqual(output.received.items, [1, 3])
        self.assertIn("The database is not reachable.", logs.output[0])
        self.assertTrue(wait_for(lambda: _totals("output") == {"received": 3, "processed": 2, "errors": 1,
                                                               "drops": 0}))

    def test_the_flow_of_a_data_object_ends_at_the_output(self):
        output = self._output()
        output.run(_data(1), flow=_flow("source"))
        self.assertTrue(wait_for(lambda: "source->output" in metrics_registry.snapshot()["flows"]))
        self.assertEqual(metrics_registry.get("output").snapshot()["queue_wait_ms"]["sample_count"], 1)

    def test_an_output_stores_one_data_object_at_a_time(self):
        output = self._output()
        output.configuration.worker_count = 3
        for value in range(20):
            output.run(_data(value))
        self.assertTrue(output.received.wait_for(20))
        self.assertEqual(output.received.items, list(range(20)))
        self.assertEqual(len({thread.ident for thread in output._consumers}), 1)

    def test_data_is_buffered_under_the_id_of_the_module(self):
        output, buffer = self._output(), self._buffer()
        first, second = _data(1), _data(2)

        output._buffer_unstored([first], DestinationUnreachable("The broker does not answer."))
        output._buffer_unstored([second], ValueError("The topic is not valid."))

        self.assertEqual(dict(buffer.stored), {"output_buffer": [first], "output_bin": [second]})
        self.assertIs(output._get_buffer(), first)
        self.assertIsNone(output._get_buffer(), "Invalid data is never handed back.")

    def test_a_module_collecting_data_objects_buffers_all_it_could_not_store(self):
        output, buffer = self._output(), self._buffer()
        batch = [_data(1), _data(2), _data(3)]
        output._buffer_unstored(batch, DestinationUnreachable("The database does not answer."))
        self.assertEqual(buffer.stored["output_buffer"], batch)

    def test_data_whose_destination_is_not_reachable_is_buffered_as_it_arrived(self):
        """
        Whatever _run did to it before: it is stored with the next attempt.
        """
        class Emptying(_Output):
            def _run(self, data: models.Data):
                data.fields.pop("value")
                raise DestinationUnreachable("The server does not answer.")

        self.patch_config(RETRY_INTERVAL=60)
        output, buffer = self._output(cls=Emptying), self._buffer()
        output.run(_data(1))
        self.assertTrue(wait_for(lambda: self._buffered(buffer) == [1]), buffer.stored)

    def test_data_which_can_not_be_stored_goes_to_the_bin_and_is_not_tried_again(self):
        self.patch_config(RETRY_INTERVAL=0.01)
        output, buffer = self._output(), self._buffer()
        output.failing = {1}

        with self.assertLogs(output.logger, level="ERROR") as logs:
            for value in (1, 2, 3):
                output.run(_data(value))
            self.assertTrue(output.received.wait_for(2))
            self.assertFalse(output.received.wait_for(3, timeout=0.2))

        self.assertEqual(len(logs.output), 1, "It was tried again.")
        self.assertEqual([data.fields["value"] for data in buffer.stored["output_bin"]], [1])
        self.assertEqual(self._buffered(buffer), [])

    def test_data_is_tried_again_if_the_module_has_not_connected_yet(self):
        """
        The data is processed once the start took too long, and fails as there is no connection - not due to the data.
        """
        self.patch_config(RETRY_INTERVAL=60, START_TIMEOUT=0)
        output, buffer = self._output(ready=False), self._buffer()
        output.failing = {1}
        output.run(_data(1))
        self.assertTrue(wait_for(lambda: self._buffered(buffer) == [1]), buffer.stored)

    def test_data_which_could_not_be_stored_is_an_error(self):
        output, _ = self._unreachable(retry_interval=60)
        with self.assertLogs(output.logger, level="ERROR") as logs:
            output.run(_data(1))
            self.assertTrue(wait_for(lambda: _totals("output")["errors"] == 1))
        self.assertIn("The broker does not answer.", logs.output[0])
        self.assertEqual(_totals("output")["processed"], 0)

    def test_the_loss_of_data_is_reported_once_until_data_is_stored_again(self):
        output = self._output(cls=_Unreachable, buffered=False)

        def lost(count: int) -> int:
            """Sends the data objects, and returns how often their loss was reported."""
            errors = _totals("output")["errors"]
            with self.assertLogs(output.logger, level="ERROR") as logs:
                for value in range(count):
                    output.run(_data(value))
                self.assertTrue(wait_for(lambda: _totals("output")["errors"] == errors + count))
            return sum("lost" in line for line in logs.output)

        self.assertEqual(lost(3), 1)
        output.reachable = True
        output.run(_data(1))
        self.assertTrue(output.received.wait_for(1))
        output.reachable = False
        self.assertEqual(lost(2), 1)

    def test_without_a_buffer_nothing_is_buffered(self):
        output = self._output()
        output._buffer_unstored([_data(1)], DestinationUnreachable("The broker does not answer."))
        self.assertIsNone(output._get_buffer())

    def test_a_failing_buffer_is_reported(self):
        class Failing(Buffer):
            def store_buffer_data(self, module_id: str, data: models.Data) -> bool:
                raise OSError("Disk full.")

            def get_buffer_data(self, module_id: str) -> Optional[models.Data]:
                raise OSError("Disk gone.")

        class AsyncFailing(Buffer):
            async def store_buffer_data(self, module_id: str, data: models.Data) -> bool:
                raise OSError("Disk full.")

            async def get_buffer_data(self, module_id: str) -> Optional[models.Data]:
                raise OSError("Disk gone.")

        output = self._output()
        for cls in (Failing, AsyncFailing):
            with self.subTest(cls.__name__):
                self._buffer(cls)
                with self.assertLogs(output.logger, level="ERROR") as logs:
                    output._buffer_unstored([_data(1)], ValueError("The topic is not valid."))
                    self.assertIsNone(output._get_buffer())
                self.assertEqual(len(logs.output), 2)
                self.assertIn("Disk full.", logs.output[0])
                self.assertIn("Disk gone.", logs.output[1])

    def test_an_async_buffer_is_awaited_on_its_own_event_loop(self):
        buffer, output = self._buffer(_AsyncBuffer), self._output()
        first, second = _data(1), _data(2)

        output._buffer_unstored([first], DestinationUnreachable("The broker does not answer."))
        output._buffer_unstored([second], ValueError("The topic is not valid."))

        self.assertEqual(dict(buffer.stored), {"output_buffer": [first], "output_bin": [second]})
        self.assertIs(output._get_buffer(), first)
        self.assertIsNone(output._get_buffer(), "Invalid data is never handed back.")
        self.assertEqual(buffer.threads, {"Loop_buffer"})

    def test_buffered_data_of_an_async_buffer_is_stored_before_new_data(self):
        buffer, output = self._buffer(_AsyncBuffer), self._output()
        buffer.stored["output_buffer"] = [_data(1), _data(2)]

        output.run(_data(3))

        self.assertTrue(output.received.wait_for(3))
        self.assertEqual(output.received.items, [1, 2, 3])

    def test_data_an_async_run_can_not_store_is_buffered(self):
        class AsyncOutput(_Output):
            async def _run(self, data: models.Data):
                await asyncio.sleep(0)
                raise ValueError("The topic is not valid.")

        buffer, output = self._buffer(_AsyncBuffer), self._output(cls=AsyncOutput)
        output.run(_data(1))

        self.assertTrue(wait_for(lambda: buffer.stored["output_bin"]))
        self.assertEqual([data.fields["value"] for data in buffer.stored["output_bin"]], [1])
        self.assertEqual(buffer.threads, {"Loop_buffer"})

    def test_a_module_which_is_not_buffered_leaves_the_buffer_alone(self):
        buffer, output = self._buffer(), self._output(buffered=False)
        buffer.stored["output_buffer"] = [_data(1)]

        output._buffer_unstored([_data(2)], DestinationUnreachable("The broker does not answer."))
        output._buffer_unstored([_data(3)], ValueError("The topic is not valid."))
        self.assertIsNone(output._get_buffer())

        self.assertEqual([data.fields["value"] for data in buffer.stored["output_buffer"]], [1])
        self.assertNotIn("output_bin", buffer.stored)

    def test_buffered_data_is_stored_before_new_data(self):
        output, buffer = self._output(), self._buffer()
        buffer.stored["output_buffer"] = [_data(1), _data(2)]

        output.run(_data(3))

        self.assertTrue(output.received.wait_for(3))
        self.assertEqual(output.received.items, [1, 2, 3])

    def _unreachable(self, retry_interval: float) -> tuple["_Unreachable", Buffer]:
        """
        :param retry_interval: The seconds until the output tries the buffered data again.
        :returns: A buffered output whose destination is down, and its buffer.
        """
        self.patch_config(RETRY_INTERVAL=retry_interval)
        return self._output(cls=_Unreachable), self._buffer()

    def _buffered(self, buffer: Buffer) -> list[int]:
        return [data.fields["value"] for data in buffer.stored["output_buffer"]]

    def test_a_destination_which_is_down_is_left_alone_for_the_retry_interval(self):
        output, buffer = self._unreachable(retry_interval=60)

        output.run(_data(1))

        self.assertTrue(output.attempts.wait_for(1))
        self.assertFalse(output.attempts.wait_for(2, timeout=0.3), "It was tried again at once.")
        self.assertEqual(self._buffered(buffer), [1])

    def test_new_data_is_taken_from_the_inbox_while_the_destination_is_down(self):
        output, buffer = self._unreachable(retry_interval=60)

        for value in (1, 2, 3):
            output.run(_data(value))

        self.assertTrue(wait_for(lambda: self._buffered(buffer) == [1, 2, 3]), self._buffered(buffer))
        self.assertEqual(len(output.inbox), 0)

    def test_the_buffered_data_is_tried_again_after_the_retry_interval(self):
        output, _ = self._unreachable(retry_interval=0.05)

        output.run(_data(1))

        self.assertTrue(output.attempts.wait_for(2), "It was not tried again without new data.")
        output.reachable = True
        self.assertTrue(output.received.wait_for(1))
        self.assertEqual(output.received.items, [1])

    def test_the_buffered_data_is_stored_as_soon_as_new_data_could_be_stored(self):
        output, buffer = self._unreachable(retry_interval=60)
        for value in (1, 2):
            output.run(_data(value))
        self.assertTrue(wait_for(lambda: self._buffered(buffer) == [1, 2]), self._buffered(buffer))

        output.reachable = True
        output.run(_data(3))

        self.assertTrue(output.received.wait_for(3), "The buffered data waited for the retry interval.")
        self.assertEqual(output.received.items, [3, 1, 2])

    def test_data_an_async_run_can_not_deliver_is_not_tried_again_at_once_either(self):
        class AsyncUnreachable(_Unreachable):
            async def _run(self, data: models.Data):
                self.attempts.append(data.fields["value"])
                raise DestinationUnreachable("The broker does not answer.")

        self.patch_config(RETRY_INTERVAL=60)
        self._buffer()
        output = self._output(cls=AsyncUnreachable)

        output.run(_data(1))

        self.assertTrue(output.attempts.wait_for(1))
        self.assertFalse(output.attempts.wait_for(2, timeout=0.3), "It was tried again at once.")

    def test_data_buffered_since_the_inbox_was_full_is_stored_without_waiting(self):
        self.patch_config(RETRY_INTERVAL=60)
        output, _ = self._output(), self._buffer()

        output._inbox_full(_data(1))
        output._start_consumers()

        self.assertTrue(output.received.wait_for(1), "A full inbox says nothing about the destination.")

    def test_data_is_buffered_when_the_inbox_is_full(self):
        self.patch_config(STOP_LIMIT=2)
        output, buffer = self._output(), self._buffer()

        # Without its threads, nothing works the inbox off.
        with mock.patch.object(output, "_start_consumers"):
            for value in (1, 2, 3):
                output.run(_data(value))

        self.assertEqual([data.fields["value"] for data in buffer.stored["output_buffer"]], [3])
        self.assertEqual(_totals("output")["drops"], 0)

    def test_data_is_dropped_when_the_inbox_is_full_and_there_is_no_buffer(self):
        self.patch_config(STOP_LIMIT=2)
        output = self._output()

        with mock.patch.object(output, "_start_consumers"), self.assertLogs(output.logger, level="ERROR"):
            for value in (1, 2, 3, 4):
                output.run(_data(value))

        self.assertEqual(len(output.inbox), 2)
        self.assertEqual(_totals("output")["drops"], 2)

    def _left_waiting(self, output: _Output, values) -> None:
        """Puts data objects into the inbox of the output and stops it before it could work them off."""
        with mock.patch.object(output, "_start_consumers"):
            for value in values:
                output.run(_data(value))
        output.active = False
        output.stop()

    def test_what_is_left_in_the_inbox_at_the_stop_is_dropped_even_by_a_buffered_output(self):
        for buffered in (True, False):
            with self.subTest(buffered=buffered):
                metrics_registry.reset()
                buffer, output = self._buffer(), self._output(buffered=buffered)
                with self.assertLogs(output.logger, level="WARNING") as logs:
                    self._left_waiting(output, (1, 2))
                self.assertIn("Dropping 2 data object(s)", logs.output[0])
                self.assertEqual(dict(buffer.stored), {})
                self.assertEqual(_totals("output")["drops"], 2)

    def test_an_output_can_replay_its_buffer_before_new_data_arrives(self):
        output, buffer = self._output(), self._buffer()
        buffer.stored["output_buffer"] = [_data(1), _data(2)]
        output._start_consumers()
        self.assertTrue(output.received.wait_for(2))
        self.assertEqual(output.received.items, [1, 2])

    def test_data_is_dropped_when_the_inbox_is_full_and_the_module_is_not_buffered(self):
        self.patch_config(STOP_LIMIT=2)
        buffer, output = self._buffer(), self._output(buffered=False)

        with mock.patch.object(output, "_start_consumers"), self.assertLogs(output.logger, level="ERROR"):
            for value in (1, 2, 3, 4):
                output.run(_data(value))

        self.assertEqual(dict(buffer.stored), {})
        self.assertEqual(_totals("output")["drops"], 2)


class TestInputAndVariableModules(GlobalStateTestCase):
    """
    Input and variable modules drive themselves, so what they forward is counted where they forward it.
    """

    def _modules(self):
        for cls, module_id in ((AbstractInputModule, "input"), (AbstractVariableModule, "variable")):
            module = cls(SimpleNamespace(id=module_id, module_name="inputs.test.client_1", active=True, links=[]))
            self.put(module_id, module)
            yield module

    def test_what_is_forwarded_is_counted(self):
        for module in self._modules():
            with self.subTest(module=type(module).__name__):
                module._call_links(_data(1))
                self.assertEqual(_totals(module.configuration.id),
                                 {"received": 1, "processed": 1, "errors": 0, "drops": 0})

    def test_what_is_forwarded_starts_a_flow_of_its_own(self):
        for module in self._modules():
            with self.subTest(module=type(module).__name__):
                target = Received()
                self.put("target", SimpleNamespace(active=True, run=lambda data, flow, sender: target.append(flow)))
                module.configuration.links = ["target"]
                token = current_flow.set(_flow("elsewhere"))
                try:
                    module._call_links(_data(1))
                finally:
                    current_flow.reset(token)
                self.assertEqual(target.items[0].source_id, module.configuration.id)

    def test_an_error_while_forwarding_is_counted_and_raised(self):
        for module in self._modules():
            with self.subTest(module=type(module).__name__):
                with mock.patch.object(AbstractModule, "_call_links", side_effect=RuntimeError("Broken.")):
                    with self.assertRaises(RuntimeError):
                        module._call_links(_data(1))
                self.assertEqual(_totals(module.configuration.id)["errors"], 1)


class _Module(AbstractModule):
    pass


def _module(module_id: str = "module", **parameters) -> _Module:
    return _Module(SimpleNamespace(**{"id": module_id, "module_name": "processors.test.module_1", "active": True,
                                      **parameters}))


class TestReadiness(GlobalStateTestCase):
    """
    The logic of a module only runs once its start method established what it needs, and a tag or variable module
    only starts once its input module is ready - but neither waits forever.
    """

    def setUp(self):
        super().setUp()
        self.patch_config(START_TIMEOUT=1)

    @staticmethod
    def _later(call):
        timer = threading.Timer(0.1, call)
        timer.start()
        return timer

    def test_a_ready_module_is_not_waited_for(self):
        module = _module()
        module.started.set()
        self.assertTrue(module._await_started())

    def test_a_module_is_waited_for_until_it_is_ready(self):
        module = _module()
        self._later(module.started.set)
        self.assertTrue(module._await_started())

    def test_a_module_which_never_gets_ready_is_waited_for_only_once(self):
        module = _module()
        with self.assertLogs(module.logger, level="WARNING") as logs:
            self.assertFalse(module._await_started())
        self.assertIn("did not report to be ready within 1 s", logs.output[0])

        started = time.monotonic()
        self.assertFalse(module._await_started())
        self.assertLess(time.monotonic() - started, 0.5, "The timeout was waited for a second time.")

        module.started.set()
        self.assertTrue(module._await_started())
        self.assertFalse(module._readiness_timed_out, "A readiness lost later on is not waited for again.")

    def test_a_module_stopped_while_it_is_waited_for_is_not_ready(self):
        # Longer than the second the readiness is waited for at a time, so the stop is noticed before the timeout.
        self.patch_config(START_TIMEOUT=3)
        module = _module()
        self._later(lambda: setattr(module, "active", False))
        with self.assertNoLogs(module.logger, level="WARNING"):
            self.assertFalse(module._await_started())
        self.assertFalse(module._readiness_timed_out)

    def test_a_module_without_an_input_module_does_not_wait(self):
        self.assertTrue(_module()._await_input_module())

    def test_an_input_module_without_readiness_is_not_waited_for(self):
        module = _module()
        module.input_module_instance = SimpleNamespace(active=True)
        self.assertTrue(module._await_input_module())

    def test_the_input_module_is_waited_for_until_it_is_ready(self):
        module, input_module = _module(), _module("input")
        module.input_module_instance = input_module
        self._later(input_module.started.set)
        self.assertTrue(module._await_input_module())

    def test_an_input_module_which_never_gets_ready_is_waited_for_until_the_timeout(self):
        module = _module()
        module.input_module_instance = _module("input")
        with self.assertLogs(module.logger, level="WARNING") as logs:
            self.assertFalse(module._await_input_module())
        self.assertIn("The input module 'input' did not report to be ready within 1 s.", logs.output[0])

    def test_waiting_ends_when_the_input_module_is_stopped(self):
        self.patch_config(START_TIMEOUT=3)
        module, input_module = _module(), _module("input")
        module.input_module_instance = input_module
        self._later(lambda: setattr(input_module, "active", False))
        with self.assertNoLogs(module.logger, level="WARNING"):
            self.assertFalse(module._await_input_module())


class TestStop(GlobalStateTestCase):
    """
    The stop method of every module is wrapped, so the inbox of the module is cleaned up after it - whatever the
    module's own stop method does: what is still waiting in it is dropped, and the threads working it off leave.
    """

    def _waiting(self, cls) -> AbstractModule:
        """
        :returns: A module of the given class, which is not ready, with two data objects waiting in its inbox.
        """
        module = cls(models.ProcessorModule(id="module", module_name="processors.test.module_1"))
        self.put("module", module)
        self.addCleanup(module._release_event_loop)
        for value in (1, 2):
            module.run(_data(value))
        self.assertEqual(len(module.inbox), 2)
        module.active = False
        return module

    def _assert_inbox_cleaned_up(self, module: AbstractModule):
        self.assertEqual(len(module.inbox), 0)
        self.assertEqual(_totals("module")["drops"], 2)
        self.assertTrue(wait_for(lambda: not module._consumers), "The threads of the inbox did not leave.")

    def test_the_inbox_is_cleaned_up_after_the_stop_of_the_module(self):
        waiting_during_stop = []

        class Stopping(_Processor):
            def stop(self):
                waiting_during_stop.append(len(self.inbox))

        module = self._waiting(Stopping)
        with self.assertLogs(module.logger, level="WARNING") as logs:
            module.stop()

        self.assertEqual(waiting_during_stop, [2])
        self.assertIn("Dropping 2 data object(s)", logs.output[0])
        self._assert_inbox_cleaned_up(module)

    def test_the_inbox_is_cleaned_up_even_if_the_stop_of_the_module_raises(self):
        class Failing(_Processor):
            def stop(self):
                raise ConnectionError("Already disconnected.")

        module = self._waiting(Failing)
        with self.assertLogs(module.logger, level="WARNING"), self.assertRaises(ConnectionError):
            module.stop()
        self._assert_inbox_cleaned_up(module)

    def test_an_async_stop_is_awaited(self):
        stopped = []

        class AsyncStopping(_Processor):
            async def stop(self):
                await asyncio.sleep(0)
                stopped.append(True)

        module = self._waiting(AsyncStopping)
        with self.assertLogs(module.logger, level="WARNING"):
            module.stop()

        self.assertEqual(stopped, [True])
        self._assert_inbox_cleaned_up(module)

    def test_an_async_stop_is_awaited_when_called_inside_a_running_event_loop(self):
        stopped = []

        class AsyncStopping(AbstractModule):
            async def stop(self):
                await asyncio.sleep(0)
                stopped.append(threading.current_thread())

        module = AsyncStopping(SimpleNamespace(id="source", module_name="inputs.test.source_1.variable", active=True))
        self.put("source", module)

        async def caller():
            module.stop()

        asyncio.run(caller())

        self.assertEqual(len(stopped), 1)
        self.assertIsNot(stopped[0], threading.current_thread(), "The running event loop was not left alone.")

    def test_a_module_without_a_stop_of_its_own_cleans_up_its_inbox(self):
        module = self._waiting(_Processor)
        with self.assertLogs(module.logger, level="WARNING"):
            module.stop()
        self._assert_inbox_cleaned_up(module)

    def test_a_module_without_an_inbox_stops_as_well(self):
        module = _module()
        module.stop()
        self.assertIsNone(module.inbox)


def _in_the_background(call: Callable[[], Any]) -> concurrent.futures.Future:
    """
    Calls on a thread of its own, as the runtime calls start, stop and _run on different threads.

    :param call: A callable without arguments.
    :returns: The future of its result.
    """
    future = concurrent.futures.Future()

    def target():
        try:
            future.set_result(call())
        except BaseException as e:
            future.set_exception(e)

    threading.Thread(target=target, daemon=True).start()
    return future


def _on_another_thread(call: Callable[[], Any]) -> Any:
    """
    Calls on a thread of its own and waits for it.

    :param call: A callable without arguments.
    :returns: Its return value. Its exception is raised.
    """
    return _in_the_background(call).result(timeout=TIMEOUT)


def _event_loop_threads(module_id: str) -> list[threading.Thread]:
    """
    :param module_id: The id of the module owning the event loop.
    :returns: The running threads of its event loop.
    """
    return [thread for thread in threading.enumerate() if thread.name == "Loop_{0}".format(module_id)]


class _AsyncClient(_Module):
    """
    A module with an async client, which start creates, _run uses and stop closes - each called by another thread.
    """

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self.client: Optional[dict] = None
        self.calls: list[tuple[str, asyncio.AbstractEventLoop, str]] = []
        """The method, the event loop and the thread of each call."""

    def _record(self, method: str):
        self.calls.append((method, asyncio.get_running_loop(), threading.current_thread().name))

    async def start(self):
        self._record("start")
        self.client = {"value": 42}

    async def _run(self, key: str) -> Any:
        self._record("_run")
        await asyncio.sleep(0)
        return self.client[key]

    async def stop(self):
        self._record("stop")
        self.client = None


class TestEventLoop(GlobalStateTestCase):
    """
    All async methods of a module run on one event loop of its own - start, stop and _run alike, whichever thread calls
    them - so a client created by start can be used by _run and closed by stop. The event loop keeps running between
    the calls, and is closed once the module was stopped. A tag or variable module uses the one of its input module.
    """

    def _module(self, cls, module_id: str = "module"):
        module = cls(SimpleNamespace(id=module_id, module_name="processors.test.module_1", active=True))
        # The event loop is closed in the background, so the next test waits for it.
        self.addCleanup(lambda: wait_for(lambda: not _event_loop_threads(module_id)))
        self.addCleanup(module._release_event_loop)
        return module

    def _stop(self, module: AbstractModule):
        """
        Stops the module as the runtime does: it is deactivated before its stop method is called.
        """
        module.active = False
        _on_another_thread(module.stop)

    def test_start_run_and_stop_run_on_one_event_loop_of_the_module(self):
        module = self._module(_AsyncClient)

        _on_another_thread(lambda: module._invoke(module.start))
        self.assertEqual(_on_another_thread(lambda: module._invoke(module._run, "value")), 42)
        self._stop(module)

        self.assertEqual([method for method, _, _ in module.calls], ["start", "_run", "stop"])
        self.assertEqual(len({loop for _, loop, _ in module.calls}), 1, "The methods ran on different event loops.")
        self.assertEqual({thread for _, _, thread in module.calls}, {"Loop_module"})
        self.assertIsNone(module.client)

    def test_a_regular_method_is_called_on_the_calling_thread(self):
        class Regular(_Module):
            def _run(self) -> threading.Thread:
                return threading.current_thread()

        module = self._module(Regular)
        self.assertIs(module._invoke(module._run), threading.current_thread())
        self.assertEqual(_event_loop_threads("module"), [], "An event loop was opened for a regular method.")

    def test_an_exception_of_an_async_method_is_raised_to_the_caller(self):
        class Failing(_Module):
            async def start(self):
                raise ConnectionError("Connection refused.")

        module = self._module(Failing)
        with self.assertRaisesRegex(ConnectionError, "Connection refused."):
            _on_another_thread(lambda: module._invoke(module.start))

    def test_a_task_created_by_start_keeps_running_after_start_returned(self):
        ticks = []

        class Polling(_Module):
            async def start(self):
                async def poll():
                    while True:
                        ticks.append(None)
                        await asyncio.sleep(0.01)

                self.poller = asyncio.create_task(poll())

        module = self._module(Polling)
        _on_another_thread(lambda: module._invoke(module.start))

        self.assertTrue(wait_for(lambda: len(ticks) >= 3), "The task stopped running when start returned.")

    def test_the_tasks_left_running_are_cancelled_and_the_event_loop_is_closed_once_the_module_was_stopped(self):
        cancelled = threading.Event()

        class Polling(_Module):
            async def start(self):
                async def poll():
                    try:
                        await asyncio.sleep(TIMEOUT * 10)
                    except asyncio.CancelledError:
                        cancelled.set()
                        raise

                self.poller = asyncio.create_task(poll())

        module = self._module(Polling)
        _on_another_thread(lambda: module._invoke(module.start))
        self.assertEqual(len(_event_loop_threads("module")), 1)

        self._stop(module)

        self.assertTrue(cancelled.wait(TIMEOUT), "The task was not cancelled.")
        self.assertTrue(wait_for(lambda: not _event_loop_threads("module")), "The event loop was not closed.")

    def test_a_start_method_still_running_when_the_module_is_stopped_may_end_by_itself(self):
        class Blocking(_Module):
            async def start(self):
                self.started.set()
                while self.active:
                    await asyncio.sleep(0.01)
                # Still cleaning up when its stop method already returned.
                await asyncio.sleep(0.1)
                return "ended"

        module = self._module(Blocking)
        start = _in_the_background(lambda: module._invoke(module.start))
        self.assertTrue(module.started.wait(TIMEOUT))

        self._stop(module)

        self.assertEqual(start.result(timeout=TIMEOUT), "ended")
        self.assertTrue(wait_for(lambda: not _event_loop_threads("module")))

    def test_a_start_method_which_ignores_the_stop_is_cancelled_after_the_stop_timeout(self):
        self.patch_config(STOP_TIMEOUT=0.2)

        class Stuck(_Module):
            async def start(self):
                self.started.set()
                await asyncio.sleep(TIMEOUT * 10)

        module = self._module(Stuck)
        start = _in_the_background(lambda: module._invoke(module.start))
        self.assertTrue(module.started.wait(TIMEOUT))

        self._stop(module)

        with self.assertRaises(concurrent.futures.CancelledError):
            start.result(timeout=TIMEOUT)
        self.assertTrue(wait_for(lambda: not _event_loop_threads("module")))

    def test_a_module_restarted_in_place_gets_a_new_event_loop(self):
        module = self._module(_AsyncClient)
        _on_another_thread(lambda: module._invoke(module.start))
        self._stop(module)
        self.assertTrue(wait_for(lambda: not _event_loop_threads("module")))

        module.active = True
        _on_another_thread(lambda: module._invoke(module.start))
        self.assertEqual(_on_another_thread(lambda: module._invoke(module._run, "value")), 42)

        first_start, stop, second_start, run = (loop for _, loop, _ in module.calls)
        self.assertIs(first_start, stop)
        self.assertIs(second_start, run)
        self.assertIsNot(first_start, second_start)

    def test_a_call_of_a_stopped_module_does_not_keep_its_event_loop_open(self):
        module = self._module(_AsyncClient)
        _on_another_thread(lambda: module._invoke(module.start))
        client = module.client
        self._stop(module)
        self.assertTrue(wait_for(lambda: not _event_loop_threads("module")))

        # As the inbox thread of an output module does, which picked up one last data object meanwhile.
        module.client = client
        self.assertEqual(module._invoke(module._run, "value"), 42)

        self.assertTrue(wait_for(lambda: not _event_loop_threads("module")), "The event loop was left open.")

    def test_an_async_method_can_not_be_waited_for_on_its_own_event_loop(self):
        class Waiting(_Module):
            async def start(self):
                # Would block the event loop which has to run the coroutine it waits for.
                self._invoke(self._connect)

            async def _connect(self):
                pass

        module = self._module(Waiting)
        with self.assertRaisesRegex(RuntimeError, "Please await the method instead"):
            _on_another_thread(lambda: module._invoke(module.start))

    def test_a_tag_module_uses_the_event_loop_of_its_input_module(self):
        class Input(_Module):
            async def start(self):
                self.loop = asyncio.get_running_loop()

        class Tag(_Module):
            async def _run(self) -> asyncio.AbstractEventLoop:
                return asyncio.get_running_loop()

        input_module, tag = self._module(Input, "input"), self._module(Tag, "tag")
        tag.input_module_instance = input_module
        _on_another_thread(lambda: input_module._invoke(input_module.start))

        self.assertIs(_on_another_thread(lambda: tag._invoke(tag._run)), input_module.loop)
        self.assertEqual(_event_loop_threads("tag"), [])

    def test_a_shared_event_loop_is_closed_once_the_input_module_and_its_tag_module_were_stopped(self):
        class Input(_Module):
            async def start(self):
                self.loop = asyncio.get_running_loop()

        class Tag(_Module):
            async def _run(self) -> asyncio.AbstractEventLoop:
                return asyncio.get_running_loop()

        input_module, tag = self._module(Input, "input"), self._module(Tag, "tag")
        tag.input_module_instance = input_module
        _on_another_thread(lambda: input_module._invoke(input_module.start))
        _on_another_thread(lambda: tag._invoke(tag._run))

        self._stop(input_module)
        self.assertIs(_on_another_thread(lambda: tag._invoke(tag._run)), input_module.loop,
                      "The event loop was closed while the tag module still used it.")
        self.assertEqual(len(_event_loop_threads("input")), 1)

        self._stop(tag)
        self.assertTrue(wait_for(lambda: not _event_loop_threads("input")))


class TestThirdPartyRequirements(GlobalStateTestCase):
    """
    A module installs its missing third-party requirements when it is created, and can not be created without them.
    """

    class _Needy(AbstractModule):
        third_party_requirements = ["collectu-test-package==1.0"]

    def _create(self, installed: bool):
        with mock.patch.object(utils.plugin_interface, "requirement_is_installed",
                               return_value=(installed, "Requirement 'collectu-test-package' is not installed.")), \
                mock.patch.object(utils.plugin_interface, "install_plugin_requirement", return_value=0) as install:
            module = self._Needy(SimpleNamespace(id="module", module_name="processors.test.module_1", active=True))
        return module, install

    def test_a_missing_requirement_is_installed(self):
        with self.assertLogs("collectu.processors.test.module_1.module", level="WARNING"):
            _, install = self._create(installed=False)
        install.assert_called_once_with("collectu-test-package==1.0")

    def test_an_installed_requirement_is_not_installed_again(self):
        _, install = self._create(installed=True)
        install.assert_not_called()

    def test_a_module_whose_requirements_can_not_be_imported_is_not_created(self):
        class Unimportable(self._Needy):
            @classmethod
            def import_third_party_requirements(cls) -> bool:
                raise ImportError("No module named 'collectu_test_package'")

        self._Needy = Unimportable
        with self.assertLogs("collectu.processors.test.module_1.module", level="CRITICAL"):
            with self.assertRaises(ImportError):
                self._create(installed=True)


if __name__ == '__main__':
    unittest.main()
