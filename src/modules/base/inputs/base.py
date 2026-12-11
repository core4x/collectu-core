"""
This is the base class of all input modules. All implemented input modules have to be derived from this class.
The derived child class has to be named 'InputModule', 'TagModule', or 'VariableModule'.
"""
import time
from abc import abstractmethod
from dataclasses import dataclass
from typing import Any

# Internal imports.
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


class AbstractVariableModule(AbstractModule):
    """
    !!!The derived child class has to be named 'VariableModule'!!!

    Abstract base class for the variable module.
    This class shows the required methods to be implemented by the derived child.

    Use: super().__init__(configuration, input_module_instance)

    to call this base initialization when implementing the VariableModule __init__.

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

        VariableModule implementations drive themselves via a custom start() loop instead of being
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
