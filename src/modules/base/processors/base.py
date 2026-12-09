"""
This is the base class of all processor modules. All implemented processor modules have to be derived from this class.
The derived child class has to be named 'ProcessorModule'.
"""
from abc import abstractmethod
from dataclasses import dataclass
from typing import Optional
import queue
import time

# Internal imports.
import config
import models
from modules.base.base import AbstractModule, QueueMonitor, QueueWorker
import utils.data_validation
from metrics import metrics_registry, data_context_map


class AbstractProcessorModule(AbstractModule):
    """
    !!!The derived child class has to be named 'ProcessorModule'!!!

    Abstract base class for the processor module.
    This class shows the required methods to be implemented by the derived child.

    Use: super().__init__(configuration)

    to call this base initialization when implementing the ProcessorModule __init__.

    :param configuration: The configuration object of the module.
    """
    field_requirements: list[str] = []
    """Data validation requirements for the fields dict."""
    tag_requirements: list[str] = []
    """Data validation requirements for the tags dict."""

    @dataclass
    class Configuration(models.ProcessorModule):
        """
        The configuration model of the processor module.
        """
        pass

    def __init__(self, configuration: Configuration, thread_safe: bool = False):
        super().__init__(configuration=configuration)
        self.current_input_data: Optional[models.Data] = None
        """The currently received data object. Used for replacing dynamic variables with local data."""
        self.queue: queue.Queue = queue.Queue()
        """A queue containing all the received data to be processed."""
        self._thread_safe: bool = thread_safe
        """If enabled, _run is only called by one thread like for output modules. 
        This has to be set before the execution of the start method."""
        self._queue_worker = QueueWorker(module=self, target=self._process_queue)
        """Starts the one thread working off the queue - with the first data object, and again after a restart."""
        self._metrics = metrics_registry.register(
            module_id=configuration.id,
            module_name=configuration.module_name,
            queue=self.queue if thread_safe else None,
        )
        self._queue_monitor = QueueMonitor(
            logger=self.logger,
            name=f"module '{configuration.id}'",
            hint="You are probably trying to process more data than we can handle.")
        """Logs how full the queue is, once per change instead of once per calling thread."""

    def _process_queue(self):
        """
        Continuously drains the data queue and processes each item by invoking _run.

        Runs in the dedicated thread started by run() through QueueWorker when thread_safe mode is enabled.
        Blocks on the queue with a timeout, so the loop notices within about a second that the module
        was stopped, and returns.

        Errors raised during processing are caught and logged per item so that a single
        failing item does not halt the queue worker.
        """
        while self._queue_worker.keep_running():
            # Do not process anything while the module is not ready. A module can also lose
            # its readiness again (e.g. a start method which blocks and raises on a connection
            # loss), so this is checked for every data object. The data waits in the queue
            # meanwhile, so nothing is lost and no producer is blocked.
            if not self._await_started() and not self._readiness_timed_out:
                # Stopped while waiting. Should the module be restarted meanwhile, it has to report its
                # readiness again before anything is processed.
                continue

            try:
                data = self.queue.get(block=True, timeout=1)  # This blocks until timeout.
                self.queue.task_done()
            except queue.Empty:
                time.sleep(0)
                continue

            ctx = data_context_map.get(data)
            if ctx is not None and ctx.internal_ts is not None:
                self._metrics.record_internal_wait(time.monotonic() - ctx.internal_ts)

            # Set the last received data for dynamic variables.
            self.current_input_data = data
            # We do not thread, since the output modules may not be thread safe.
            try:
                t0 = time.monotonic()
                original_data = data  # Keep old data object - required if _run() returns a new data object.

                data = self._invoke(self._run, data)

                self._metrics.record_processing_time(time.monotonic() - t0)
                self._metrics.record_processed()

                if data is None:
                    # _run dropped the data object, so there is nothing to forward.
                    continue

                # Propagate context if _run() returned a new data object.
                data_context_map.propagate(original_data, data)

                # Call the subsequent links.
                self._call_links(data)
            except Exception as e:
                self._metrics.record_error()
                self.logger.error("Something went wrong while executing processor module {0} ({1}): {2}"
                                  .format(self.configuration.module_name, self.configuration.id, str(e)),
                                  exc_info=config.EXC_INFO)

    def _validate_data(self, data: models.Data):
        """
        Validates the incoming data against field and tag requirements.
        Raises ValidationError if either check fails.

        :param data: The data object to validate.
        :raises utils.data_validation.ValidationError: If requirements are not satisfied.
        """
        valid_field_data, _, field_validation_messages = utils.data_validation.validate(
            data=data.fields, requirements=self.field_requirements)
        if not valid_field_data:
            messages = utils.data_validation.format_message(field_validation_messages)
            raise utils.data_validation.ValidationError(
                "Invalid field input data: {0}".format(" ".join(messages)))
        valid_tag_data, _, tag_validation_messages = utils.data_validation.validate(
            data=data.tags, requirements=self.tag_requirements)
        if not valid_tag_data:
            messages = utils.data_validation.format_message(tag_validation_messages)
            raise utils.data_validation.ValidationError(
                "Invalid tag input data: {0}".format(" ".join(messages)))

    def run(self, data: models.Data):
        """
        External entry point for passing data into the module.

        Validates the incoming data against the module's field and tag requirements before processing.
        What happens next depends on thread_safe mode:

          - thread_safe disabled: _run is called directly on the calling thread and
            the result is forwarded to downstream links before returning.
          - thread_safe enabled: data is placed on the internal queue and processed
            by a dedicated queue worker thread. The queue worker is started lazily on
            the first call, and again on the first call after the module was restarted
            in place (see QueueWorker). Incoming data is dropped and recorded as a drop
            if the queue has reached config.STOP_LIMIT to prevent unbounded memory growth.
            The fill level is logged by a QueueMonitor: a warning for each
            config.WARNING_LIMIT band the queue grows into and an error once data is
            dropped, each with a hysteresis and only once for all threads.

        Data objects with no measurement set are ignored and not forwarded.

        :param data: The data object to process.
        :raises utils.data_validation.ValidationError: If field or tag requirements are not satisfied.
                The error is caught internally and logged rather than propagated to the caller.
        """
        try:
            if not self.active:
                return

            ctx = data_context_map.get(data)
            if ctx is not None:
                self._metrics.record_link_wait(time.monotonic() - ctx.link_ts)
            self._metrics.record_received()

            # Validate the field input data.
            self._validate_data(data=data)

            if not data.measurement:
                return

            if self._thread_safe:
                # Start the queue processing for incoming data, unless it is running.
                self._queue_worker.start()
                if self.queue.qsize() < config.STOP_LIMIT:
                    # Stamp internal-queue entry time in the context (not on the data object).
                    if ctx is not None:
                        ctx.internal_ts = time.monotonic()
                    # Queue the data to be stored.
                    self.queue.put(data)
                    self._queue_monitor.update(size=self.queue.qsize())
                else:
                    self._metrics.record_drop()
                    self._queue_monitor.record_drop()
            else:
                # Non-thread-safe: run synchronously on the calling thread.
                # There is no queue to hold the data, so we wait here for the module to be ready.
                self._await_started()
                # Set the current data object for dynamic variables. A thread safe module has its queue worker set it
                # instead, since a data object which is only queued must not replace the one _run works on.
                self.current_input_data = data
                t0 = time.monotonic()
                original_data = data
                data = self._invoke(self._run, data)
                self._metrics.record_processing_time(time.monotonic() - t0)
                self._metrics.record_processed()

                if data is None:
                    # _run dropped the data object, so there is nothing to forward.
                    return

                # Propagate context if _run() returned a new data object.
                data_context_map.propagate(original_data, data)

                # Call the subsequent links.
                self._call_links(data)
        except Exception as e:
            self._metrics.record_error()
            self.logger.error("Something went wrong while executing processor module {0} ({1}): {2}"
                              .format(self.configuration.module_name, self.configuration.id, str(e)),
                              exc_info=config.EXC_INFO)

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
