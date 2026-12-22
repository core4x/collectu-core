"""
This is the base class of all output modules. All implemented output modules have to be derived from this class.
The derived child class has to be named 'OutputModule'.
"""
import copy
import time
from abc import abstractmethod
from dataclasses import dataclass
from typing import Optional

# Internal imports.
import config
import models
from metrics import current_flow, metrics_registry
from modules.base.base import AbstractReceivingModule
from utils.logging import describe_configuration


class DestinationUnreachable(Exception):
    """
    Raised by the _run of an output module if the destination can not be reached (e.g. the server does not answer). The
    data object is fine then, and is tried again later. Any other exception says that it can not be stored at all.
    """
    pass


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
        self._losing_data: bool = False
        """True once it was reported that data is lost, until data is stored again."""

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
        While the destination is not reachable, the buffered data is tried again only every config.RETRY_INTERVAL seconds.
        The data of the inbox is taken on meanwhile: the first data object which could be stored ends the waiting.

        :returns: The oldest data object the module buffered before, so it is stored before the ones of the inbox. None
                  if there is none, or while waiting for the destination.
        """
        if time.monotonic() < self._replay_from:
            return None
        return self._get_buffer()

    def _process(self, data: models.Data) -> None:
        """
        Stores a data object with _run. It ends its flow. One which could not be stored is handed to the buffer module
        as it arrived, whatever _run did to it, see _buffer_unstored.

        :param data: The data object.
        :raises Exception: Re-raises any exception raised by _run.
        """
        # Set again by _buffer_unstored, if _run can not reach the destination.
        self._replay_from = 0.0
        received = copy.deepcopy(data) if self._buffer_module() is not None else data
        try:
            self._invoke(self._run, data)
        except Exception as e:
            # Without a successful start, there is no connection yet: the data is not to blame.
            self._buffer_unstored([received], e if self.started.is_set() else DestinationUnreachable(str(e)))
            raise
        self._losing_data = False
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

        An error is not handled here but raised: it is logged, and the data object is handed to the buffer module if
        this module is buffered. The exception says what happens with it then:

        - DestinationUnreachable: the destination can not be reached. The data object is tried again every
          config.RETRY_INTERVAL seconds, until it is stored.
        - Any other exception: the data object itself can not be stored (e.g. since its format is not valid). It is kept
          in the bin of the buffer module and not tried again.

        So translate the errors of a connection, and only those:

            def _run(self, data: models.Data):
                try:
                    self.client.send(data.to_json())
                except ClientConnectionError as e:
                    raise DestinationUnreachable(f"The server does not answer: {e}") from e

        :param data: The data object to be processed.
        :raises DestinationUnreachable: If the destination can not be reached.
        """
        ...

    def _buffer_unstored(self, data_objects: list[models.Data], error: Exception):
        """
        Hands data objects which could not be stored to the buffer module, if this module is buffered. They are tried
        again if the error is a DestinationUnreachable, and are kept in the bin of the buffer module otherwise.

        Called with each data object whose _run failed. Only a module which collects data objects and writes several of
        them together calls it itself, with those of a write which failed: their _run is over by then.

        :param data_objects: The data objects.
        :param error: Why they could not be stored.
        """
        unreachable = isinstance(error, DestinationUnreachable)
        if unreachable:
            self._replay_from = time.monotonic() + config.RETRY_INTERVAL
        stored = [self._store_in_buffer(data=data, invalid=not unreachable) for data in data_objects]
        if unreachable and not all(stored) and not self._losing_data:
            self._losing_data = True
            self.logger.error("The data is lost while the destination of {0} is not reachable. Use a buffer module and "
                              "set 'buffered' to prevent this.".format(describe_configuration(self.configuration)))

    def _buffer_module(self) -> Optional["AbstractOutputModule"]:
        """
        :returns: The module buffering the data of this one. None if there is none or this module is not buffered -
                  which the buffer module itself never is.
        """
        if self.pipeline is None or not getattr(self.configuration, "buffered", False):
            return None
        return self.pipeline.buffer

    def _store_in_buffer(self, data: models.Data, invalid: bool) -> bool:
        """
        Hands a data object to the buffer module.

        An async store_buffer_data is awaited on the event loop of the buffer module (see ModuleEventLoop), which blocks
        the calling thread until it returned.

        :param data: The data object to be buffered.
        :param invalid: If True, the data object is kept in the bin and not tried again.
        :returns: True if the buffer module stored it, False otherwise - also if there is none.
        """
        success = False
        try:
            buffer = self._buffer_module()
            if buffer is not None:
                key = self.configuration.id + ("_bin" if invalid else "_buffer")
                success = buffer._invoke(buffer.store_buffer_data, key, data)
        except Exception as e:
            self.logger.error("Could not store data in buffer: {0}".format(str(e)),
                              exc_info=config.EXC_INFO)
        return success

    def _get_buffer(self) -> Optional[models.Data]:
        """
        Retrieves the oldest buffered data entry for this module from the buffer module.

        Called by _replay before the next data object is taken from the inbox, so that previously
        buffered data is replayed in order before new data is processed.
        An async get_buffer_data is awaited on the event loop of the buffer module, see _store_in_buffer.

        :returns: The oldest buffered data object, or None if no buffer is configured, the module is not
                  buffered or the buffer is empty.
        """
        data = None
        try:
            # A module which is not buffered does not ask the buffer module for data with every data object.
            buffer = self._buffer_module()
            if buffer is not None:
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
