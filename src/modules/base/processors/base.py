"""
This is the base class of all processor modules. All implemented processor modules have to be derived from this class.
The derived child class has to be named 'ProcessorModule'.
"""
from abc import abstractmethod
from dataclasses import dataclass
from typing import Optional

# Internal imports.
import models
from modules.base.base import AbstractReceivingModule


class AbstractProcessorModule(AbstractReceivingModule):
    """
    !!!The derived child class has to be named 'ProcessorModule'!!!

    Abstract base class for the processor module.
    This class shows the required methods to be implemented by the derived child.

    Use: super().__init__(configuration)

    to call this base initialization when implementing the ProcessorModule __init__.

    The data objects passed to the module wait in its inbox for the threads of the module, see AbstractReceivingModule.
    What _run returns is passed on to the linked modules.

    :param configuration: The configuration object of the module.
    :param thread_safe: If True, _run is only ever called by one thread at a time, like for output modules -
        whatever the worker_count of the configuration says.
    """
    kind = "processor module"
    inbox_hint = "You are probably trying to process more data than we can handle."

    @dataclass
    class Configuration(models.ProcessorModule):
        """
        The configuration model of the processor module.
        """
        pass

    def __init__(self, configuration: Configuration, thread_safe: bool = False):
        super().__init__(configuration=configuration)
        self._thread_safe: bool = thread_safe
        """If enabled, _run is only called by one thread at a time, like for output modules."""

    def _worker_count(self) -> int:
        """
        :returns: The number of threads working off the inbox: one for a thread safe module.
        """
        return 1 if self._thread_safe else super()._worker_count()

    def _process(self, data: models.Data) -> Optional[models.Data]:
        """
        Processes a data object with _run.

        :param data: The data object.
        :returns: What _run returned: the data object to pass on, or None to pass on nothing.
        """
        return self._invoke(self._run, data)

    @abstractmethod
    def _run(self, data: models.Data) -> models.Data:
        """
        Internal method for executing the module. May be implemented as either a regular
        or an async method — both are supported:

            # Synchronous:
            def _run(self, data: models.Data) -> models.Data:
                ...
                return data

            # Asynchronous:
            async def _run(self, data: models.Data) -> models.Data:
                await some_io_operation()
                ...
                return data

        The method receives the current data object, applies whatever transformation or
        enrichment the module is responsible for, and returns the (possibly modified)
        data object. The returned object is then forwarded to all downstream links by
        the calling infrastructure — _run itself should not call _call_links.
        Returning None drops the data object, so nothing is forwarded.

        :param data: The data object.
        :returns: The data object after processing, or None to drop it.
        """
        # Implement the custom processor module logic here.
        ...
        return data

    @classmethod
    def get_test_data(cls) -> list[dict]:
        """
        Provides test data for validating the module's _run logic in isolation.

        Implementing this method is optional. When test data is provided, the test runner calls _run directly
        for each entry without invoking start, stop, or any surrounding infrastructure.
        Field and tag requirement validation is also skipped during the test phase.

        :returns: A list of dicts, each containing:
                  module_config: The module configuration as a YAML string.
                  input_data:    A data object (measurement, fields, tags) fed into _run.
                  output_data:   The expected data object returned by _run.
                  An empty list signals that no tests are defined for this module.
        """
        test_data = []
        return test_data
