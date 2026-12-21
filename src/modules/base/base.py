"""
This is the base class for all modules.
"""
__version__: int = 1
"""The auto-generated version of the module."""
from abc import ABC
import logging
import os
import asyncio
import concurrent.futures
import inspect
import threading
from typing import Any, Optional, TYPE_CHECKING
from collections.abc import Awaitable, Callable, Coroutine
import copy
import ast
import contextvars
import dataclasses
import time

# Internal imports.
import config
import data_layer
import models
import utils.data_validation
import utils.plugin_interface
from metrics import Flow, current_flow, metrics_registry
from modules.base.card import CARD_TYPES, Card, CardSettings, check_added_type
from modules.base.inbox import STOP_FLUSH_SHARE, Delivery, Inbox, QueueMonitor
from utils.logging import describe_configuration
if TYPE_CHECKING:
    from pipeline import Pipeline

_current_sender: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("current_sender", default=None)
"""The id of the module which passed on the data object the current thread processes. See current_sender."""

_current_input: contextvars.ContextVar[tuple[Optional["AbstractReceivingModule"], Optional[models.Data]]] = \
    contextvars.ContextVar("current_input", default=(None, None))
"""
The data object the current thread processes, and the module processing it. See
AbstractReceivingModule.current_input_data.
"""

current_module: contextvars.ContextVar[Optional["AbstractModule"]] = contextvars.ContextVar("current_module",
                                                                                           default=None)
"""
The module whose code the current thread runs: set while it processes a data object, and by the pipeline around its
start routine. A context variable is copied along with every call onto an event loop, so an async method sees it too.

How the pipeline tells that a change of it comes from a module (e.g. one adding and removing modules), and refuses it
once that module was stopped - see `Pipeline._refuse_stopped_caller`.
"""


class DynamicVariableException(Exception):
    """
    Base class for dynamic variable errors.
    The exception contains an error message.
    """
    pass


def describe_module(module_id: str, pipeline=None) -> str:
    """
    Names a module in log messages by its id (see `utils.logging.describe_configuration`). A module which is not running
    is named by its entry in the configuration of the pipeline, and one which is not in there either by its id alone.
    Never raises, since it is used while logging errors.

    :param module_id: The id of the module.
    :param pipeline: The pipeline the module runs in.
    :returns: The description of the module.
    """
    module = pipeline.modules.get(module_id) if pipeline is not None else None
    configuration = getattr(module, "configuration", None)
    if configuration is None:
        # Not created yet, or not at all - e.g. since it is not installed.
        configuration = next((entry for entry in getattr(pipeline, "configuration", None) or []
                              if getattr(entry, "id", None) == module_id), None)
    return f"'{module_id}'" if configuration is None else describe_configuration(configuration)


