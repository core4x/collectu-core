"""
This is the base class of all input modules. All implemented input modules have to be derived from this class.
The derived child class has to be named 'InputModule', 'TagModule', or 'VariableModule'.
"""
import copy
import time
from abc import abstractmethod
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

# Internal imports.
import config
import models
from modules.base.base import AbstractModule, AbstractReceivingModule
from metrics import current_flow, metrics_registry


class AbstractInputModule(AbstractModule):
    """
    !!!The derived child class has to be named 'InputModule'!!!

    Abstract base class for the input module.
    This class shows the required methods to be implemented by the derived child.

    Use: super().__init__(configuration)

    to call this base initialization when implementing the InputModule __init__.

    :param configuration: The configuration object of the input module.
    """

    @dataclass
    class Configuration(models.InputModule):
        """
        The configuration model of the module.
        """
        pass

    def __init__(self, configuration: Configuration):
        super().__init__(configuration=configuration)
        self._metrics = metrics_registry.register(
            module_id=configuration.id,
            module_name=configuration.module_name,
        )

    def _call_links(self, data: models.Data):
        """
        Records throughput, timing, and error metrics around a push cycle, then forwards to links.

        InputModule implementations drive themselves via a custom start() loop instead of being
        invoked through a metrics-instrumented run() like Tag/Processor/Output modules, so this is
        the one common hook every InputModule passes through to record its own metrics.

        Every data object passed on starts a flow of its own, whichever thread passes it on.

        :param data: The data object.
        """
        self._metrics.record_received()
        t0 = time.monotonic()
        token = current_flow.set(None)
        try:
            super()._call_links(data)
            self._metrics.record_processed(time.monotonic() - t0)
        except Exception:
            self._metrics.record_error()
            raise
        finally:
            current_flow.reset(token)


def _changes(read: Iterable[models.Data], previous: list[tuple]) -> Iterator[models.Data]:
    """
    Leaves out the data objects which are the same as in the reading before. Each is compared to the one at the same
    position: the measurement, the fields and the tags, but not the time, which is another one with every reading unless
    the module sets it. One which was added is a change, whatever its values are. A reading without any data object
    changes nothing.

    :param read: The data objects of this reading.
    :param previous: What was read before, empty at first. A data object is noted here once the next one is requested,
                     so one which could not be forwarded still counts as a change with the next reading.
    :returns: The data objects which changed, one by one.
    """
    count = 0
    for count, data in enumerate(read, start=1):
        current = (data.measurement, data.fields, data.tags)
        if previous[count - 1:count] == [current]:
            continue
        # Copied, since the module may change and return the same objects again.
        current = copy.deepcopy(current)
        yield data
        previous[count - 1:count] = [current]
    if count:
        del previous[count:]


