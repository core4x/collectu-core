"""
The pipeline a Core runs: its configuration, and the modules of it, which it creates, starts, stops and replaces.
"""
import os
import sys
import copy
import json
import time
import functools
import logging
import threading
import traceback
import dataclasses
from collections import defaultdict
from typing import Any, Optional

# Internal imports.
import config
import configuration_library
import configuration_validation
import data_layer
import models
import utils.logging
from changes import Changes
from metrics import metrics_registry
from modules.base.base import current_module, describe_module
from modules.base.card import Card
from modules.base.inputs.base import AbstractInputModule, AbstractTagModule, AbstractVariableModule
from modules.base.outputs.base import AbstractOutputModule
from modules.base.processors.base import AbstractProcessorModule
from utils.logging import describe_configuration, describe_errors

logger = logging.getLogger(config.APP_NAME.lower() + '.' + __name__)

KINDS: tuple[type, ...] = (AbstractOutputModule, AbstractProcessorModule, AbstractInputModule, AbstractTagModule,
                           AbstractVariableModule)
"""
The kinds of modules, in the order they are created: a module exists before the modules sending data to it, and an
input module before its tag and variable modules, which are created with its instance.
"""

LEAK_GRACE: float = 0.5
"""
Seconds the threads of a stopped module are given to end once its stop routine returned, before they are reported as
leaked: one woken by the stop (a start routine waiting to retry, an inbox worker) may not have run yet.
"""


def _changes_the_pipeline(method):
    """
    Runs a method changing the pipeline under the lock of the pipeline, and refuses it to a module which was stopped
    (see `Pipeline._refuse_stopped_caller`) - which is what a refused call returns.

    :param method: The method.
    :returns: The method, locked.
    """
    @functools.wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            refusal = self._refuse_stopped_caller()
            if refusal is not None:
                return refusal
            return method(self, *args, **kwargs)
    return locked


def declares_dashboard(configuration) -> bool:
    """
    Whether a module declares the dashboard its card is on - the parameter `dashboard`.

    :param configuration: The configuration of the module.
    :returns: True if it does. False for a configuration which is not a dataclass.
    """
    try:
        return any(field.name == "dashboard" for field in dataclasses.fields(configuration))
    except TypeError:
        return False