class ModuleEventLoop:
    """
    The event loop all async methods of a module run on - start, stop, _run and the buffer methods alike.

    Async libraries tie their objects to the event loop which created them (an aiohttp session, an asyncpg
    connection, an asyncua client). start, stop and _run are called by different threads, so if each of them ran
    on an event loop of its calling thread, a client created in start could neither be used in _run nor be closed
    in stop. Instead, this event loop runs on a thread of its own ('Loop_<module id>'), and the calling threads
    hand their coroutines over to it and wait for the result. It keeps running between the calls, so tasks a start
    method leaves running in the background keep running as well.

    Tag and variable modules use the event loop of their input module, since they normally use its client.

    The event loop is opened by the first async call and stays open as long as one of the modules which used it is
    active. Once the last of them was stopped, the running calls get up to config.STOP_TIMEOUT to end by themselves.
    Whatever is still left after that - background tasks included - is cancelled, and the event loop is closed.
    A module which is restarted in place opens a new one with its next async call.

    :param name: The id of the module owning the event loop.
    :param logger: The logger of that module.
    :param description: What the module is called in messages (see `utils.logging.describe_configuration`). Its id by
        default.
    """

    def __init__(self, name: str, logger: logging.Logger, description: Optional[str] = None):
        self.name = name
        self.logger = logger
        self.description = description or f"'{name}'"
        self._lock = threading.Lock()
        """Guards everything below. Held while a coroutine is handed over, so the event loop can not be released
        between a caller getting it and the coroutine arriving there."""
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        """The open event loop. None before the first async call, and again once it was released."""
        self._thread: Optional[threading.Thread] = None
        """The thread running the open event loop."""
        self._calls: set[concurrent.futures.Future] = set()
        """The running calls on the open event loop, which get the chance to end before it is closed."""
        self._users: set = set()
        """The modules which used the open event loop. It is released once all of them were stopped."""

    def run(self, module: "AbstractModule", coroutine: Coroutine) -> Any:
        """
        Awaits a coroutine on the event loop, opening the event loop if necessary.
        Blocks the calling thread until the coroutine returned.

        :param module: The module the coroutine belongs to.
        :param coroutine: The coroutine.
        :returns: The return value of the coroutine.
        :raises RuntimeError: If called by the thread of the event loop itself, which would wait for itself forever.
        :raises Exception: Re-raises any exception raised by the coroutine.
        """
        with self._lock:
            if self._thread is threading.current_thread():
                coroutine.close()
                raise RuntimeError("The event loop of module {0} can not wait for a coroutine it has to run itself. "
                                   "Please await the method instead of calling it synchronously."
                                   .format(self.description))
            if self._loop is None:
                self._open()
            self._users.add(module)
            calls = self._calls
            call = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
            calls.add(call)
        try:
            # Deliberately without a timeout. This also carries start methods which run for the lifetime of the
            # module, and returning early would hand the caller a result the coroutine has not produced yet.
            return call.result()
        finally:
            with self._lock:
                calls.discard(call)
            # A module which is no longer active does not keep the event loop open - e.g. an output module whose
            # inbox thread picked up one last data object while the module was being stopped.
            self.release(module=module, only_if_inactive=True)

    def release(self, module: "AbstractModule", only_if_inactive: bool = False):
        """
        Releases the event loop for the given module, which was stopped.
        The event loop is closed once none of the modules which used it is left. Returns without waiting for that.

        :param module: The stopped module.
        :param only_if_inactive: If True, an active module is not released. Checked under the lock, so a module
            which is restarted in place meanwhile is not released by mistake.
        """
        with self._lock:
            if only_if_inactive and module.active:
                return
            self._users.discard(module)
            if self._users or self._loop is None:
                return
            loop = self._loop
            self._loop, self._thread = None, None
            # Ends run_forever in _serve, which then closes the event loop. Calls handed over before were queued
            # before this, so they all arrive and get their chance to end.
            loop.call_soon_threadsafe(loop.stop)

    def _open(self):
        """
        Opens a new event loop on a thread of its own. Called with the lock held.
        """
        loop = asyncio.new_event_loop()
        self._calls = set()
        self._thread = threading.Thread(target=self._serve, args=(loop, self._calls),
                                        daemon=True, name="Loop_{0}".format(self.name))
        self._loop = loop
        self._thread.start()

    def _serve(self, loop: asyncio.AbstractEventLoop, calls: set[concurrent.futures.Future]):
        """
        Runs the event loop until it is released, then closes it.

        Closing is done here and not by a task on the event loop, since a module may cancel all other tasks of its
        event loop by itself (e.g. once its start method ends), which would include such a task.

        :param loop: The event loop.
        :param calls: The running calls on the event loop.
        """
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
            with self._lock:
                if self._loop is loop:
                    # Not released, but stopped by a module itself. The next async call opens a new one.
                    self._loop, self._thread = None, None
            # The running calls get the chance to end by themselves first.
            self._complete(loop, self._wait_for_calls(calls))
            # Whatever is left now, background tasks included, is cancelled.
            tasks = asyncio.all_tasks(loop)
            if tasks:
                self.logger.debug("Cancelling {0} task(s) still running on the event loop of module {1}."
                                  .format(len(tasks), self.description))
                for task in tasks:
                    task.cancel()
                self._complete(loop, asyncio.wait(tasks, timeout=config.STOP_TIMEOUT))
            self._complete(loop, loop.shutdown_asyncgens())
        finally:
            loop.close()

    async def _wait_for_calls(self, calls: set[concurrent.futures.Future]):
        """
        Waits at most config.STOP_TIMEOUT seconds for the given calls to end.

        :param calls: The running calls.
        """
        deadline = time.monotonic() + config.STOP_TIMEOUT
        while time.monotonic() < deadline:
            with self._lock:
                if all(call.done() for call in calls):
                    return
            await asyncio.sleep(0.05)

    def _complete(self, loop: asyncio.AbstractEventLoop, awaitable: Awaitable):
        """
        Runs the event loop until the given awaitable is done. Never raises, since closing the event loop must go on.

        :param loop: The event loop.
        :param awaitable: The awaitable.
        """
        try:
            loop.run_until_complete(awaitable)
        except asyncio.CancelledError:
            # A task of the module cancelled all other tasks, the one running the awaitable included.
            pass
        except Exception as e:
            self.logger.warning("Something went wrong while closing the event loop of module {0}: {1}"
                                .format(self.description, str(e)), exc_info=config.EXC_INFO)


