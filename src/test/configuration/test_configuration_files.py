"""
Reading, validating and writing configurations: configuration_validation.validate, the methods loading and saving
configurations, and the one directory they are confined to.
"""
import json
import os
import pathlib
import unittest
from unittest import mock

# Internal imports.
import config
import data_layer
import utils.hub_connection
import configuration_library
import configuration_validation
from configuration_library import configuration_files, configuration_path
from test.helpers import TIMEOUT, AppTestCase, Collector, Source, full_disk, module_config, wait_for

# Third party imports.
import yaml

PIPELINE: list[dict] = [module_config("source", "inputs.test.source_1.variable", links=["collector"]),
                        module_config("collector", "outputs.test.collector_1")]
"""A source linked to an output, as the editor writes it: without the parameters left at their defaults."""


class TestConfigurationPath(AppTestCase):
    """
    Configuration files are read from and written to the configuration directory, and nowhere else - the filename
    comes from api requests and from tasks of a mothership.
    """

    def _inside(self, *parts: str) -> pathlib.Path:
        return pathlib.Path(self.root, "configuration", *parts)

    def test_a_filename_resolves_inside_the_configuration_directory(self):
        self.assertEqual(configuration_path("press.yml"), self._inside("press.yml"))

    def test_a_subdirectory_is_allowed(self):
        self.assertEqual(configuration_path("line_3/press.yml"), self._inside("line_3", "press.yml"))
        self.assertEqual(configuration_path("line_3/../press.yml"), self._inside("press.yml"))

    def test_a_path_leaving_the_directory_is_refused(self):
        for filename in ("../settings.ini", "line_3/../../settings.ini", os.path.join(self.root, "settings.ini")):
            with self.subTest(filename=filename):
                with self.assertRaises(ValueError):
                    configuration_path(filename)

    def test_the_directory_itself_is_not_a_file(self):
        for filename in ("", ".", "line_3/.."):
            with self.subTest(filename=filename):
                with self.assertRaises(ValueError):
                    configuration_path(filename)

    def test_a_link_leading_out_of_the_directory_is_refused(self):
        try:
            os.symlink(os.path.join(self.root, "data"), self._inside("link"), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic links can not be created here.")
        with self.assertRaises(ValueError):
            configuration_path("link/stolen.yml")


class TestConfigurationFiles(AppTestCase):
    """
    configuration_files: the files of the configuration directory, as Pipeline.load_file takes them.
    """

    def test_the_configuration_files_are_listed(self):
        self.write_configuration_file("press.yml", "[]")
        self.write_configuration_file("line_3/robot.json", "[]")
        self.write_configuration_file("notes.txt", "")
        self.assertEqual(configuration_files(), ["line_3/robot.json", "press.yml"])

    def test_a_link_leading_out_of_the_directory_is_not_listed(self):
        outside = os.path.join(self.root, "data", "stolen.yml")
        with open(outside, "w", encoding="utf-8") as file:
            file.write("[]")
        try:
            os.symlink(outside, os.path.join(self.root, "configuration", "stolen.yml"))
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic links can not be created here.")
        self.assertEqual(configuration_files(), [])


class TestValidateConfiguration(AppTestCase):
    """
    configuration_validation.validate: what a configuration has to be to be started.
    """

    @staticmethod
    def _validate(content) -> tuple[list, list, dict]:
        if not isinstance(content, str):
            content = json.dumps(content)
        return configuration_validation.validate(content)

    def test_modules_are_deserialized_with_their_defaults(self):
        configuration, configuration_dict, errors = self._validate(PIPELINE)

        self.assertEqual(errors, {})
        self.assertEqual([type(module) for module in configuration], [Source.Configuration, Collector.Configuration])
        source = configuration[0]
        self.assertEqual(source.links, ["collector"])
        self.assertEqual(source.start_priority, 0, "A parameter not given takes its default.")
        self.assertEqual(source.measurement, "test")
        self.assertEqual(configuration_dict, PIPELINE, "The configuration is kept as written, without the defaults.")

    def test_a_module_without_a_panel_is_placed_on_the_first_one(self):
        """
        Unlike the other defaults, the panel is written into the configuration: the editor shows a module only on
        the panel named there, so a hand-written configuration without panels would run, but show nothing.
        """
        for panel in (None, ""):
            with self.subTest(panel=panel):
                content = [{key: value for key, value in PIPELINE[0].items() if key != "panel"},
                           dict(PIPELINE[1], panel=panel)]
                configuration, configuration_dict, errors = self._validate(content)
                self.assertEqual(errors, {})
                self.assertEqual(configuration_dict, PIPELINE)
                self.assertEqual([module.panel for module in configuration], ["panel-1", "panel-1"])

    def test_a_given_panel_is_kept(self):
        _, configuration_dict, errors = self._validate([dict(PIPELINE[0], panel="panel-3"), PIPELINE[1]])
        self.assertEqual(errors, {})
        self.assertEqual([module["panel"] for module in configuration_dict], ["panel-3", "panel-1"])

    def test_yaml_is_read(self):
        content = ("- id: source\n"
                   "  module_name: inputs.test.source_1.variable\n"
                   "  version: 1\n"
                   "  measurement: pressure\n"
                   "  links:\n"
                   "    - collector\n"
                   "- id: collector\n"
                   "  module_name: outputs.test.collector_1\n"
                   "  version: 1\n")
        configuration, _, errors = self._validate(content)
        self.assertEqual(errors, {})
        self.assertEqual(configuration[0].measurement, "pressure")
        self.assertEqual(configuration[0].links, ["collector"])

    def test_an_emoji_in_json_is_read_as_one_character(self):
        """
        json.dumps escapes an emoji as a surrogate pair, which PyYAML decodes into two lone surrogates - a string the
        api can not encode as utf-8, so the editor showed no configuration at all.
        """
        _, configuration_dict, errors = self._validate([dict(PIPELINE[0], measurement="\U0001F7E2 ok"), PIPELINE[1]])
        self.assertEqual(errors, {})
        self.assertEqual(configuration_dict[0]["measurement"], "\U0001F7E2 ok")
        json.dumps(configuration_dict, ensure_ascii=False).encode("utf-8")

    def test_lone_surrogates_in_a_yaml_file_are_joined(self):
        """
        A file saved before the above was fixed holds the halves as escapes, "\\uD83D\\uDFE2", and loads repaired.
        """
        content = ("- id: source\n"
                   "  module_name: inputs.test.source_1.variable\n"
                   "  version: 1\n"
                   "  measurement: \"\\uD83D\\uDFE2 ok\"\n"
                   "  links:\n"
                   "    - collector\n"
                   "- id: collector\n"
                   "  module_name: outputs.test.collector_1\n"
                   "  version: 1\n")
        configuration, configuration_dict, errors = self._validate(content)
        self.assertEqual(errors, {})
        self.assertEqual(configuration[0].measurement, "\U0001F7E2 ok")
        self.assertEqual(configuration_dict[0]["measurement"], "\U0001F7E2 ok")

    def test_a_tag_naming_python_code_is_refused(self):
        for content in ("!!python/name:os.system", "!!python/object/apply:os.getcwd []", "!!python/module:os"):
            with self.subTest(content=content), self.assertRaises(yaml.YAMLError):
                configuration_validation.parse_configuration(f"- id: {content}\n")

    def test_every_value_a_configuration_may_hold_is_read_as_it_was_written(self):
        values = {"text": "a: b # c\nline\ttab", "looks like a number": "1e3", "looks like a bool": "on",
                  "looks like a date": "2024-01-01", "quotes": "'\"", "empty": "", "none": None, "bool": True,
                  "integer": 1, "float": 1.5, "infinite": float("inf"), "nested": [1, [2, {}], {"a": {"b": []}}],
                  "accent": "Prüfstand", "emoji": "\U0001F7E2"}
        self.assertEqual(configuration_validation.parse_configuration(yaml.dump([values])), [values])

    def test_a_surrogate_without_its_other_half_is_replaced(self):
        _, configuration_dict, errors = self._validate('[{"id": "source", "module_name": '
                                                       '"inputs.test.source_1.variable", "version": 1, '
                                                       '"measurement": "\\ud83d ok", "links": ["collector"]}, '
                                                       + json.dumps(PIPELINE[1]) + ']')
        self.assertEqual(errors, {})
        self.assertEqual(configuration_dict[0]["measurement"], "� ok")

    def test_an_empty_configuration_is_valid(self):
        for content in ("", "[]", "null"):
            with self.subTest(content=content):
                self.assertEqual(self._validate(content), ([], [], {}))

    def test_content_which_is_neither_yaml_nor_json_is_reported(self):
        configuration, configuration_dict, errors = self._validate("[{'id': ")
        self.assertEqual((configuration, configuration_dict), ([], []))
        self.assertEqual(list(errors), ["-"])
        self.assertIn("Failed to validate configuration", errors["-"][0])

    def test_an_unknown_module_is_reported_and_left_out(self):
        content = PIPELINE + [{"id": "unknown", "module_name": "outputs.test.unknown_1", "version": 1}]
        with self.assertLogs("collectu.configuration_validation", level="ERROR"):
            configuration, _, errors = self._validate(content)
        self.assertEqual(list(errors), ["unknown"])
        self.assertIn("Unknown module_name 'outputs.test.unknown_1'", errors["unknown"][0])
        self.assertEqual([module.id for module in configuration], ["source", "collector"])

    def test_a_version_this_app_does_not_have_is_reported(self):
        content = [dict(PIPELINE[0]), dict(PIPELINE[1], version=2)]
        with self.assertLogs("collectu.configuration_validation", level="ERROR"):
            _, _, errors = self._validate(content)
        self.assertIn("version '2'", errors["collector"][0])

    def test_a_module_linking_to_an_invalid_one_is_reported_as_well(self):
        """
        The invalid module is left out, so a link to it leads nowhere.
        """
        configuration, _, errors = self._validate([PIPELINE[0], dict(PIPELINE[1], x="left")])
        self.assertEqual(errors["source"], ["A linked module with the id 'collector' does not exist."])
        self.assertEqual(configuration, [])

    def test_a_missing_module_is_downloaded_from_the_hub_if_that_is_allowed(self):
        os.environ["AUTO_DOWNLOAD"] = "1"
        collector = data_layer.registered_modules.pop("outputs.test.collector_1")

        def download(module_name: str, version: int) -> bool:
            data_layer.registered_modules[module_name] = collector
            return True

        with mock.patch.object(utils.hub_connection, "download_module", side_effect=download) as download_module:
            configuration, _, errors = self._validate(PIPELINE)
        self.assertEqual(errors, {})
        download_module.assert_called_once_with(module_name="outputs.test.collector_1", version=1)
        self.assertIsInstance(configuration[1], Collector.Configuration)

    def test_validating_only_downloads_nothing(self):
        """
        With a list for them, a module in another version than the installed one is reported there instead of being
        downloaded - which would replace the installed version - and validated with the installed one.
        """
        os.environ["AUTO_DOWNLOAD"] = "1"
        downloads = []
        with mock.patch.object(utils.hub_connection, "download_module") as download_module:
            configuration, _, errors = configuration_validation.validate(
                json.dumps([PIPELINE[0], dict(PIPELINE[1], version=2)]), downloads=downloads)

        download_module.assert_not_called()
        self.assertEqual(errors, {})
        self.assertIsInstance(configuration[1], Collector.Configuration)
        self.assertEqual(downloads, [{"id": "collector", "module_name": "outputs.test.collector_1",
                                      "version": 2, "installed_version": 1}])

    def test_validating_only_reports_a_module_which_is_not_installed(self):
        os.environ["AUTO_DOWNLOAD"] = "1"
        del data_layer.registered_modules["outputs.test.collector_1"]
        downloads = []
        with mock.patch.object(utils.hub_connection, "download_module") as download_module:
            _, _, errors = configuration_validation.validate(json.dumps(PIPELINE), downloads=downloads)

        download_module.assert_not_called()
        self.assertIn("is not installed, so its parameters can not be validated", errors["collector"][0])
        self.assertEqual(downloads, [{"id": "collector", "module_name": "outputs.test.collector_1",
                                      "version": 1, "installed_version": None}])

    def test_a_failed_download_is_reported(self):
        os.environ["AUTO_DOWNLOAD"] = "1"
        del data_layer.registered_modules["outputs.test.collector_1"]
        with mock.patch.object(utils.hub_connection, "download_module", return_value=False):
            _, _, errors = self._validate(PIPELINE)
        self.assertIn("communication with the hub has failed", errors["collector"][0])

    def test_an_invalid_parameter_is_reported_under_the_id_of_its_module(self):
        _, _, errors = self._validate([dict(PIPELINE[1], x="left")])
        self.assertEqual(list(errors), ["collector"])
        self.assertIn("Expected field x", errors["collector"][0])

    def test_unknown_parameters_are_ignored(self):
        with self.assertLogs("collectu.configuration_validation", level="WARNING") as logs:
            configuration, _, errors = self._validate([PIPELINE[0], dict(PIPELINE[1], colour="red")])
        self.assertEqual(errors, {})
        self.assertFalse(hasattr(configuration[1], "colour"))
        self.assertIn("Unknown key 'colour'", logs.output[0])

    def test_errors_of_the_configuration_as_a_whole_are_reported(self):
        content = [dict(PIPELINE[0], links=["collector", "missing"]), PIPELINE[1]]
        configuration, _, errors = self._validate(content)
        self.assertEqual(errors, {"source": ["A linked module with the id 'missing' does not exist."]})
        self.assertEqual([module.id for module in configuration], ["collector"],
                         "The module with the error is left out, the others are kept.")

    def test_a_secret_removed_by_the_hub_is_reported(self):
        content = [module_config("client", "inputs.test.client_1", host=config.SECRET_PLACEHOLDER)]
        _, _, errors = self._validate(content)
        self.assertIn("'host'", errors["client"][0])
        self.assertIn("removed by the hub", errors["client"][0])

    def test_a_module_without_a_configuration_class_is_reported(self):
        data_layer.registered_modules["outputs.test.bare_1"] = type("OutputModule", (), {"version": 1})
        _, _, errors = self._validate([{"id": "bare", "module_name": "outputs.test.bare_1", "version": 1}])
        self.assertIn("Could not find the configuration class", errors["bare"][0])

    def test_a_module_without_a_name_is_reported(self):
        _, _, errors = self._validate([{"id": "nameless", "version": 1}])
        self.assertEqual(list(errors), ["nameless"])


class TestLoadConfiguration(AppTestCase):
    """
    Loading a configuration replaces the running one - unless it is invalid, in which case nothing changes.
    """

    def setUp(self):
        super().setUp()
        self.create_pipeline()

    def test_a_valid_configuration_is_started(self):
        errors = self.pipeline.load(json.dumps(PIPELINE))

        self.assertEqual(errors, {})
        self.assertEqual(set(self.pipeline.modules), {"source", "collector"})
        self.assertIsInstance(self.instance("collector"), Collector)
        self.assertTrue(wait_for(lambda: self.instance("source").started.is_set() and
                                 self.instance("collector").started.is_set()))
        self.assertEqual(self.pipeline.configuration_dict, PIPELINE)
        self.assertEqual([module.id for module in self.pipeline.configuration], ["source", "collector"])

    def test_a_loaded_configuration_is_kept_as_an_autosave(self):
        self.pipeline.load(json.dumps(PIPELINE))

        task = self.pipeline.library.queue.get_nowait()
        self.assertEqual((task["task"], task["autosave"], task["configuration"]), ("add", True, PIPELINE))
        self.assertTrue(task["title"].startswith("autosave ("))

    def test_an_invalid_configuration_leaves_the_running_one_alone(self):
        self.pipeline.load(json.dumps(PIPELINE))
        running = dict(self.pipeline.modules)
        self.pipeline.library.queue.get_nowait()

        errors = self.pipeline.load(json.dumps([dict(PIPELINE[0], links=["missing"])]))

        self.assertIn("source", errors)
        self.assertEqual(self.pipeline.modules, running)
        self.assertTrue(all(module.active for module in running.values()))
        self.assertEqual(self.pipeline.configuration_dict, PIPELINE)
        self.assertTrue(self.pipeline.library.queue.empty(), "An invalid configuration is no autosave.")

    def test_loading_replaces_the_running_configuration(self):
        self.pipeline.load(json.dumps(PIPELINE))
        previous = list(self.pipeline.modules.values())

        replacement = [module_config("source_2", "inputs.test.source_1.variable", links=["collector_2"]),
                       module_config("collector_2", "outputs.test.collector_1")]
        self.assertEqual(self.pipeline.load(json.dumps(replacement)), {})

        self.assertEqual(set(self.pipeline.modules), {"source_2", "collector_2"})
        self.assertTrue(all(not module.active for module in previous), "The previous modules were not stopped.")

    def test_the_configuration_can_not_be_assigned(self):
        with self.assertRaises(AttributeError):
            self.pipeline.configuration = []
        with self.assertRaises(AttributeError):
            self.pipeline.configuration_dict = []

    def test_a_file_is_loaded_from_the_configuration_directory(self):
        self.write_configuration_file("line_3/press.yml", yaml.dump(PIPELINE))

        self.assertEqual(self.pipeline.load_file("line_3/press.yml"), {})
        self.assertEqual(set(self.pipeline.modules), {"source", "collector"})

    def test_the_file_named_in_the_settings_is_loaded_by_default(self):
        self.write_configuration_file("press.yml", yaml.dump(PIPELINE))
        os.environ["CONFIG"] = "press.yml"

        self.assertEqual(self.pipeline.load_file(), {})
        self.assertEqual(set(self.pipeline.modules), {"source", "collector"})

    def test_a_missing_file_is_reported(self):
        errors = self.pipeline.load_file("missing.yml")
        self.assertEqual(list(errors), ["-"])
        self.assertIn("Failed to load configuration file 'missing.yml'", errors["-"][0])

    def test_a_file_outside_the_configuration_directory_is_not_read(self):
        with open(os.path.join(self.root, "outside.yml"), "w", encoding="utf-8") as file:
            file.write(yaml.dump(PIPELINE))

        errors = self.pipeline.load_file("../outside.yml")

        self.assertIn("outside the configuration directory", errors["-"][0])
        self.assertEqual(self.pipeline.modules, {})


class TestAutoStart(AppTestCase):
    """
    With AUTO_START, the configuration file named in the settings is started as soon as the app is.
    """

    def setUp(self):
        super().setUp()
        os.environ["AUTO_START"] = "1"
        os.environ["CONFIG"] = "press.yml"

    def test_the_configuration_file_is_started(self):
        self.write_configuration_file("press.yml", yaml.dump(PIPELINE))
        self.create_pipeline().auto_start()
        self.assertEqual(set(self.pipeline.modules), {"source", "collector"})

    def test_an_invalid_configuration_file_is_reported_and_nothing_is_started(self):
        self.write_configuration_file("press.yml", yaml.dump([dict(PIPELINE[0], links=["missing"], name="Line 1")]))
        with self.assertLogs("collectu.pipeline", level="CRITICAL") as logs:
            self.create_pipeline().auto_start()
        self.assertEqual(self.pipeline.modules, {})
        self.assertIn("'{id}' ({module_name}, 'Line 1'): [".format(**PIPELINE[0]), logs.output[-1])

    def test_a_missing_configuration_file_is_reported(self):
        with self.assertLogs("collectu.pipeline", level="CRITICAL") as logs:
            self.create_pipeline().auto_start()
        self.assertIn("-: [\"Failed to load configuration file 'press.yml'", logs.output[-1])

    def test_without_auto_start_nothing_is_started(self):
        os.environ["AUTO_START"] = "0"
        self.write_configuration_file("press.yml", yaml.dump(PIPELINE))
        self.create_pipeline().auto_start()
        self.assertEqual(self.pipeline.modules, {})


class TestSaveConfiguration(AppTestCase):
    """
    Saving writes a valid configuration as yaml into the configuration directory.
    """

    def setUp(self):
        super().setUp()
        self.create_pipeline()

    def _read(self, filename: str):
        with open(os.path.join(self.root, "configuration", filename), encoding="utf-8") as file:
            return yaml.safe_load(file)

    def test_the_content_is_saved_as_yaml(self):
        success, message = configuration_library.save_file(json.dumps(PIPELINE), "saved.yml")
        self.assertTrue(success, message)
        self.assertEqual(self._read("saved.yml"), PIPELINE)

    def test_without_content_the_running_configuration_is_saved(self):
        self.pipeline.load(json.dumps(PIPELINE))
        success, message = self.pipeline.save_file("saved.yml")
        self.assertTrue(success, message)
        self.assertEqual(self._read("saved.yml"), PIPELINE)

    def test_without_a_filename_the_file_named_in_the_settings_is_written(self):
        os.environ["CONFIG"] = "default.yml"
        success, message = configuration_library.save_file(json.dumps(PIPELINE))
        self.assertTrue(success, message)
        self.assertEqual(self._read("default.yml"), PIPELINE)

    def test_subdirectories_are_created(self):
        success, message = configuration_library.save_file(json.dumps(PIPELINE), "line_3/press.yml")
        self.assertTrue(success, message)
        self.assertEqual(self._read("line_3/press.yml"), PIPELINE)

    def test_an_existing_file_is_overwritten(self):
        self.write_configuration_file("saved.yml", "[]")
        configuration_library.save_file(json.dumps(PIPELINE), "saved.yml")
        self.assertEqual(self._read("saved.yml"), PIPELINE)

    def test_an_invalid_configuration_is_not_saved(self):
        content = json.dumps([dict(PIPELINE[0], links=["missing"])])
        self.assertEqual(configuration_library.save_file(content, "saved.yml"),
                         (False, "The given content is not a valid configuration."))
        self.assertFalse(os.path.exists(os.path.join(self.root, "configuration", "saved.yml")))

    def test_a_file_outside_the_configuration_directory_is_not_written(self):
        settings = os.path.join(self.root, "settings.ini")
        with open(settings, "w", encoding="utf-8") as file:
            file.write("[env]\n")

        success, message = configuration_library.save_file(json.dumps(PIPELINE), "../settings.ini")

        self.assertFalse(success)
        self.assertIn("outside the configuration directory", message)
        with open(settings, encoding="utf-8") as file:
            self.assertEqual(file.read(), "[env]\n")

    def test_a_saved_configuration_loads_again(self):
        configuration_library.save_file(json.dumps(PIPELINE), "saved.yml")
        self.assertEqual(self.pipeline.load_file("saved.yml"), {})
        self.assertEqual(self.pipeline.configuration_dict, PIPELINE)

    def test_an_emoji_is_saved_and_loads_again(self):
        pipeline = [dict(PIPELINE[0], measurement="\U0001F7E2 ok"), PIPELINE[1]]
        success, message = configuration_library.save_file(json.dumps(pipeline), "saved.yml")
        self.assertTrue(success, message)
        with open(os.path.join(self.root, "configuration", "saved.yml"), encoding="utf-8") as file:
            self.assertNotIn("\\uD83D", file.read(), "The emoji is not written as two surrogate halves.")
        self.assertEqual(self._read("saved.yml"), pipeline)
        self.assertEqual(self.pipeline.load_file("saved.yml"), {})
        self.assertEqual(self.pipeline.configuration_dict, pipeline)

    @unittest.skipUnless(os.name == "posix", "The size of a file can only be limited on posix.")
    def test_a_file_which_can_not_be_written_completely_leaves_nothing_behind(self):
        with full_disk():
            success, message = configuration_library.save_file(json.dumps(PIPELINE), "saved.yml")
        self.assertFalse(success)
        self.assertIn("Could not write to configuration file saved.yml", message)
        self.assertEqual(os.listdir(os.path.join(self.root, "configuration")), [])

    @unittest.skipUnless(os.name == "posix", "The size of a file can only be limited on posix.")
    def test_the_existing_file_is_kept_if_the_new_one_can_not_be_written(self):
        configuration_library.save_file(json.dumps(PIPELINE), "saved.yml")
        changed = [dict(PIPELINE[0], measurement="changed"), PIPELINE[1]]

        with full_disk():
            success, _ = configuration_library.save_file(json.dumps(changed), "saved.yml")

        self.assertFalse(success)
        self.assertEqual(self._read("saved.yml"), PIPELINE)
        self.assertEqual(os.listdir(os.path.join(self.root, "configuration")), ["saved.yml"])

    def test_the_existing_file_is_kept_if_the_new_one_can_not_be_serialized(self):
        configuration_library.save_file(json.dumps(PIPELINE), "saved.yml")
        with mock.patch.object(yaml, "dump", side_effect=yaml.YAMLError("cannot represent an object")):
            success, message = configuration_library.save_file(json.dumps(PIPELINE), "saved.yml")
        self.assertFalse(success)
        self.assertIn("cannot represent an object", message)
        self.assertEqual(self._read("saved.yml"), PIPELINE)


class TestConfigurationLibrary(AppTestCase):
    """
    The configurations saved in this app, and the autosaves of the ones it ran. Changed through the database queue,
    which a worker thread works off.
    """

    def setUp(self):
        super().setUp()
        self.create_pipeline()

    def _queue(self, **task):
        self.pipeline.library.submit(task)
        self.pipeline.library.work_off()

    def _insert(self, entry_id: str, updated_at: str, autosave: bool):
        self.pipeline.library.config_db.insert({"id": entry_id, "title": entry_id, "version": 1, "public": True,
                                             "created_at": updated_at, "updated_at": updated_at, "valid": True,
                                             "autosave": autosave, "description": "", "modules": 0,
                                             "configuration": []})

    def test_loading_a_configuration_adds_an_autosave(self):
        self.pipeline.load(json.dumps(PIPELINE))
        self.pipeline.library.work_off()

        (entry,) = self.pipeline.library.entries()
        self.assertTrue(entry["autosave"])
        self.assertTrue(entry["valid"])
        self.assertEqual(entry["modules"], 2)
        self.assertEqual(entry["configuration"], PIPELINE)

    def test_closing_writes_what_is_still_queued(self):
        """
        The worker is a daemon thread, which ends with the app: what it had not written yet when the app stopped - the
        autosave of a configuration started just before - was lost.
        """
        library = self.pipeline.library
        library.start()
        for index in range(5):
            library.submit({"task": "add", "id": str(index), "configuration": PIPELINE})

        library.close(timeout=TIMEOUT)

        self.assertEqual(len(library.entries()), 5)
        self.assertFalse(library._worker_thread.is_alive())

    def test_a_change_counts_as_done_once_it_is_written(self):
        library = self.pipeline.library
        library.start()
        self.addCleanup(library.close, TIMEOUT)

        library.submit({"task": "add", "id": "a", "configuration": PIPELINE})
        library.queue.join()

        self.assertIsNotNone(library.entries(config_id="a"))

    def test_an_entry_is_added_with_defaults(self):
        self._queue(task="add", id="a", configuration=PIPELINE)

        entry = self.pipeline.library.entries(config_id="a")
        self.assertEqual({key: entry[key] for key in ("title", "version", "public", "valid", "autosave",
                                                      "description", "modules")},
                         {"title": "unnamed", "version": 1, "public": True, "valid": True, "autosave": False,
                          "description": "", "modules": 2})

    def test_an_invalid_configuration_is_stored_as_invalid(self):
        self._queue(task="add", id="a", configuration=[dict(PIPELINE[0], links=["missing"])])
        self.assertFalse(self.pipeline.library.entries(config_id="a")["valid"])

    def test_the_task_name_is_not_case_sensitive(self):
        self._queue(task=" ADD ", id="a", configuration=PIPELINE)
        self.assertIsNotNone(self.pipeline.library.entries(config_id="a"))

    def test_an_entry_is_updated(self):
        self._queue(task="add", id="a", title="first", configuration=[])
        created = self.pipeline.library.entries(config_id="a")

        self._queue(task="update", id="a", title="second", configuration=PIPELINE)

        entry = self.pipeline.library.entries(config_id="a")
        self.assertEqual((entry["title"], entry["modules"], entry["valid"]), ("second", 2, True))
        self.assertEqual(entry["created_at"], created["created_at"])
        self.assertGreaterEqual(entry["updated_at"], created["updated_at"])
        self.assertEqual(entry["description"], created["description"], "What was not given is not changed.")

    def test_every_attribute_of_an_entry_can_be_updated(self):
        self._queue(task="add", id="a", configuration=[])

        self._queue(task="update", id="a", description="Line 3.", public=False, version=4, autosave=True)

        entry = self.pipeline.library.entries(config_id="a")
        self.assertEqual((entry["description"], entry["public"], entry["version"], entry["autosave"]),
                         ("Line 3.", False, 4, True))

    def test_updating_an_unknown_entry_is_reported(self):
        with self.assertLogs("collectu.configuration_library", level="WARNING") as logs:
            self._queue(task="update", id="missing", title="second")
        self.assertIn("Could not find entry with the id 'missing'", logs.output[0])

    def test_an_entry_is_deleted(self):
        self._queue(task="add", id="a", configuration=[])
        self._queue(task="delete", id="a")
        self.assertIsNone(self.pipeline.library.entries(config_id="a"))

    def test_deleting_an_unknown_entry_is_reported(self):
        with self.assertLogs("collectu.configuration_library", level="WARNING") as logs:
            self._queue(task="delete", id="missing")
        self.assertIn("Could not find entry with the id 'missing'", logs.output[0])

    def test_an_unknown_task_is_reported(self):
        with self.assertLogs("collectu.configuration_library", level="ERROR") as logs:
            self._queue(task="rename", id="a")
        self.assertIn("Unknown task in database query: rename", logs.output[0])

    def test_only_the_newest_autosaves_are_kept(self):
        self.patch_config(AUTOSAVE_NUMBER=3)
        for day in range(1, 6):
            self._insert(f"autosave_{day}", f"2026-01-0{day}T00:00:00+00:00", autosave=True)
        self._insert("saved", "2025-01-01T00:00:00+00:00", autosave=False)

        # The autosaves are pruned after every task, even one that failed.
        with self.assertLogs("collectu.configuration_library", level="WARNING"):
            self._queue(task="delete", id="nothing")

        self.assertEqual({entry["id"] for entry in self.pipeline.library.entries()},
                         {"autosave_3", "autosave_4", "autosave_5", "saved"})

    def test_saved_configurations_are_listed_before_the_autosaves_and_newest_first(self):
        self._insert("autosave_old", "2026-01-01T00:00:00+00:00", autosave=True)
        self._insert("saved_old", "2026-01-02T00:00:00+00:00", autosave=False)
        self._insert("autosave_new", "2026-01-03T00:00:00+00:00", autosave=True)
        self._insert("saved_new", "2026-01-04T00:00:00+00:00", autosave=False)

        self.assertEqual([entry["id"] for entry in self.pipeline.library.entries()],
                         ["saved_new", "saved_old", "autosave_new", "autosave_old"])

    def test_timestamps_are_converted_on_request(self):
        self._insert("a", "2026-01-01T00:00:00+00:00", autosave=False)

        self.assertIsInstance(self.pipeline.library.entries()[0]["updated_at"], str)
        for entry in (self.pipeline.library.entries(convert_timestamps=True)[0],
                      self.pipeline.library.entries(convert_timestamps=True, config_id="a")):
            self.assertEqual(entry["created_at"].year, 2026)
            self.assertEqual(entry["updated_at"].tzinfo.utcoffset(None).total_seconds(), 0)

    def test_an_unknown_id_has_no_entry(self):
        self.assertIsNone(self.pipeline.library.entries(config_id="missing"))
        self.assertIsNone(self.pipeline.library.entries(convert_timestamps=True, config_id="missing"))


if __name__ == '__main__':
    unittest.main()