class AbstractVariableModule(AbstractModule):
    """
    !!!The derived child class has to be named 'VariableModule'!!!

    Abstract base class for the variable module.
    This class shows the required methods to be implemented by the derived child.

    Use: super().__init__(configuration, input_module_instance)

    to call this base initialization when implementing the VariableModule __init__.

    There are two kinds of variable modules:

    - One which reads its source again and again (e.g. a file or a database) implements _run, which reads it once.
      The start method of this class calls it every `interval` seconds, see there.
    - One which is told about new data (e.g. by the callback of an mqtt client) implements start, which subscribes to
      it, and passes the data on with self._call_links.

    :param configuration: The configuration object of the variable module.
    :param input_module_instance: The instance of the parent input module if it exists.
    """

    @dataclass
    class Configuration(models.VariableModule):
        """
        The configuration model of the module.
        """
        pass

    def __init__(self, configuration: Configuration, input_module_instance=None):
        super().__init__(configuration=configuration)
        self.input_module_instance = input_module_instance
        """The input module instance."""
        self._metrics = metrics_registry.register(
            module_id=configuration.id,
            module_name=configuration.module_name,
        )

    def _call_links(self, data: models.Data):
        """
        Records throughput, timing, and error metrics around a push cycle, then forwards to links.

        VariableModule implementations read their source or are told about new data instead of being
        invoked through a metrics-instrumented run() like Tag/Processor/Output modules, so this is
        the one common hook every VariableModule passes through to record its own metrics.

        Every data object passed on starts a flow of its own, whichever thread passes it on.

        :param data: The data object.
        """
        self._metrics.record_received()
        t0 = time.monotonic()
        token = current_flow.set(None)
        try:
            super()._call_links(data)
            self._metrics.record_processed(time.monotonic() - t0)
        except Exception:
            self._metrics.record_error()
            raise
        finally:
            current_flow.reset(token)

    def start(self):
        """
        Reads the source with _run and forwards what it returns: every `interval` seconds until the module is stopped,
        or once if the module has no parameter `interval` or it is 0. The time reading takes is part of the interval.

        If the module has a parameter `only_forward_on_change` and it is true, only the data objects which changed are
        forwarded (see _changes), so _run always returns everything it read.

        An error is logged, and the source is read again after the interval.

        A module which has to prepare something first (e.g. to open a camera) does so in a start method of its own, and
        calls super().start() at its end, which only returns once the module is stopped. Async preparations are awaited
        with self._invoke(self._method), since the start method itself has to be a regular one then.
        """
        if type(self)._run is AbstractVariableModule._run:
            # The module is told about new data.
            return
        interval = getattr(self.configuration, "interval", 0)
        only_changes = getattr(self.configuration, "only_forward_on_change", False)
        previous: list[tuple] = []
        overdue = False
        # This method does not return until the module is stopped, so it reports the readiness itself.
        self.started.set()
        due = time.monotonic()
        while self.active:
            begin = time.monotonic()
            try:
                read = self._read_source()
                if only_changes:
                    read = _changes(read, previous)
                for data in read:
                    if not self.active:
                        return
                    self._call_links(data)
            except Exception as e:
                if not self.active:
                    # Most likely, the connection was closed since the module is stopped.
                    return
                self._metrics.record_error()
                self.logger.error("Could not read the data: {0}".format(str(e)), exc_info=config.EXC_INFO)
            if not interval:
                return
            due += interval
            now = time.monotonic()
            if now > due:
                if not overdue:
                    self.logger.warning("The interval of {0} s is too short, reading the data took {1:.3f} s. "
                                        "It is read as often as possible.".format(interval, now - begin))
                due = now
            overdue = now >= due
            self._stopped_within(due - now)

    def _read_source(self) -> Iterator[models.Data]:
        """
        :returns: The data objects _run returns, one by one.
        """
        result = self._invoke(self._run)
        if result is None:
            return
        for data in [result] if isinstance(result, (dict, models.Data)) else result:
            yield models.Data(measurement=self.configuration.measurement, fields=data) if isinstance(data, dict) \
                else data

    def _run(self) -> dict[str, Any] | models.Data | Iterable[dict[str, Any] | models.Data] | None:
        """
        Reads the source once. Implemented by a module which reads its source again and again, see start.

        May be declared as either a regular or an async method — both are supported:

            # Synchronous:
            def _run(self) -> dict[str, Any]:
                return {"temperature": read_temperature()}

            # Asynchronous:
            async def _run(self) -> dict[str, Any]:
                return {"temperature": await fetch_temperature()}

        An error is not handled here but raised: it is logged, and the source is read again after the interval.

        :returns: The fields of the data object to forward, which gets the measurement of the configuration. Or a data
                  object, e.g. with tags or a time of its own. Or several of them, as a list or yielded one by one.
                  None if there is nothing to forward.
        """
        raise NotImplementedError


class AbstractTagModule(AbstractReceivingModule):
    """
    !!!The derived child class has to be named 'TagModule'!!!

    Abstract base class for the tag module.
    This class shows the required methods to be implemented by the derived child.

    Use: super().__init__(configuration, input_module_instance)

    to call this base initialization when implementing the TagModule __init__.

    The data objects passed to the module wait in its inbox for the threads of the module, see AbstractReceivingModule.
    Each gets the key-value pairs _run returns as fields and/or tags, and is passed on to the linked modules.

    :param configuration: The configuration object of the tag module.
    :param input_module_instance: The instance of the parent input module if it exists.
    """
    kind = "tag module"

    @dataclass
    class Configuration(models.TagModule):
        """
        The configuration model of the module.
        """
        pass

    def __init__(self, configuration: Configuration, input_module_instance=None):
        super().__init__(configuration=configuration)
        self.input_module_instance = input_module_instance
        """The input module instance."""

    def _accept(self, data: models.Data) -> bool:
        """
        A tag module takes every data object.

        :param data: The data object.
        :returns: True.
        """
        return True

    def _process(self, data: models.Data) -> models.Data:
        """
        Invokes _run to retrieve the generated key-value pairs, and merges them into the fields and/or tags of the
        data object, depending on the module configuration. If replace_existing is set, the corresponding fields or
        tags dict is cleared before merging.

        :param data: The data object to enrich with the output of the tag module.
        :returns: The data object, to pass on to the linked modules.
        """
        key_values = self._invoke(self._run) or {}
        if self.configuration.is_field:
            if self.configuration.replace_existing:
                data.fields = {}
        if self.configuration.is_tag:
            if self.configuration.replace_existing:
                data.tags = {}
        for key, value in key_values.items():
            if self.configuration.is_field:
                data.fields[key] = value
            if self.configuration.is_tag:
                data.tags[key] = value
        return data

    @abstractmethod
    def _run(self) -> dict[str, Any]:
        """
        Internal method for executing the module logic. Must be implemented by every derived TagModule class.

        May be declared as either a regular or an async method — both are supported:

            # Synchronous:
            def _run(self) -> dict[str, Any]:
                return {"location": "Berlin"}

            # Asynchronous:
            async def _run(self) -> dict[str, Any]:
                result = await fetch_tag_value()
                return {"location": result}

        The current input data is accessible via self.current_input_data for resolving dynamic variables.
        The returned dict is merged into the data object's fields and/or tags by _process —
        _run itself should not modify the data object directly.

        :returns: A dict containing the generated key-value pairs.
        """
        return {}