class AbstractModule(ABC):
    """
    All modules have to be derived from this one.

    :param configuration: The configuration object of the module.
    """
    card: str | None = None
    """
    The type of the module's own dashboard card (`"bar"`, `"image"`, ...), or None for a module without one. A module
    declaring it has the card on its dashboard from the moment it is created, and shows something on it with
    `show_card`. Cards it only needs while it runs are added with `add_card`.
    """
    _warned_no_card: bool = False
    inbox: Optional[Inbox] = None
    """
    The data objects waiting for the module, see `AbstractReceivingModule`. None for a module no other module links
    to: input and variable modules.
    """
    pipeline: Optional["Pipeline"] = None
    """
    The pipeline which created the module, and which it finds the modules it links to and refers to in. None for a
    module no pipeline created, which passes no data on.
    """
    last_data: Optional[models.Data] = None
    """The last data object the module passed on: what `${<id>.<key>}` of another module reads."""
    start_error: Optional[str] = None
    """
    Why the last start attempt of the module failed, while it waits to be retried. None while an attempt runs and once
    one succeeded.
    """
    version: int = __version__
    """The version of the module."""
    public: bool = True
    """Is this module public?"""
    description: str = ""
    """A short description."""
    author: str = ""
    """The author name."""
    email: str = ""
    """The email address of the author."""
    deprecated: bool = False
    """Is this module deprecated."""
    third_party_requirements: list[str] = []
    """Define your requirements here."""
    _active: bool = False
    _reported_orphan: bool = False

    @property
    def active(self) -> bool:
        """
        Is the module currently active. Not the same as self.configuration.active, which represents the general state!
        """
        return self._active

    @active.setter
    def active(self, value: bool):
        self._active = bool(value)
        if self._active:
            self._deactivated_event().clear()
        else:
            self._deactivated_event().set()

    def _deactivated_event(self) -> threading.Event:
        """
        :returns: The event which is set while the module is not active, see `_stopped_within`.
        """
        deactivated = self.__dict__.get("_deactivated")
        if deactivated is None:
            deactivated = self.__dict__["_deactivated"] = threading.Event()
            if not self._active:
                deactivated.set()
        return deactivated

    def _stopped_within(self, seconds: float) -> bool:
        """
        Waits until the module is stopped (`active` is set to False), at most the given seconds - a wait which, unlike
        time.sleep, ends the moment the module is stopped.

        :param seconds: The seconds to wait at most.
        :returns: True if the module is not active (anymore).
        """
        return self._deactivated_event().wait(timeout=seconds)

    def __init__(self, configuration):
        self.logger: logging.Logger = logging.getLogger(
            f"{config.APP_NAME.lower()}.{configuration.module_name}.{configuration.id}")
        """The logger of the instantiated child class."""
        self.configuration = configuration
        """The configuration of the module."""
        self.cards: dict[str, Card] = {}
        """The dashboard cards of the module by their id: its own one, if it declares one, and those it added."""
        if self.card is not None:
            self.cards[configuration.id] = Card(configuration.id, self.card, configuration)
            if self.card not in CARD_TYPES:
                # Not refused: a module newer than this Core still does its work.
                self.logger.warning("Module {0} declares a card of the type '{1}', which the dashboard of this "
                                    "version can not draw.".format(describe_configuration(configuration), self.card))
        for package in self.third_party_requirements:
            satisfied, message = utils.plugin_interface.requirement_is_installed(package)
            if not satisfied:
                self.logger.warning(message)
                utils.plugin_interface.install_plugin_requirement(package)
        try:
            # Import the required third party packages.
            self.import_third_party_requirements()
        except ImportError as e:
            self.logger.critical("Could not import required packages: {0}. Please try to install '{1}'."
                                 .format(str(e), ', '.join(map(str, self.third_party_requirements))))
            raise
        self.active = self.configuration.active
        self.started: threading.Event = threading.Event()
        """Is the module ready to process data.
        Set automatically as soon as the start method returns. Modules whose start method blocks
        for the lifetime of the module have to set this themselves before entering their loop."""
        self._readiness_timed_out: bool = False
        """Did waiting for the readiness already time out once.
        Prevents stalling every single data object for a module which never reports readiness."""
        self._missing_links: set[str] = set()
        """The linked modules _call_links did not find in the pipeline, so each is reported once until it is back."""
        self._event_loop: ModuleEventLoop = ModuleEventLoop(name=configuration.id, logger=self.logger,
                                                            description=describe_configuration(configuration))
        """The event loop the async methods of this module run on. Tag and variable modules use the one of their
        input module instead, see _get_event_loop."""

    @property
    def own_card(self) -> Optional[Card]:
        """
        The card the class of the module declares (`card`). None if it declares none.
        """
        return self.cards.get(self.configuration.id)

    @property
    def card_content(self) -> Optional[dict[str, Any]]:
        """
        What the module's own card shows (see `Card.content`). None while it shows nothing, and without one.
        """
        return self.own_card.content if self.own_card is not None else None

    def show_card(self, **fields):
        """
        Show something on the module's own card (see `Card.show`).

        :param fields: What a card of its type shows.
        """
        if self.own_card is not None:
            self.own_card.show(**fields)
        elif not self._warned_no_card:
            self._warned_no_card = True
            self.logger.warning("Module {0} declares no card, so its card is not shown."
                                .format(describe_configuration(self.configuration)))

    def clear_card(self):
        """
        Take back what the module's own card shows, e.g. when the module starts anew (see `Card.clear`).
        """
        if self.own_card is not None:
            self.own_card.clear()

    def add_card(self, key: str, type: str, **settings) -> Card:
        """
        Add a card to a dashboard while the module runs, e.g. one per result of a training:

            self.add_card("loss", type="xy_list", dashboard="Training", name="Loss").show(y_keys=["loss"], data=...)

        The card belongs to the module: it goes when the module does, and is no part of the configuration. So the
        user can not move it - the dashboard places it by its `start_priority` - and it only shows something: what a
        user enters is sent to a module, which only its own card stands for.

        :param key: What the card is called within the module. Adding a card under the same key again replaces it, so
            a module repeating its work does not pile up cards.
        :param type: The type of the card, as `card` declares it for the module's own one: one of `CARD_TYPES` which
            takes no input.
        :param settings: What the card is called and where it goes, see `CardSettings`.
        :returns: The card, which shows nothing yet (see `Card.show`).
        :raises ValidationError: If the type or a setting is not valid. No card is added then.
        """
        check_added_type(type)
        card = Card(f"{self.configuration.id}-{key}", type, CardSettings(**settings))
        self.cards[card.id] = card
        if self.pipeline is not None:
            # The dashboards are laid out anew.
            self.pipeline.changes.changed()
        return card

    @classmethod
    def import_third_party_requirements(cls) -> bool:
        """
        Check if all third party requirements are successfully imported.
        Raises an ImportError if the import was not successful.

        Import here the third party requirements as follows:
          global package
          import package

        :returns: True if the import was successful.
        """
        pass

    @staticmethod
    def get_config_data(input_module_instance=None) -> dict[str, Any]:
        """
        Retrieve options for selected configuration parameters of this module.

        :param input_module_instance: If it is a variable or tag module, provide the input_module_instance
        if it is required for this module.
        :returns: A dictionary containing the parameter as key and a list of options as value.
        """
        return {}

    def start(self):
        """
        Method for starting the module. Is called by a separate thread.
        InputModules and OutputModules normally connect to a data source.
        VariableModules start a subscription. May be implemented as either a regular or an async method.
        All async methods of a module run on the same event loop (see ModuleEventLoop), so an async client
        created here can be used by an async _run and closed by an async stop. Tasks created here keep running
        after start returned, until the module is stopped.
        The start method is only called if the module is active (self.configuration.active).
        """
        ...

    def _await_started(self) -> bool:
        """
        Waits until the module reported that it is ready to process data.

        The module logic must not be executed before the start method established whatever it
        needs (e.g. a database connection), since the start method is called in its own thread
        and is retried until it succeeds - data can arrive long before that.

        Called for every data object, since a module can also lose its readiness again (e.g. a
        start method which blocks and raises on a connection loss).

        Waits at most config.START_TIMEOUT seconds. A module which neither returns from its start
        method nor sets self.started itself is not blocked forever, it only loses the guarantee -
        and it is only waited for once, so such a module does not stall every data object by the
        full timeout. As soon as the module reports its readiness, the guarantee applies again.

        :returns: True if the module is ready, False if it was stopped or the timeout was reached.
        """
        if self.started.is_set():
            # Readiness was (re-)reported, so wait again should it be lost later on.
            self._readiness_timed_out = False
            return True
        if self._readiness_timed_out:
            # Already waited the full timeout for this module without success.
            return False
        waited: int = 0
        while self.active and not self.started.wait(timeout=1):
            waited += 1
            if waited >= config.START_TIMEOUT:
                self.logger.warning("The module did not report to be ready within {0} s. "
                                    "Processing the data anyway.".format(config.START_TIMEOUT))
                self._readiness_timed_out = True
                return False
        return self.started.is_set()

    def _await_input_module(self) -> bool:
        """
        Waits until the input module this module depends on reported that it is ready.

        Tag and variable modules normally use a resource of their input module (e.g. a single
        database connection shared by all of its tag and variable modules). That resource only
        exists once the start method of the input module established it, and the input module
        is started in its own thread, so it can still be connecting when this module starts.

        Waits at most config.START_TIMEOUT seconds, and returns early if either module is
        deactivated in the meantime. Modules without an input module return immediately.

        :returns: True if there is no input module or it is ready, False otherwise.
        """
        input_module_instance = getattr(self, "input_module_instance", None)
        if input_module_instance is None:
            return True
        started = getattr(input_module_instance, "started", None)
        if started is None:
            # An input module which does not provide the readiness flag can not be awaited.
            return True
        if started.is_set():
            return True
        waited: int = 0
        while self.active and input_module_instance.active and not started.wait(timeout=1):
            waited += 1
            if waited >= config.START_TIMEOUT:
                self.logger.warning("The input module {0} did not report to be ready within {1} s. "
                                    "Starting anyway."
                                    .format(describe_module(input_module_instance.configuration.id,
                                                            input_module_instance.pipeline),
                                            config.START_TIMEOUT))
                return False
        return started.is_set()

    def _get_event_loop(self) -> ModuleEventLoop:
        """
        The event loop the async methods of this module run on.

        Tag and variable modules use the event loop of their input module, since they normally use its client,
        and an async client only works on the event loop which created it.

        :returns: The event loop.
        """
        input_module_instance = getattr(self, "input_module_instance", None)
        if isinstance(input_module_instance, AbstractModule):
            return input_module_instance._get_event_loop()
        return self._event_loop

    def _invoke(self, method, *args, **kwargs):
        """
        Calls a method of this module, which may be implemented as either a regular or an async method.

        A regular method is simply called. An async method is awaited on the event loop of the module, which
        blocks the calling thread until it returned - see ModuleEventLoop.

        :param method: The method to call.
        :param args: Positional arguments forwarded to the method.
        :param kwargs: Keyword arguments forwarded to the method.
        :returns: The return value of the method.
        :raises Exception: Re-raises any exception raised by the method.
        """
        if not inspect.iscoroutinefunction(method):
            return method(*args, **kwargs)
        return self._get_event_loop().run(module=self, coroutine=method(*args, **kwargs))

    def _release_event_loop(self):
        """
        Releases the event loop of the module once it was stopped. See ModuleEventLoop.release.
        """
        self._get_event_loop().release(module=self)

    def __init_subclass__(cls, **kwargs):
        """
        Automatically wraps any stop() defined in a subclass so the cleanup of the inbox and the event loop always
        runs, without touching child implementations.

        Supports both synchronous and asynchronous stop() implementations.
        If the child defines async def stop(), the wrapper awaits it on the event loop of the
        module via _invoke, the same one its start and _run run on.
        """
        super().__init_subclass__(**kwargs)
        if "stop" in cls.__dict__:
            original_stop = cls.__dict__["stop"]

            def _wrapped_stop(self, *args, **kwargs):
                try:
                    AbstractModule._invoke(self, original_stop, self, *args, **kwargs)
                finally:
                    AbstractModule._stop_inbox(self)
                    AbstractModule._release_event_loop(self)

            cls.stop = _wrapped_stop

    def work_off_inbox(self) -> bool:
        """
        Waits until the module worked off what is waiting in its inbox, for STOP_FLUSH_SHARE of config.STOP_TIMEOUT at
        most. Called right before the module is stopped, so the data objects passed to it already are not lost. Data
        objects arriving meanwhile do not prolong the wait.

        Returns at once for a module without an inbox, and for one which is not ready: it works off nothing.

        :returns: True if the module worked off what was waiting.
        """
        if self.inbox is None:
            return True
        if not self.started.is_set():
            return not len(self.inbox)
        return self.inbox.wait_for_backlog(timeout=config.STOP_TIMEOUT * STOP_FLUSH_SHARE)

    def _stop_inbox(self):
        """
        Wakes the threads working off the inbox of the module, if it has one, so they notice the module was stopped,
        and drops what is still waiting in it - recorded as drops of the module. A buffered output module does not
        buffer it either: the pipeline gave the module most of config.STOP_TIMEOUT to work it off before (see
        work_off_inbox).

        A thread busy with a data object finishes it first. One which is still busy once the module was stopped is
        reported by the pipeline as leaked.
        """
        if self.inbox is None:
            return
        self.inbox.wake()
        dropped = len(self.inbox.clear())
        if dropped:
            self.logger.warning("Module {0} was stopped before it worked off its inbox. Dropping {1} data object(s)."
                                .format(describe_configuration(self.configuration), dropped))
            metrics = metrics_registry.get(self.configuration.id)
            if metrics is not None:
                metrics.record_drop(dropped)

    def stop(self):
        """
        Method for stopping the module. Is called by a separate thread.
        TagModules and ProcessorModules do (normally) not need to implement a stop routine.
        May be implemented as either a regular or an async method — both are supported.
        The inbox of the module is cleaned up after stop() completes, regardless of implementation type.
        Afterward, the event loop of the module is released, which cancels the tasks still running on it.
        """
        self._stop_inbox()
        self._release_event_loop()

    def _call_links(self, data: Optional[models.Data]):
        """
        Passes a data object on to the modules this one links to, each a copy of its own. A linked module which is not
        active is left out. The linked modules process it on threads of their own, so this returns at once.

        Nothing is passed on for None or a data object without a measurement: both mean the data object was dropped.

        The copies carry on the flow of the data object (see `metrics.current_flow`), or start one if there is none.
        A module whose links all lead back into modules the flow passed already - or which has no links - ends it.

        :param data: The data object.
        """
        if not self.active or not data_layer.running:
            return
        if data is None or not data.measurement.strip():
            return

        # A thread which outlives the stop routine of its module - a module which ignores
        # self.active, or one stuck in a call that does not return - can not be killed, since
        # Python has no way of terminating a thread. What it must not do is keep feeding data
        # into a configuration it no longer belongs to.
        registered = self.pipeline.modules.get(self.configuration.id) if self.pipeline is not None else None
        if registered is None:
            # The module was removed, or the whole configuration was stopped. Reported once, not with every data
            # object such a module keeps passing on.
            if not self._reported_orphan:
                self._reported_orphan = True
                self.logger.error(f"Could not find module {describe_configuration(self.configuration)} in its "
                                  f"pipeline. The data it passes on is dropped.")
            return
        if registered is not self:
            # The module id is registered again, but with a newer instance than this one.
            return
        self.last_data = data
        self.pipeline.data_changes.changed()

        links = getattr(self.configuration, "links", [])
        now = time.monotonic()
        flow = current_flow.get()
        if flow is None:
            flow = Flow(source_id=self.configuration.id, started=now)
        elif not set(links) - flow.visited:
            metrics_registry.record_end_to_end(source_id=flow.source_id, output_id=self.configuration.id,
                                               seconds=now - flow.started)
        if not links:
            return

        onward = dataclasses.replace(flow, visited=flow.visited | {self.configuration.id})
        for module_id in links:
            linked = self.pipeline.modules.get(module_id)
            if linked is None:
                if module_id not in self._missing_links:
                    self._missing_links.add(module_id)
                    self.logger.error(f"Could not find linked module {describe_module(module_id, self.pipeline)} in "
                                      f"the pipeline.")
                continue
            self._missing_links.discard(module_id)
            if not linked.active:
                continue
            try:
                linked.run(copy.deepcopy(data), flow=onward, sender=self.configuration.id)
            except Exception as e:
                self.logger.error("Could not pass data to linked module {0}: {1}"
                                  .format(describe_module(module_id, self.pipeline), str(e)),
                                  exc_info=config.EXC_INFO)

    def _dyn(self, input_data: Any, data_type: list[str] | str | None = None) -> Any:
        """
        This method receives an input value and replaces all dynamic variables e.g. '${module_id.key}'
        with the current value of the linked module.
        All attributes of a variable possibly containing variables have to be given to this function before applied.

        !CAUTION: we can not guarantee that the data type fits the one defined for the field!
        However, you can try to convert to one of the given data types.
        If a conversion is not possible, we will raise a DynamicVariableException.
        But if more than one dynamic variable was in the input_string, we also return a string.

        If the replacement of the dynamic variable went wrong (e.g. because of a missing value or wrong data type),
        an DynamicVariableException is raised.

        :param input_data: The input data possibly containing dynamic variables.
        :param data_type: The data type we try the dynamic variable. Can be list, dict, str, int, float, or bool.
        :returns: The input with the dynamic variables replaced by the actual value.
        """
        try:
            available_data_types = {"str": str, "bool": bool, "float": float, "int": int, "list": list, "dict": dict}
            """A dictionary containing all available data types for conversion."""

            # To be safe, we make the input_string a string.
            input_string = str(input_data)

            # Convert to list.
            if data_type is None:
                data_type = []
            if not isinstance(data_type, list):
                data_type = [data_type]
            # Make every entry a lowered string.
            converted_data_types: list[type] = []
            for item in data_type:
                key = str(item).lower()

                if key not in available_data_types:
                    raise DynamicVariableException(
                        f"Unknown data type {item}. "
                        f"Allowed types are: {', '.join(available_data_types)}."
                    )

                converted_data_types.append(available_data_types[key])

            extracted_variables: list[str] = []
            """The extracted dynamic variables as str, without the markers (e.g. 'REST_Test.[0]')."""

            def _extract_variables(input_string_temp: str):
                """
                Recursively search for variables in string.
                """
                start = input_string_temp.find("${")
                if start != -1:
                    end = input_string_temp[start:].find("}")
                    if end != -1:
                        end = start + end
                else:
                    # No end found.
                    return

                # Check if the markers were found in the string.
                if start != -1 and end != -1 and start < end:
                    result = input_string_temp[start + len("${"):end]
                elif start != -1 and end == -1:
                    raise DynamicVariableException("Found an incomplete marker in '{0}'.".format(input_string))
                else:
                    # If there are no more markers, we leave this function.
                    return

                extracted_variables.append(result)
                new_input_string = input_string_temp.replace("${" + result + "}", '')
                # Recursively call this function until there are no more dynamic variables.
                _extract_variables(new_input_string)

            # Make input to string to be safe and extract dynamic variables if there are.
            _extract_variables(str(input_string))

            processed_input_string = input_string
            if extracted_variables:
                for variable_text in extracted_variables:
                    module_id = variable_text.split('.', 1)[0]
                    key = variable_text.split('.', 1)[1]
                    if module_id == "local":
                        if getattr(self, "current_input_data", None) is not None:
                            data = self.current_input_data
                            # Check if the key is 'measurement'.
                            if key.lower() == "measurement":
                                value = data.measurement
                            elif key.lower() == "time":
                                value = data.time
                            else:
                                # Check if the key is in the fields dict.
                                value = data.fields.get(key, None)
                                if value is None:
                                    # If it was not in the fields dict, we check if the key is in the tags dict.
                                    value = data.tags.get(key, None)
                                if value is None:
                                    raise DynamicVariableException("Could not replace dynamic variable '{0}'. "
                                                                   "Could not find key '{1}' in fields or tags."
                                                                   .format(input_string, key))
                        else:
                            raise DynamicVariableException("Could not replace dynamic variable '{0}'. "
                                                           "Referenced module has no latest data. "
                                                           "Only tag, output, and processor modules support 'local'."
                                                           .format(input_string))
                    elif module_id == "env":
                        value = os.getenv(key, None)
                        if value is None:
                            raise DynamicVariableException("Could not replace dynamic variable '{0}'. "
                                                           "Could not find key '{1}' in environment variables."
                                                           .format(input_string, key))
                    else:
                        referenced = self.pipeline.modules.get(module_id) if self.pipeline is not None else None
                        if referenced is not None:
                            if referenced.last_data is not None:
                                data = referenced.last_data
                                # Check if the key is in the fields dict.
                                value = data.fields.get(key, None)
                                if value is None:
                                    # If it was not in the fields dict, we check if the key is in the tags dict.
                                    value = data.tags.get(key, None)
                                if value is None:
                                    raise DynamicVariableException("Could not replace dynamic variable '{0}'. "
                                                                   "Could not find key '{1}' in fields or tags."
                                                                   .format(input_string, key))
                            else:
                                raise DynamicVariableException("Could not replace dynamic variable '{0}'. "
                                                               "Referenced module has no latest data."
                                                               .format(input_string))
                        else:
                            raise DynamicVariableException("Could not replace dynamic variable '{0}'. "
                                                           "Could not find module with the id '{1}'."
                                                           .format(input_string, module_id))

                    # Replace the input with the value.
                    if input_string == "${" + variable_text + "}":
                        # If the input is only the dynamic variable, we keep the data type of the value.
                        # Starting with '${' and ending with '}' is not enough: e.g. a template like
                        # '${local.prompt} ... {% endfor %}' would be replaced by the value alone.
                        processed_input_string = value
                    else:
                        # We have to convert it to a string.
                        processed_input_string = processed_input_string.replace(
                            "${" + variable_text + "}", str(value))

            def _literal(value: Any) -> Any:
                """
                A text written as a Python literal - a list, a dict, a number - as that literal, anything else as it is.
                """
                try:
                    return ast.literal_eval(value)
                except Exception:
                    return value

            if not converted_data_types:
                return _literal(processed_input_string)

            # Try to convert to the given data types, in their order. A text asked for as a text stays as it is: read
            # as a literal first, the part number '12E5' became '1200000.0', and '0x1F' became '31'.
            for defined_data_type in converted_data_types:
                value = processed_input_string
                if defined_data_type is not str and isinstance(value, str):
                    value = _literal(value)
                try:
                    if defined_data_type == list:
                        return value if isinstance(value, list) else [value]
                    return defined_data_type(value)
                except Exception:
                    continue
            raise DynamicVariableException(
                f"Could not convert dynamic variable '{processed_input_string}' "
                f"to one of the given data types: {', '.join(str(x) for x in data_type)}.")
        except DynamicVariableException:
            raise
        except Exception as e:
            raise DynamicVariableException("Something unexpected went wrong while trying to "
                                           "replace dynamic variable '{0}': {1}"
                                           .format(input_string, str(e)))


