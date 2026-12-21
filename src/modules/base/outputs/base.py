"""
This is the base class of all output modules. All implemented output modules have to be derived from this class.
The derived child class has to be named 'OutputModule'.
"""
import asyncio
import time
from abc import abstractmethod
from dataclasses import dataclass
from typing import Optional

# Internal imports.
import config
import models
from metrics import current_flow, metrics_registry
from modules.base.base import AbstractReceivingModule


class AbstractOutputModule(AbstractReceivingModule):
    """
    !!!The derived child class has to be named 'OutputModule'!!!

    Abstract base class for the output module.
    This class shows the required methods to be implemented by the derived child.

    Use: super().__init__(configuration)

    to call this base initialization when implementing the OutputModule __init__.

    The data objects passed to the module wait in its inbox for the one thread of the module, which stores them with
    _run, see AbstractReceivingModule. Data the module buffered before is stored first.

    :param configuration: The configuration object of the module.
    """
    kind = "output module"
    inbox_hint = "You are probably trying to store more data than we can process."
    can_be_buffer: bool = False
    """If True, the child has to implement 'store_buffer_data' and 'get_buffer_data', as regular or async methods."""

    @dataclass
    class Configuration(models.OutputModule):
        """
        The configuration model of the output module.
        """
        pass

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self._replay_from: float = 0.0
        """When (time.monotonic) the buffered data is tried again. Lies ahead while the destination is not reachable."""

    def _worker_count(self) -> int:
        """
        :returns: 1 - an output module stores one data object at a time.
        """
        return 1

    def _accept(self, data: models.Data) -> bool:
        """
        Checks a data object passed to the module. One with a measurement is the last data of the module from now on.

        :param data: The data object.
        :returns: False for a data object without a measurement, which is left out.
        :raises utils.data_validation.ValidationError: If field or tag requirements are not satisfied.
        """
        if not data.measurement:
            return False
        self.last_data = data
        self._validate_data(data=data)
        return True

    def _inbox_full(self, data: models.Data):
        """
        Hands a data object which did not fit into the inbox to the buffer module, if the module is buffered. Otherwise,
        it is dropped and recorded as a drop.

        :param data: The data object.
        """
        if not self._store_in_buffer(data=data, invalid=False):
            super()._inbox_full(data)

    def _replay(self) -> Optional[models.Data]:
        """
        While the destination is not reachable, the buffered data is tried again every config.RETRY_INTERVAL seconds only.
        The data of the inbox is taken on meanwhile: the first data object which could be stored ends the waiting.

        :returns: The oldest data object the module buffered before, so it is stored before the ones of the inbox. None
                  if there is none, or while waiting for the destination.
        """
        if time.monotonic() < self._replay_from:
            return None
        return self._get_buffer()

    def _process(self, data: models.Data) -> None:
        """
        Stores a data object with _run. It ends its flow.

        :param data: The data object.
        """
        # Set again by _buffer, if _run can not reach the destination.
        self._replay_from = 0.0
        self._invoke(self._run, data)
        flow = current_flow.get()
        if flow is not None:
            metrics_registry.record_end_to_end(source_id=flow.source_id, output_id=self.configuration.id,
                                               seconds=time.monotonic() - flow.started)

    @abstractmethod
    def _run(self, data: models.Data):
        """
        Internal method for executing the module logic. Must be implemented by every derived OutputModule class.

        May be declared as either a regular or an async method — both are supported:

            # Synchronous:
            def _run(self, data: models.Data):
                write_to_destination(data)

            # Asynchronous:
            async def _run(self, data: models.Data):
                await async_write_to_destination(data)

        When a connection error prevents the data from being stored, call self._buffer
        with invalid=False so the data is retried once the destination is reachable again.
        If the failure is caused by the data itself (e.g. invalid format), call self._buffer with invalid=True —
        the data is then written to the _bin table and not retried.
        An async _run awaits self._buffer_async instead, which takes the same arguments.

        :param data: The data object to be processed.
        """
        try:
            # Implement the custom output module logic here.
            ...
        except Exception as e:
            self.logger.error("Something went wrong while trying to process data: {0}"
                              .format(str(e)), exc_info=config.EXC_INFO)
            # Buffer the data if the failure was caused by a connection error.
            # Use invalid=True if the data itself is malformed, so it is not retried.
            self._buffer(data=data, invalid=False)

    def _buffer(self, data: models.Data, invalid: bool = False) -> bool:
        """
        Forwards data that could not be stored to a configured buffer module.
        Only done if the module is buffered (configuration.buffered) - which the buffer module itself never is.

        If invalid is False, the destination is not reachable: the data is stored under the module's buffer key and
        is retried by _replay every config.RETRY_INTERVAL seconds, until the destination is reachable again.
        If invalid is True, the data is stored under the module's bin key and will not
        be retried, since the failure is assumed to be caused by the data itself rather
        than a connectivity problem.

        An async store_buffer_data is awaited on the event loop of the buffer module (see ModuleEventLoop),
        which blocks the calling thread until it returned. An async _run therefore awaits _buffer_async instead.

        :param data: The data object to be buffered.
        :param invalid: If True, the data is written to the _bin table and not retried.
        :returns: True if the data was successfully forwarded to the buffer, False otherwise.
        """
        if not invalid:
            self._replay_from = time.monotonic() + config.RETRY_INTERVAL
        return self._store_in_buffer(data=data, invalid=invalid)

    def _store_in_buffer(self, data: models.Data, invalid: bool) -> bool:
        """
        Hands a data object to the buffer module, see _buffer.

        :param data: The data object to be buffered.
        :param invalid: If True, the data is written to the _bin table and not retried.
        :returns: True if the data was successfully forwarded to the buffer, False otherwise.
        """
        success = False
        try:
            buffer = self.pipeline.buffer if self.pipeline is not None else None
            if buffer and getattr(self.configuration, "buffered", False):
                if invalid:
                    success = buffer._invoke(buffer.store_buffer_data, self.configuration.id + "_bin", data)
                else:
                    success = buffer._invoke(buffer.store_buffer_data, self.configuration.id + "_buffer", data)
        except Exception as e:
            self.logger.error("Could not store data in buffer: {0}".format(str(e)),
                              exc_info=config.EXC_INFO)
        return success

    async def _buffer_async(self, data: models.Data, invalid: bool = False) -> bool:
        """
        The counterpart of _buffer for an async _run. See _buffer.

        Calls _buffer on a thread of its own, so the event loop of this module keeps running while the buffer
        module stores the data. Calling _buffer from an async _run blocks the event loop meanwhile instead.

        :param data: The data object to be buffered.
        :param invalid: If True, the data is written to the _bin table and not retried.
        :returns: True if the data was successfully forwarded to the buffer, False otherwise.
        """
        return await asyncio.to_thread(self._buffer, data=data, invalid=invalid)

    def _get_buffer(self) -> Optional[models.Data]:
        """
        Retrieves the oldest buffered data entry for this module from the buffer module.

        Called by _replay before the next data object is taken from the inbox, so that previously
        buffered data is replayed in order before new data is processed.
        An async get_buffer_data is awaited on the event loop of the buffer module, see _buffer.

        :returns: The oldest buffered data object, or None if no buffer is configured, the module is not
                  buffered or the buffer is empty.
        """
        data = None
        try:
            buffer = self.pipeline.buffer if self.pipeline is not None else None
            # A module which is not buffered does not ask the buffer module for data with every data object.
            if buffer and getattr(self.configuration, "buffered", False):
                data = buffer._invoke(buffer.get_buffer_data, self.configuration.id + "_buffer")
        except Exception as e:
            self.logger.error("Could not get data from buffer: {0}".format(str(e)),
                              exc_info=config.EXC_INFO)
        return data

    def store_buffer_data(self, module_id: str, data: models.Data) -> bool:
        """
        Stores data on behalf of another output module that has nominated this module as its buffer.

        Must be implemented by output modules that set can_be_buffer = True.
        The implementation must be thread-safe, as this method may be called concurrently
        by the threads of several output modules.

        May be implemented as either a regular or an async method — both are supported. An async method is awaited
        on the event loop of this module (see ModuleEventLoop), the same one its start, _run and stop run on, so it
        can use an async client created by start. The concurrent calls then interleave at every await instead.

        :param module_id: The id of the output module for which the data is being buffered.
                          Used as the storage key to keep data from different modules separate.
        :param data: The data object to buffer.
        :returns: True if the data was successfully stored, False otherwise.
        """
        success = False
        try:
            ...
        except Exception as e:
            self.logger.error("Could not store data in buffer: {0}".format(str(e)),
                              exc_info=config.EXC_INFO)
        return success

    def get_buffer_data(self, module_id: str) -> Optional[models.Data]:
        """
        Retrieves and removes the oldest buffered data entry for the given module id.

        Must be implemented by output modules that set can_be_buffer = True.
        The implementation must be thread-safe, as this method may be called concurrently
        by the threads of several output modules.

        May be implemented as either a regular or an async method, see store_buffer_data.
        It must not wait for data to arrive: the calling thread would hang on an empty buffer.

        :param module_id: The id of the output module whose buffered data is requested.
        :returns: The oldest buffered data object for the given module id, or None if the buffer is empty.
        """
        data = None
        try:
            ...
        except Exception as e:
            self.logger.error("Could not get buffered data: {0}".format(str(e)),
                              exc_info=config.EXC_INFO)
        return data