class Pipeline:
    """
    The pipeline a Core runs.

    It takes on a configuration only once it is valid as a whole (see `configuration_validation.validate`), and then
    creates the modules of it which are not running yet. Every module it creates knows it as `module.pipeline`.

    **Every change is made under one lock** (`_lock`). The pipeline is changed by the api, by the tasks of the hub, each
    on a thread of its own, and by modules adding and removing modules: two of them at once would each create, stop and
    forget modules the other does not know about - leaving modules running that the pipeline no longer stops. Reading
    `modules` takes no lock, since it is done for every data object: the dict is only ever changed as a whole entry at
    a time, and whoever iterates over it does so over a copy.
    """

    def __init__(self, library: Optional[configuration_library.ConfigurationLibrary] = None):
        """
        An empty pipeline, which runs nothing until it is given a configuration.

        :param library: Where every configuration it takes on is kept as an autosave. None keeps none.
        """
        self.library = library
        """Where every configuration the pipeline takes on is kept as an autosave."""
        self.modules: dict[str, Any] = {}
        """The running modules, with their id as key, in the order they were created."""
        self.buffer: Optional[Any] = None
        """The buffer module of the configuration, if it has one."""
        self.version: int = 0
        """Counts the changes of the configuration, so a reader can tell whether it changed since it last looked."""
        self.changes: Changes = Changes()
        """Counts the changes of its modules and their configuration, and wakes whoever waits for the next one."""
        self.data_changes: Changes = Changes()
        """Counts the data objects its modules passed on - their `last_data` - and wakes whoever waits for the next."""
        self._configuration: list[models.Module] = []
        """The deserialized configuration (with defaults)."""
        self._configuration_dict: list[dict] = []
        """The configuration as dictionary (without defaults)."""
        self._lock = threading.RLock()
        """
        Held by every method changing the pipeline, for as long as it takes - stopping waits for the stop routines, at
        most config.STOP_TIMEOUT. Reentrant, since these methods call each other (`load` calls `restart`, which calls
        `stop`).
        """

    def _refuse_stopped_caller(self) -> Optional[dict[str, list[str]]]:
        """
        Refuses a change asked for by a module which was stopped (see `modules.base.base.current_module`).

        A module changing the pipeline - one adding and removing modules - may have to wait for the lock while the
        pipeline is being stopped. Once it gets it, it no longer belongs to the pipeline it was asked to change: adding
        modules would start the whole stopped configuration again.

        :returns: The error to return, or None if the change may be made.
        """
        caller = current_module.get()
        if caller is None:
            return None
        module_id = caller.configuration.id
        if caller.active and self.modules.get(module_id) is caller:
            return None
        logger.warning("Module {0} was stopped, so it can no longer change the pipeline."
                       .format(describe_configuration(caller.configuration)))
        return {module_id: ["The module was stopped, so it can no longer change the pipeline."]}

    @property
    def configuration(self) -> list[Any]:
        """
        The configuration: the configuration dataclass of each module, with its defaults.
        """
        return self._configuration

    @property
    def configuration_dict(self) -> list[dict]:
        """
        The configuration as a list of dicts, as it was given: the defaults of a module are not in it.
        """
        return self._configuration_dict

    def _take_on(self, configuration: list[Any], configuration_dict: list[dict]):
        """
        Take on a validated configuration, without starting or stopping anything.

        :param configuration: The configuration dataclass of each module.
        :param configuration_dict: The same configuration as list of dicts.
        """
        self._configuration = configuration
        self._configuration_dict = configuration_dict
        self.version += 1
        self.changes.changed()

    def _autosave(self, configuration_dict: list[dict], description: str = "autosave"):
        """
        Keep a copy of a configuration in the library, if the pipeline has one.

        :param configuration_dict: The configuration as list of dicts.
        :param description: What the autosave is of.
        """
        if self.library is not None:
            self.library.autosave(copy.deepcopy(configuration_dict), description)

    def cards(self) -> list[Card]:
        """
        The cards on the dashboards: those of the running modules. The own card of a module is among them from the
        moment the module is created, so the dashboard holds its place before it shows anything.

        :returns: The cards, in the order their modules were created.
        """
        return [card for module in self.modules.copy().values() for card in module.cards.copy().values()]

    def card(self, card_id: str) -> Optional[Card]:
        """
        A card on a dashboard.

        :param card_id: The id of the card.
        :returns: The card. None if no running module has it.
        """
        # The own card of a module has the id of the module: the one read for every frame of a camera.
        module = self.modules.get(card_id)
        if module is not None and card_id in module.cards:
            return module.cards[card_id]
        return next((card for card in self.cards() if card.id == card_id), None)

    def dashboard_card_ids(self) -> set[str]:
        """
        The running modules which show a card of their own on a dashboard - the ones a user can place.

        A module showing a card declares the dashboard it is on: `dashboard` is the one parameter every one of them has
        - a chart, a button, a switch and an input mask alike. That is what decides it, not the name of the module, so a
        custom module showing a card is placed as the others are. A module whose class declares a `card` counts as
        well, if it declares no dashboard.

        **An input mask declares no `card`, and must not.** The modules declaring one are what the dashboard stream
        sends, and every Core names each of them as a card waiting for its first data. An input mask never sends any -
        it is read by `GET /user_input` - so a user input module declaring a card would leave a card waiting forever
        beside its mask, on every Core it runs on.

        :returns: Their ids.
        """
        return {module_id for module_id, module in self.modules.copy().items()
                if module.own_card is not None or declares_dashboard(module.configuration)}

    def module_states(self) -> list[dict[str, Any]]:
        """
        The state of each module of the current configuration.

        :returns: For each module its id, module_name, version, state and start_error. The state is 'running',
                  'retrying' (its last start attempt failed - start_error says why - and it is tried again)
                  or 'stopped'.
        """
        states = []
        for module_config in self._configuration:
            module = self.modules.get(module_config.id)
            start_error = getattr(module, "start_error", None)
            if module is None or not getattr(module, "active", False):
                state = "stopped"
            elif start_error is not None:
                state = "retrying"
            else:
                state = "running"
            states.append({"id": module_config.id,
                           "module_name": module_config.module_name,
                           "version": module_config.version,
                           "state": state,
                           "start_error": start_error})
        return states

    def load_file(self, filename: str | None = None) -> dict[str, list[str]]:
        """
        Load a configuration file of the configuration directory and start it (see `load`).

        :param filename: The filename (including file extension). If none is given, the one the environment
            variable 'CONFIG' names (default: configuration.yml).

        :returns: A dict of error messages with the module id (if it exists, otherwise '-') as key.
        """
        filename = filename or os.environ.get('CONFIG', 'configuration.yml')
        try:
            content = configuration_library.read_file(filename)
        except Exception as e:
            return {"-": ["Failed to load configuration file '{0}': {1}".format(filename, str(e))]}
        logger.info(f'Loading configuration from {filename}.')
        return self.load(content)

    def auto_start(self):
        """
        Start the configuration file named in the settings (see `load_file`), if AUTO_START is enabled - as the app
        does once it has started.
        """
        if not bool(int(os.environ.get('AUTO_START', '1'))):
            return
        filename = os.environ.get('CONFIG', 'configuration.yml')
        errors = self.load_file(filename)
        if errors:
            try:
                # Read again, since a refused configuration is not kept: only for the names of its modules.
                configuration = configuration_validation.parse_configuration(configuration_library.read_file(filename))
            except Exception:
                # Reading it is what failed, which the errors say.
                configuration = []
            logger.critical("Could not load and start the configuration. "
                            "Please fix the configuration file and reload it.")
            logger.critical("The following errors occurred while trying to "
                            "deserialize the configuration:\n" + describe_errors(errors, configuration))

    @_changes_the_pipeline
    def load(self, content: str) -> dict[str, list[str]]:
        """
        Replace the running configuration with the given one: every module is stopped, and the modules of the given
        configuration are started. Nothing is stopped if it is not valid.

        :param content: The content of the configuration as yaml or json.

        :returns: A dict of error messages with the module id (if it exists, otherwise '-') as key.
        """
        try:
            configuration, configuration_dict, errors = configuration_validation.validate(content)
            if not errors:
                self._take_on(configuration, configuration_dict)
                self.restart()
                self._autosave(configuration_dict)
                logger.info("Successfully set new configuration.")
        except Exception as e:
            errors = {"-": ["Failed to process configuration stream: {0}".format(str(e))]}
        return errors

    def save_file(self, filename: str | None = None) -> tuple[bool, str]:
        """
        Save the running configuration as a file of the configuration directory (see `configuration_library.save_file`).

        :param filename: The filename. If none is given, the one the environment variable 'CONFIG' names.

        :returns: A boolean indicating if the saving process was successful and an additional message.
        """
        return configuration_library.save_file(json.dumps(self._configuration_dict), filename)

    def _running(self, kind: type) -> dict[str, Any]:
        """
        The running modules of a kind.

        :param kind: One of KINDS.

        :returns: The modules, with their id as key.
        """
        return {module_id: module for module_id, module in self.modules.copy().items() if isinstance(module, kind)}

    def _start(self):
        """
        Create and start every module of the configuration which is not running: the buffer first, then by kind (see
        KINDS), and within a kind by descending start priority. A module is created on the calling thread, and its
        start routine runs on a thread of its own (see `_start_module`), so this returns before the modules are ready.
        """
        logger.info("Starting configuration start routine...")
        for module_config in self._creation_order():
            self._create_module(module_config)
        logger.info("Finished configuration start routine ({0} module(s) running).".format(len(self.modules)))

    def _creation_order(self) -> list[Any]:
        """
        The modules of the configuration in the order they are created (see `_start`). A module whose class is
        neither of KINDS - or not installed - is left out, which is logged: it would show as stopped, without a word why.

        :returns: Their configurations.
        """
        ranked = []
        for module_config in self._configuration:
            module_class = data_layer.registered_modules.get(module_config.module_name)
            kind = next((index for index, kind in enumerate(KINDS)
                         if isinstance(module_class, type) and issubclass(module_class, kind)), None)
            if kind is not None:
                ranked.append(((not getattr(module_config, "is_buffer", False), kind, -module_config.start_priority),
                               module_config))
            elif module_config.id not in self.modules:
                logger.error("Could not start module {0}: {1}"
                             .format(describe_configuration(module_config),
                                     "it is not installed." if module_class is None else
                                     "it is neither an input, variable, tag, processor nor output module."))
        return [module_config for _, module_config in sorted(ranked, key=lambda item: item[0])]

    @_changes_the_pipeline
    def restart(self):
        """
        Stop every module and start the configuration again. The metrics are reset.
        """
        self.stop()
        metrics_registry.reset()
        self._start()

    @_changes_the_pipeline
    def start_module(self, module_id: str = None, module_config: dict = None) -> dict[str, list[str]]:
        """
        Start a module. Behavior depends on what is provided:

        - Only module_id: The module must already exist and will be restarted with its current config.
        - Only module_config: The id is extracted from module_config. If the module exists, it is
          updated with the new config and restarted. Otherwise, it is freshly started.
        - Both module_id and module_config: The module_id takes precedence as the identifier.
          If the module exists, it is updated with the new config and restarted.
          Otherwise, it is freshly started.

        An existing input module started with a new config is replaced by a new instance, and so are its tag and
        variable modules, since they hold the instance of their input module (see `_replace_modules`).

        :param module_id: The id of the module to start.
        :param module_config: The module configuration as a dict.
        :returns: A dict of error messages with the module id (if it exists, otherwise '-') as key.
        """
        try:
            if module_id is None and module_config is None:
                return {"-": ["Either module_id or module_config must be provided."]}

            if module_id is None:
                # Derive module_id from module_config.
                module_id = module_config.get("id")
                if module_id is None:
                    return {"-": ["module_config must contain an 'id' field."]}
            elif module_config is not None:
                # Ensure the id in the config is consistent with the given module_id - in a copy, since the dict is
                # the caller's.
                module_config = dict(module_config, id=module_id)

            if module_id in self.modules:
                module = self.modules[module_id]

                if module_config is not None:
                    # Validate the new module config in the context of the full configuration, in the place of the old
                    # entry for this module_id - so the module keeps its place in the configuration and its file.
                    candidate_dict = [module_config if m.get("id") == module_id else m
                                      for m in self._configuration_dict]
                    if not any(m.get("id") == module_id for m in self._configuration_dict):
                        candidate_dict.append(module_config)
                else:
                    # No new config — reuse the existing config dict as-is.
                    candidate_dict = self._configuration_dict

                configuration, configuration_dict, errors = configuration_validation.validate(
                    json.dumps(candidate_dict, default=lambda o: o.__dict__))
                if errors:
                    return errors

                if module_config is not None:
                    # The running instance is replaced by one with the new configuration. If it is an input module,
                    # its tag and variable modules hold the old instance, so they are replaced along with it.
                    self._replace_modules(configuration, configuration_dict, {module_id})
                else:
                    # Stop the running instance and wait for it to finish.
                    t = threading.Thread(target=self._stop_module, args=(module,), daemon=True,
                                         name="Stop_{0}".format(module_id))
                    t.start()
                    # Bounded, so a module whose stop routine never returns can not block this call,
                    # and with it the request which triggered it, forever.
                    t.join(timeout=config.STOP_TIMEOUT)
                    if t.is_alive():
                        logger.error("The stop routine of module {0} did not return within {1} s."
                                     .format(describe_configuration(module.configuration), config.STOP_TIMEOUT))
                        self._report_leaked_threads(module_ids=[module_id], timeout=config.STOP_TIMEOUT)

                    # The configuration is unchanged, so it is not taken on again: its version - which tells the hub
                    # to fetch it anew - stays as it is, also if the restart is refused below.

                    # No new config — restart the existing instance by re-activating it.
                    # The previous start loop runs against this very instance and leaves it only
                    # because active is false. Re-activating while it is still running - a module
                    # sleeping off a long interval, or one blocked in a call that does not return -
                    # would give the module two loops instead of one, so it is refused instead.
                    # A start routine woken by the stop - one waiting to retry - is given a moment to end.
                    starting = [(thread.name, thread) for thread in self._alive_module_threads([module_id])
                                if thread.name.startswith("Start_")]
                    self._join(starting, timeout=LEAK_GRACE)
                    running = [name for name, thread in starting if thread.is_alive()]
                    if running:
                        logger.error("Could not restart module {0}: its previous start routine "
                                     "is still running ({1}). Restarting now would run the module twice. "
                                     "Please try again once it has ended."
                                     .format(describe_configuration(module.configuration), ", ".join(running)))
                        self._report_leaked_threads(module_ids=[module_id], timeout=config.STOP_TIMEOUT)
                        return {module_id: ["The previous start routine of the module is still running. "
                                            "Please try again."]}
                    module.active = True
                    t = threading.Thread(target=self._start_module, args=(module,), daemon=True,
                                         name="Start_{0}".format(module_id))
                    t.start()
                    # The state of the module changed, which whoever watches the modules is told.
                    self.changes.changed()

            else:
                # Module does not exist yet — module_config is required.
                if module_config is None:
                    return {module_id: ["Module '{0}' does not exist. Please provide a module_config to start it."
                                        .format(module_id)]}
                logger.info("Module {0} does not exist yet. Starting fresh."
                            .format(describe_configuration(module_config)))
                errors = self.add_modules(
                    content=json.dumps([module_config], default=lambda o: o.__dict__))
                if errors:
                    return errors

            logger.info("Successfully started module {0}.".format(describe_module(module_id, self)))
            return {}

        except Exception as e:
            logger.error("Unexpected error while trying to start module {0}: {1}"
                         .format(describe_module(module_id, self), str(e)),
                         exc_info=config.EXC_INFO)
            return {module_id or "-": ["Unexpected error while trying to start module: {0}".format(str(e))]}

    @_changes_the_pipeline
    def stop_module(self, module_id: str) -> dict[str, list[str]]:
        """
        Stop a running module by its id without removing it from the configuration.
        The module can be restarted later with start_module(module_id=...).
        If the module does not exist, a warning is logged and an empty dict is returned.

        :param module_id: The id of the module to stop.
        :returns: A dict of error messages with the module id (if it exists, otherwise '-') as key.
        """
        try:
            if module_id not in self.modules:
                logger.warning("Could not stop module {0}: module does not exist."
                               .format(describe_module(module_id, self)))
                return {}

            module = self.modules[module_id]
            logger.debug("Trying to stop module {0}.".format(describe_configuration(module.configuration)))
            t = threading.Thread(target=self._stop_module,
                                 args=(module,),
                                 daemon=True,
                                 name="Stop_{0}".format(module_id))
            t.start()
            t.join(timeout=config.STOP_TIMEOUT)
            if t.is_alive():
                logger.error("Could not stop module {0}.".format(describe_configuration(module.configuration)))
                self._report_leaked_threads(module_ids=[module_id], timeout=config.STOP_TIMEOUT)
                return {module_id: ["Could not stop module within time."]}
            else:
                logger.info("Successfully stopped module {0}.".format(describe_configuration(module.configuration)))
                # The stop routine returned, but the start loop of the module may still be running.
                self._report_leaked_threads(module_ids=[module_id], timeout=config.STOP_TIMEOUT)
            return {}
        except Exception as e:
            logger.error("Unexpected error while trying to stop module {0}: {1}"
                         .format(describe_module(module_id, self), str(e)),
                         exc_info=config.EXC_INFO)
            return {module_id: ["Unexpected error while trying to stop module: {0}".format(str(e))]}

    @staticmethod
    def _stop_module(module):
        """
        Calls the stop method of a given module instance, supporting both synchronous
        and asynchronous stop implementations.

        The module works off its inbox first, for a share of config.STOP_TIMEOUT at most, so the data objects passed
        to it already are not lost. Then active is set to False before calling stop so the module's internal loops exit
        cleanly regardless of how stop is implemented. Should be called in a separate thread, as it blocks until stop
        completes.

        :param module: The module to stop.
        """
        try:
            logger.debug("Trying to stop module {0}.".format(describe_configuration(module.configuration)))
            module.work_off_inbox()
            module.active = False
            # The module is no longer ready to process data - its stop routine releases
            # exactly the resources the readiness flag stands for.
            module.started.clear()
            # Always synchronous, see AbstractModule.__init_subclass__ - an async stop method
            # is awaited on the event loop of the module, which its start and _run use as well.
            module.stop()
        except Exception as e:
            logger.error("Could not stop module {0}: {1}"
                         .format(describe_configuration(module.configuration), str(e)), exc_info=config.EXC_INFO)

    @staticmethod
    def _spawn_stop_threads(modules: dict[str, Any]) -> list[tuple[str, threading.Thread]]:
        """
        Start one daemon thread per given module, each calling the stop routine of the module.

        The threads are named 'Stop_<module id>', so a thread which outlives the stop routine
        can be traced back to the module it belongs to. See _report_leaked_threads.

        :param modules: The modules to stop, with the module id as key.
        :returns: A list of tuples, each with the module id and the started thread.
        """
        sorted_modules = dict(sorted(modules.items(), key=lambda item: item[1].configuration.start_priority))
        threads = [(module_id, threading.Thread(target=Pipeline._stop_module,
                                                args=(module,),
                                                daemon=True,
                                                name="Stop_{0}".format(module_id)))
                   for module_id, module in sorted_modules.items()]
        for _, t in threads:
            t.start()
        return threads

    @staticmethod
    def _join(threads: list[tuple[str, threading.Thread]], timeout: float):
        """
        Wait until the given threads ended, at most for the given time in all.

        :param threads: The threads, each with the id of its module (see `_spawn_stop_threads`).
        :param timeout: The seconds to wait at most.
        """
        deadline = time.monotonic() + timeout
        for _, thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    @staticmethod
    def _alive_module_threads(module_ids: list[str]) -> list[threading.Thread]:
        """
        Collect all running threads which belong to one of the given modules.

        Threads are matched by the naming convention used when they are created: 'Start_<id>', 'Stop_<id>' and
        'Inbox_<id>' for the threads working off the inbox of a module. They end with the id, so they are compared as
        a whole - as a prefix, 'Start_sensor_1' would also match 'Start_sensor_10', a thread of another module.

        :param module_ids: The ids of the modules whose threads are searched.
        :returns: The threads which are still alive.
        """
        if not module_ids:
            return []
        names = {name.format(module_id) for module_id in module_ids
                 for name in ("Start_{0}", "Stop_{0}", "Inbox_{0}")}
        return [thread for thread in threading.enumerate() if (thread.name or "") in names]

    def _report_leaked_threads(self, module_ids: list[str], timeout: float) -> list[str]:
        """
        Log every thread which still belongs to one of the given modules after they were stopped.

        Python can not kill a thread. A module which ignores self.active, or which is blocked in
        a call that never returns, therefore keeps its thread alive for as long as the process
        runs. All threads of the app are daemon threads, so they can never block a shutdown, and
        _call_links drops everything a leaked thread produces, so it can not feed data into a
        configuration it no longer belongs to. What is left to do is to say precisely which thread
        refused to end and where it is stuck, which is the information needed to fix the module.

        The stack of a leaked thread is only logged if config.EXC_INFO is set, following the same
        convention as the traceback of an exception.

        A thread is given LEAK_GRACE seconds to end first.

        :param module_ids: The ids of the modules which were asked to stop.
        :param timeout: The exceeded stop timeout in seconds, used for the log message.
        :returns: The names of the threads which are still alive.
        """
        # The calling thread may be one of them - a module which stops or removes itself - and can not wait for itself.
        current = threading.current_thread()
        self._join([(thread.name, thread) for thread in self._alive_module_threads(module_ids)
                    if thread is not current], timeout=LEAK_GRACE)
        threads = [thread for thread in self._alive_module_threads(module_ids) if thread is not current]
        if not threads:
            return []

        # A private but long-stable interface. It is the only way to see where a foreign thread
        # currently is, and a stop routine must never fail because of a diagnostic message.
        try:
            frames = sys._current_frames()
        except Exception:
            frames = {}

        leaked = []
        for thread in threads:
            name = thread.name or ""
            leaked.append(name)
            location = ""
            if config.EXC_INFO:
                frame = frames.get(thread.ident)
                if frame is not None:
                    location = " It is currently at:\n{0}".format("".join(traceback.format_stack(frame)).rstrip())
            logger.warning("Thread '{0}' of module {1} did not end within {2} s and is leaked. It can not be killed "
                           "and keeps holding whatever it is blocked on until the app is restarted.{3}"
                           .format(name, describe_module(name.split("_", 1)[1], self), timeout, location))

        if leaked and not config.EXC_INFO:
            logger.warning("Set the environment variable EXC_INFO to true to log where the leaked thread(s) "
                           "are currently blocked.")
        return leaked

    @_changes_the_pipeline
    def stop(self):
        """
        Stop every module and forget them. The configuration is kept, so `restart` starts it again.
        """
        try:
            logger.info("Starting configuration stop routine...")
            module_ids = list(self.modules.keys())

            # The variable modules first. They normally use the connection of their input module - a subscription, say
            # - which their stop routine still needs to end it, so their input modules are only stopped once they
            # were: as soon as their stop routines returned, at most config.STOP_TIMEOUT later.
            var_threads = self._spawn_stop_threads(self._running(AbstractVariableModule))
            self._join(var_threads, timeout=config.STOP_TIMEOUT)
            tag_threads = self._spawn_stop_threads(self._running(AbstractTagModule))
            in_threads = self._spawn_stop_threads(self._running(AbstractInputModule))
            pro_threads = self._spawn_stop_threads(self._running(AbstractProcessorModule))
            out_threads = self._spawn_stop_threads(self._running(AbstractOutputModule))

            stop_threads = var_threads + tag_threads + in_threads + pro_threads + out_threads
            self._join(stop_threads, timeout=config.STOP_TIMEOUT)

            unstopped = [module_id for module_id, t in stop_threads if t.is_alive()]
            if unstopped:
                logger.error("The stop routine of {0} of {1} module(s) did not return within {2} s: {3}."
                             .format(len(unstopped), len(stop_threads), config.STOP_TIMEOUT,
                                     ", ".join(describe_module(module_id, self) for module_id in unstopped)))

            # Report every thread which is still running, not just the ones whose stop routine hung.
            # A module whose stop returned cleanly can still have left its start loop behind.
            self._report_leaked_threads(module_ids=module_ids, timeout=config.STOP_TIMEOUT)

            logger.info("Successfully finished configuration stop routine (stopped {0} of {1} module(s))."
                        .format(len(stop_threads) - len(unstopped), len(module_ids)))
        except Exception as e:
            logger.critical("Something unexpected went wrong while trying to stop modules: {0}"
                            .format(str(e)), exc_info=config.EXC_INFO)
        finally:
            utils.logging.forget(*self.modules)
            self.buffer = None
            self.modules = {}
            self.changes.changed()

    @_changes_the_pipeline
    def update(self, content: str) -> dict[str, list[str]]:
        """
        Update the current configuration. Removed modules are stopped, new ones are started and changed ones are
        restarted with their new configuration. Unchanged modules keep running.

        The new configuration is validated as a whole, once, before anything is stopped or started. Removing the
        changed modules and adding their new versions, each validated on its own, would refuse every changed module
        an unchanged one links to: the removal, since the link would point nowhere, and the addition, since the id
        would still be taken.

        The tag and variable modules of a changed input module are restarted as well, see _replace_modules.

        :param content: A string with module descriptions (json or yaml).
        :returns: A dict of error messages with the module id (if it exists, otherwise '-') as key.
        """
        configuration, configuration_dict, errors = configuration_validation.validate(content)
        if errors:
            return errors
        try:
            current = {module.get("id"): module for module in self._configuration_dict}
            updated = {module.get("id"): module for module in configuration_dict}
            # Removed and changed modules.
            stopped = self._replace_modules(configuration, configuration_dict,
                                            {module_id for module_id, module in current.items()
                                             if updated.get(module_id) != module})

            def describe(module_ids: set[str], entries: dict[str, dict]) -> str:
                return ", ".join(describe_configuration(entries[module_id]) for module_id in sorted(module_ids)) or "-"

            logger.info("Successfully updated the configuration (removed: {0}, restarted: {1}, added: {2})."
                        .format(describe(set(current) - set(updated), current),
                                describe(stopped & set(current) & set(updated), updated),
                                describe(set(updated) - set(current), updated)))
            return {}
        except Exception as e:
            logger.error("Unexpected error while trying to update the configuration: {0}".format(str(e)),
                         exc_info=config.EXC_INFO)
            return {"-": ["Could not update the configuration: {0}".format(str(e))]}

    def _replace_modules(self, configuration: list[Any], configuration_dict: list[dict],
                         module_ids: set[str]) -> set[str]:
        """
        Stop the given modules, take on the given configuration and start every module of it which is not running -
        the given ones among them, with their configuration in it, unless it no longer contains them.

        A tag or variable module is created with the instance of its input module and keeps it. The ones of a given
        input module are therefore replaced along with it, even if their own configuration did not change. They are
        started from their configuration, like every other replaced module - also if they were stopped with
        stop_module before.

        A replaced module is started again under the same id, so the stop routines are waited for first. At most
        config.STOP_TIMEOUT seconds, so a module whose stop routine never returns can not block the call forever.

        :param configuration: The validated configuration to take on.
        :param configuration_dict: The same configuration as list of dicts.
        :param module_ids: The ids of the modules to stop.
        :returns: The ids of the stopped modules: the given ones and the tag and variable modules of them.
        """
        module_ids = set(module_ids)
        module_ids |= {module.id for module in configuration if getattr(module, "input_module", None) in module_ids}

        modules = {module_id: module for module_id, module in self.modules.items()
                   if module_id in module_ids}
        stop_threads = self._spawn_stop_threads(modules)
        self._join(stop_threads, timeout=config.STOP_TIMEOUT)
        unstopped = [module_id for module_id, thread in stop_threads if thread.is_alive()]
        if unstopped:
            logger.error("The stop routine of {0} of {1} module(s) did not return within {2} s: {3}."
                         .format(len(unstopped), len(stop_threads), config.STOP_TIMEOUT,
                                     ", ".join(describe_module(module_id, self) for module_id in unstopped)))
            self._report_leaked_threads(module_ids=unstopped, timeout=config.STOP_TIMEOUT)
        for module_id in modules:
            self._forget_module(module_id)

        self._take_on(configuration, configuration_dict)
        # Creates the modules in the order of their types, so an input module exists before its tag and variable
        # modules are created with its instance.
        self._start()
        return module_ids

    def _forget_module(self, module_id: str):
        """
        Take a module out of the pipeline: the module - and with it its cards on the dashboards - its last log, and
        the buffer if it is the buffer. The module has to be stopped by the caller.

        :param module_id: The id of the module.
        """
        module = self.modules.pop(module_id, None)
        if module is None:
            return
        self.changes.changed()
        utils.logging.forget(module_id)
        if module is self.buffer:
            self.buffer = None

    @_changes_the_pipeline
    def add_modules(self, content: str) -> dict[str, list[str]]:
        """
        Start the execution of defined modules.

        :param content: A string with module descriptions (a valid json or yaml string).
        :returns: A dict of error messages with the module id (if it exists, otherwise '-') as key.
        """
        try:
            configuration_dict = configuration_validation.parse_configuration(content)

            configuration_dict = self._configuration_dict + configuration_dict
            configuration, configuration_dict, errors = configuration_validation.validate(
                json.dumps(configuration_dict, default=lambda o: o.__dict__))
            if not errors:
                self._take_on(configuration, configuration_dict)
                self._start()
            return errors
        except Exception as e:
            return {"-": ["Could not add modules to configuration: {0}".format(str(e))]}

    @_changes_the_pipeline
    def remove_modules(self, module_ids: list[str]) -> dict[str, list[str]]:
        """
        Stop the execution of defined modules.

        :param module_ids: A list of modules ids.
        :returns: A dict of error messages with the module id (if it exists, otherwise '-') as key.
        """
        configuration_dict = self._configuration_dict
        # If a given module id does not exist, it is ignored.
        configuration_dict = [module for module in configuration_dict if module.get("id") not in module_ids]
        configuration, configuration_dict, errors = configuration_validation.validate(
            json.dumps(configuration_dict, default=lambda o: o.__dict__))
        if not errors:
            for module_id in module_ids:
                if module_id in self.modules:
                    threading.Thread(target=self._stop_module, args=(self.modules[module_id],),
                                     daemon=True, name="Stop_{0}".format(module_id)).start()
                    self._forget_module(module_id)
            self._take_on(configuration, configuration_dict)
        return errors

    @_changes_the_pipeline
    def update_dashboard_layout(self, cards: list[dict[str, Any]]) -> dict[str, list[str]]:
        """
        Move and resize the cards of running modules on their dashboards, and save the running configuration as the
        startup configuration.

        Each card names its module by `id` and gives the parameters of DASHBOARD_LAYOUT_PARAMETERS to set. A parameter
        left out keeps its value. A position of None removes it, and the card is placed by its start priority again.

        **No module is restarted.** Where a card is and how large it is changes nothing the module does - a restart
        would only lose what it holds, the history of a chat or the points of a chart. So the configurations of the
        running modules are changed in place. The dashboard stream reads them every round, so every open dashboard
        follows by itself.

        All or nothing: every card is checked before anything changes, the file is written next, and the running
        configuration is changed only once it was - so the running pipeline and the file never disagree about it.

        :param cards: The cards: `id` and the parameters to set.
        :returns: A dict of error messages with the module id (if it exists, otherwise '-') as key.
        """
        DASHBOARD_LAYOUT_PARAMETERS: tuple[str, ...] = ("dashboard_column", "dashboard_row", "width", "height")
        """
        The parameters placing the card of a module on its dashboard, which `update_dashboard_layout` sets.

        They are the module's own, as the dashboard it belongs to is: a module showing a card declares them. A module
        declaring no position, or no height, has its card placed by its start priority, and `update_dashboard_layout`
        refuses to set what it does not declare.
        """
        HALF_STEP_PARAMETERS: tuple[str, ...] = ("dashboard_column", "width")
        """
        The parameters across a dashboard, which are twelfths of its width in half steps: a half column is about as
        wide as a row is high on a screen of full HD, and the columns stay a part of the width, so a dashboard fits
        every screen without scrolling sideways. A module of its own may still take whole columns only.
        """
        errors: defaultdict[str, list[str]] = defaultdict(list)
        if not cards:
            return {"-": ["No cards were given."]}

        card_ids = self.dashboard_card_ids()
        candidate_dict = copy.deepcopy(self._configuration_dict)
        entries = {entry.get("id"): entry for entry in candidate_dict}
        changed: dict[str, dict[str, Any]] = {}

        for card in cards:
            module_id = card.get("id")
            if not module_id or module_id not in entries or module_id not in self.modules:
                errors[module_id or "-"].append("There is no running module with the id '{0}'.".format(module_id))
                continue
            if module_id in changed:
                errors[module_id].append("The card is given more than once.")
                continue
            if module_id not in card_ids:
                errors[module_id].append("The module does not show a card on a dashboard.")
                continue

            # The parameters the module declares, which is what decides whether it has a height.
            declared = {field.name for field in dataclasses.fields(self.modules[module_id].configuration)}
            entry = entries[module_id]
            values = {key: value for key, value in card.items() if key != "id"}
            for key, value in values.items():
                if key not in DASHBOARD_LAYOUT_PARAMETERS:
                    errors[module_id].append("'{0}' does not place a card on a dashboard.".format(key))
                elif key not in declared:
                    errors[module_id].append("The module does not declare '{0}'. A newer version of it may: update "
                                             "the module to place or resize its card.".format(key))
                elif value is None and key in ("dashboard_column", "dashboard_row"):
                    entry.pop(key, None)
                elif key in HALF_STEP_PARAMETERS:
                    # Not isinstance: a bool is an int as well.
                    if type(value) not in (int, float) or not float(value * 2).is_integer():
                        errors[module_id].append("'{0}' has to be a number in half steps, e.g. 6 or 6.5, but was "
                                                 "'{1}'.".format(key, value))
                    else:
                        # A whole number is written as one, as the configuration of a module has it.
                        entry[key] = int(value) if float(value).is_integer() else float(value)
                elif type(value) is not int:
                    errors[module_id].append("'{0}' has to be a whole number, but was '{1}'.".format(key, value))
                else:
                    entry[key] = value
            changed[module_id] = values

        if errors:
            return dict(errors.items())

        # The values themselves are checked by the module, as it checks every configuration: a height above the
        # module's maximum is refused as it would be in the editor.
        configuration, configuration_dict, validation_errors = configuration_validation.validate(
            json.dumps(candidate_dict))
        for module_id, error_list in validation_errors.items():
            errors[module_id].extend(error_list)
        validated = {module.id: module for module in configuration}

        for module_id in changed:
            module = validated.get(module_id)
            if module is None:
                continue
            column, row = getattr(module, "dashboard_column", None), getattr(module, "dashboard_row", None)
            if (column is None) != (row is None):
                errors[module_id].append("A card is placed by both dashboard_column and dashboard_row, or by neither.")
            width = getattr(module, "width", None)
            if column is not None and type(width) in (int, float) and column + width > 12:
                errors[module_id].append("The card does not fit on the dashboard: it starts in column {0} and is {1} "
                                         "wide, but there are {2} columns.".format(column, width, 12))
        if errors:
            return dict(errors.items())

        success, message = configuration_library.save_file(json.dumps(configuration_dict))
        if not success:
            return {"-": [message]}

        for module_id in changed:
            module = validated[module_id]
            live = [self.modules[module_id].configuration]
            live += [running for running in self._configuration if running.id == module_id and running is not live[0]]
            for running in live:
                for key in DASHBOARD_LAYOUT_PARAMETERS:
                    if hasattr(module, key):
                        setattr(running, key, getattr(module, key))
        self._take_on(self._configuration, configuration_dict)
        self._autosave(configuration_dict, "autosave (dashboard layout)")
        logger.info("Updated the dashboard layout of {0} module(s).".format(len(changed)))
        return {}

    @staticmethod
    def _check_if_deprecated(module) -> bool:
        """
        Checks if the given module is deprecated. If it is, a warning message is logged.

        :param module: The module to be checked.
        :returns: True, if the module is deprecated, else false.
        """
        if getattr(module, "deprecated", False):
            logger.warning("The module '{0}' is deprecated. Please check if a newer module version is available."
                           .format(str(".".join([module.__module__, module.__name__])).replace("modules.", "")))
            return True
        return False

    @staticmethod
    def _start_module(module):
        """
        Calls the start method of a given module instance, supporting both synchronous
        and asynchronous start implementations.

        Retries on failure using config.RETRY_INTERVAL until the module is no longer
        active. If start completes without raising an exception, the loop exits — the
        module is expected to handle its own internal error recovery after that point.
        An exception raised after the module was stopped is the consequence of stopping
        it (e.g. its connection was closed), so it is neither logged as an error nor retried.
        Should be called in a separate thread, as it blocks for the lifetime of the
        module's start method.

        Tag and variable modules are not started before the input module they belong to
        reported that it is ready, since they normally use one of its resources.

        Whatever the start method does to the pipeline, it does as this module (see `_refuse_stopped_caller`).

        :param module: The module to start.
        """
        token = current_module.set(module)
        try:
            Pipeline._start_routine(module)
        finally:
            current_module.reset(token)

    @staticmethod
    def _start_routine(module):
        """
        The start routine of a module, see `_start_module`.

        :param module: The module to start.
        """
        retries: int = 0
        # An instance can be restarted in place, so a readiness reported by a previous run
        # has to be dropped before the start method is called again.
        module.started.clear()
        # Wait for the input module this module depends on (if any) to be ready.
        module._await_input_module()
        while getattr(module, "active", False):
            # The error of the previous attempt holds until the next one. A start method which blocks for
            # the lifetime of the module never returns, so this is the only place it can be cleared.
            module.start_error = None
            try:
                # An async start is awaited on the event loop of the module, which its stop and _run use as well.
                module._invoke(module.start)
            except Exception as e:
                # A start method which blocks for the lifetime of the module reports its
                # readiness itself. If it raises later on (e.g. the connection was lost),
                # that readiness no longer holds while the module is being retried.
                module.started.clear()
                if not getattr(module, "active", False):
                    # The module was stopped while its start method was running, and the start method raised
                    # because of that - its connection was closed by the stop method, or it was cancelled when
                    # the event loop of the module was closed. Neither is a failure, and nothing is retried.
                    logger.debug("The start method of module {0} ended with an error after the module was stopped: {1}"
                                 .format(describe_configuration(module.configuration), repr(e)))
                    break
                # Kept for the api, which reports it when a configuration is started.
                module.start_error = str(e)
                logger.error("Could not start module {0}. Retrying in {1} seconds: {2}"
                             .format(describe_configuration(module.configuration), config.RETRY_INTERVAL, str(e)),
                             exc_info=config.EXC_INFO)
                # Not time.sleep: a module stopped meanwhile ends this thread at once, rather than keeping it alive -
                # and reported as leaked - for the rest of the interval.
                if module._stopped_within(config.RETRY_INTERVAL):
                    break
                retries += 1
                logger.error("Retrying to start module {0} in the {1} attempt."
                             .format(describe_configuration(module.configuration), str(retries)))
            else:
                # The start method returned without raising, so the module is ready to process
                # data. Modules whose start method blocks for the lifetime of the module never
                # get here and report their readiness themselves.
                module.started.set()
                if retries > 0:
                    logger.info("Successfully started module {0} after {1} retries."
                                .format(describe_configuration(module.configuration), retries))
                else:
                    logger.debug("Successfully started module {0}."
                                 .format(describe_configuration(module.configuration)))
                # The module seems to handle exceptions during the execution by itself,
                # so we never try to restart it.
                break

    def _create_module(self, module_config):
        """
        Create a module and start its start routine on a thread of its own (see `_start_module`). A module which is
        running already is left as it is.

        :param module_config: The configuration of the module.
        """
        if module_config.id in self.modules:
            logger.info("Module {0} already exists. Skipping starting procedure..."
                        .format(describe_configuration(module_config)))
            return
        try:
            module = data_layer.registered_modules.get(module_config.module_name)
            self._check_if_deprecated(module)
            utils.logging.forget(module_config.id)
            input_module_instance = self.modules.get(getattr(module_config, "input_module", ""), None)
            if input_module_instance:
                module_instance = module(configuration=module_config, input_module_instance=input_module_instance)
            else:
                module_instance = module(configuration=module_config)
            module_instance.pipeline = self
            if getattr(module_config, "is_buffer", False):
                self.buffer = module_instance
            self.modules[module_config.id] = module_instance
            self.changes.changed()
            threading.Thread(target=self._start_module,
                             args=(module_instance,),
                             daemon=True,
                             name="Start_{0}".format(module_config.id)).start()
        except ImportError:
            logger.critical("Could not start module {0}. Import of third party packages failed."
                            .format(describe_configuration(module_config)))
        except Exception as e:
            logger.critical("Something unexpected went wrong while trying to start module {0}: {1}"
                            .format(describe_configuration(module_config), str(e)),
                            exc_info=config.EXC_INFO)