class AbstractReceivingModule(AbstractModule):
    """
    The base of every module other modules link to: tag, processor and output modules.

    A data object passed to the module waits in its inbox until a thread of the module takes it out and processes it
    with `_process`. How many threads do, and whether every data object waits or only the latest of each sending
    module, is configured on the module: `worker_count` and `latest_data_only`. A module which processes one data
    object at a time - an output module, or a processor module created with `thread_safe` - has a single thread.

    :param configuration: The configuration object of the module.
    """
    field_requirements: list[str] = []
    """Data validation requirements for the fields dict."""
    tag_requirements: list[str] = []
    """Data validation requirements for the tags dict."""
    kind: str = "module"
    """What the module is called in its log messages, e.g. 'processor module'."""
    inbox_hint: str = ""
    """An explanation appended to the warnings about a full inbox."""

    def __init__(self, configuration):
        super().__init__(configuration=configuration)
        self._last_input_data: Optional[models.Data] = None
        """The last data object the module took on, on whichever thread. See current_input_data."""
        self.inbox: Inbox = Inbox(latest_only=bool(getattr(configuration, "latest_data_only", False)))
        """The data objects waiting for the module."""
        self._queue_monitor = QueueMonitor(logger=self.logger,
                                           name=f"module {describe_configuration(configuration)}",
                                           hint=self.inbox_hint)
        """Logs how full the inbox is, once per change instead of once per sending thread."""
        self._consumers_lock = threading.Lock()
        """Guards the keys of _consumers."""
        self._consumers: dict[threading.Thread, Optional[float]] = {}
        """
        The threads working off the inbox, each with the time (time.monotonic) it took its current data object, or
        None while it waits for one. A thread leaves once the module was stopped, and the first data object after a
        restart in place starts a new one - unless the previous one did not notice the stop yet and simply carries on.
        """
        self._metrics = metrics_registry.register(module_id=configuration.id, module_name=configuration.module_name,
                                                  inbox=self.inbox)

    def _worker_count(self) -> int:
        """
        :returns: The number of threads working off the inbox; 0 for a thread of its own for every data object.
        """
        return max(0, getattr(self.configuration, "worker_count", 1))

    def run(self, data: models.Data, flow: Optional[Flow] = None, sender: Optional[str] = None):
        """
        Hands a data object to the module. It waits in the inbox of the module for one of the threads of the module,
        which are started with the first data object, and again with the first one after a restart in place. With a
        `worker_count` of 0, a thread of its own processes it instead.

        A data object the module does not accept (see `_accept`) is left out. If the inbox is full, see `_inbox_full`.
        The fill level of the inbox is logged by a QueueMonitor: a warning for each config.WARNING_LIMIT band it grows
        into and an error once data is dropped, each with a hysteresis and only once for all sending threads.

        :param data: The data object.
        :param flow: The flow it belongs to. None for a data object which did not come from a module of the pipeline.
        :param sender: The id of the module which sent it.
        """
        if not self.active:
            return
        self._metrics.record_received()
        try:
            if not self._accept(data):
                return
        except Exception as e:
            self._metrics.record_error()
            self.logger.error("Something went wrong while executing {0} {1}: {2}"
                              .format(self.kind, describe_configuration(self.configuration), str(e)),
                              exc_info=config.EXC_INFO)
            return

        delivery = Delivery(data=data, flow=flow, arrived=time.monotonic(), sender=sender)
        worker_count = self._worker_count()
        if worker_count == 0:
            threading.Thread(target=self._process_alone, args=(delivery,), daemon=True,
                             name=f"Inbox_{self.configuration.id}").start()
            return
        outcome = self.inbox.put(delivery)
        if outcome == "full":
            self._inbox_full(data)
            return
        if outcome == "replaced":
            self._metrics.record_drop()
        self._start_consumers(worker_count)

        now = time.monotonic()
        with self._consumers_lock:
            busy = [(thread, None if since is None else now - since) for thread, since in self._consumers.items()]
        for thread, busy_for in busy:
            self._queue_monitor.update_worker(key=thread, busy_for=busy_for)
        self._queue_monitor.update(size=len(self.inbox))

    def _accept(self, data: models.Data) -> bool:
        """
        Checks a data object passed to the module, on the thread passing it.

        :param data: The data object.
        :returns: False for a data object the module leaves out: one without a measurement.
        :raises utils.data_validation.ValidationError: If field or tag requirements are not satisfied.
        """
        self._validate_data(data=data)
        return bool(data.measurement)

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

    def _inbox_full(self, data: models.Data):
        """
        Called for a data object which did not fit into the inbox, since config.STOP_LIMIT data objects are waiting
        already. It is dropped and recorded as a drop.

        :param data: The data object.
        """
        self._metrics.record_drop()
        self._queue_monitor.record_drop()

    def _start_consumers(self, count: Optional[int] = None):
        """
        Starts threads working off the inbox, until there are the given number. None for a module stopped meanwhile.

        They are started with the first data object. A module which has something to work off before (e.g. an output
        module with data in the buffer module) calls this at the end of its start method.

        :param count: The number of threads. None for as many as the module works with.
        """
        count = self._worker_count() if count is None else count
        with self._consumers_lock:
            if not self.active:
                return
            while len(self._consumers) < count:
                thread = threading.Thread(target=self._consume, daemon=True, name=f"Inbox_{self.configuration.id}")
                self._consumers[thread] = None
                thread.start()

    def _keep_consuming(self, thread: threading.Thread) -> bool:
        """
        Asked by a thread working off the inbox before each data object. Once it returns False, the thread is no longer
        counted and has to return, since the next data object may start its successor right away.

        :param thread: The asking thread.
        :returns: True as long as the module is active.
        """
        with self._consumers_lock:
            if self.active:
                return True
            self._consumers.pop(thread, None)
            return False

    def _consume(self):
        """
        Works off the inbox, one data object after the other, until the module is stopped.

        Nothing is processed while the module is not ready. A module can also lose its readiness again (e.g. a start
        method which blocks and raises on a connection loss), so this is checked for every data object. The data waits
        in the inbox meanwhile, so nothing is lost and no sender is blocked.
        """
        thread = threading.current_thread()
        while self._keep_consuming(thread):
            if not self._await_started() and not self._readiness_timed_out:
                # Stopped while waiting. Should the module be restarted meanwhile, it has to report its readiness
                # again before anything is processed.
                continue
            data = self._replay()
            if data is not None:
                self._handle(data=data, flow=None, sender=None, thread=thread)
                continue
            delivery = self.inbox.take(timeout=1)
            if delivery is None:
                continue
            try:
                self._metrics.record_wait(time.monotonic() - delivery.arrived)
                self._handle(data=delivery.data, flow=delivery.flow, sender=delivery.sender, thread=thread)
            finally:
                self.inbox.done()

    def _process_alone(self, delivery: Delivery):
        """
        Processes a single data object on a thread of its own, for a module with a `worker_count` of 0.

        :param delivery: The data object.
        """
        self._await_started()
        if self.active:
            self._metrics.record_wait(time.monotonic() - delivery.arrived)
            self._handle(data=delivery.data, flow=delivery.flow, sender=delivery.sender)

    @property
    def current_sender(self) -> Optional[str]:
        """
        The id of the module which passed on the data object being processed, e.g. to tell apart the data of the
        modules linking to this one. Known on the thread processing it (in _run, also an async one), None elsewhere and
        for a data object no module passed on.
        """
        return _current_sender.get()

    @property
    def current_input_data(self) -> Optional[models.Data]:
        """
        The data object being processed, which `_dyn` takes the values of local variables (`${local.<key>}`) from. Each
        thread processing one (in _run, also an async one) has its own. On any other thread, e.g. one the module started
        itself, it is the last one the module took on.

        A module may set it, e.g. to resolve local variables against each of several data objects it creates in _run.
        """
        module, data = _current_input.get()
        return data if module is self else self._last_input_data

    @current_input_data.setter
    def current_input_data(self, data: Optional[models.Data]):
        self._last_input_data = data
        if _current_input.get()[0] is self:
            _current_input.set((self, data))

    def _replay(self) -> Optional[models.Data]:
        """
        A data object to process before the next one of the inbox, e.g. one an output module buffered before.

        :returns: The data object, or None.
        """
        return None

    def _handle(self, data: models.Data, flow: Optional[Flow], sender: Optional[str],
                thread: Optional[threading.Thread] = None):
        """
        Processes a data object with `_process` and passes on what it returns. Its flow and its sender are the current
        ones meanwhile, so whatever the module passes on carries the flow on.

        Errors are logged, so a single failing data object does not stop the thread.

        :param data: The data object.
        :param flow: The flow it belongs to.
        :param sender: The id of the module which passed it on.
        :param thread: The thread working off the inbox which processes it, if it is one.
        """
        if thread is not None:
            self._consumers[thread] = time.monotonic()
        flow_token = current_flow.set(flow)
        sender_token = _current_sender.set(sender)
        module_token = current_module.set(self)
        self._last_input_data = data
        input_token = _current_input.set((self, data))
        try:
            started = time.monotonic()
            result = self._process(data)
            self._metrics.record_processed(time.monotonic() - started)
            if result is not None:
                self._call_links(result)
        except Exception as e:
            self._metrics.record_error()
            self.logger.error("Something went wrong while executing {0} {1}: {2}"
                              .format(self.kind, describe_configuration(self.configuration), str(e)),
                              exc_info=config.EXC_INFO)
        finally:
            _current_input.reset(input_token)
            current_module.reset(module_token)
            _current_sender.reset(sender_token)
            current_flow.reset(flow_token)
            if thread is not None:
                self._consumers[thread] = None

    def _process(self, data: models.Data) -> Optional[models.Data]:
        """
        Processes a data object, on a thread of the module.

        :param data: The data object.
        :returns: What to pass on to the linked modules, or None for nothing.
        """
        raise NotImplementedError
