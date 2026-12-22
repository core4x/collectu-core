import unittest
import base64
import configparser
import logging
import os
import socket
import stat
import tempfile
import types
import uuid
from unittest import mock

# Internal imports.
import config
import data_layer
import utils.default_settings
import utils.hierarchy
import utils.initialization
import utils.plugin_interface
import utils.resilient_session
from test.helpers import GlobalStateTestCase, full_disk

# Third party imports.
import requests


class TestSettingsFileEncoding(unittest.TestCase):
    """
    Reading the settings file as what it is rather than as whatever the machine prefers.

    `open()` without an encoding uses the locale encoding: UTF-8 on the Linux hosts and
    containers this runs on, but cp1252 on a Windows one, which reads 'Goethestraße' as
    'GoethestraÃŸe'.
    """

    NON_ASCII = {"site": "Goethestraße",
                 "area": "Büro",
                 "app_description": "Prüfstand Nr. 3"}
    """Values that are one byte in cp1252 and two in UTF-8, which is where the two disagree."""

    def setUp(self):
        # The function reads '../<SETTINGS_FILENAME>' relative to the working directory, so
        # it gets a directory of its own rather than the checkout's real settings file.
        self._directory = tempfile.TemporaryDirectory()
        self._previous_cwd = os.getcwd()
        self._previous_environ = dict(os.environ)
        self._previous_settings = dict(data_layer.settings)

        root = self._directory.name
        os.makedirs(os.path.join(root, "src"))
        with open(os.path.join(root, config.SETTINGS_FILENAME), "w", encoding="utf-8") as handle:
            handle.write("[env]\n")
            handle.write("app_id = 11111111-1111-1111-1111-111111111111\n")
            handle.write("local_admin_password = irrelevant\n")
            for key, value in self.NON_ASCII.items():
                handle.write(f"{key} = {value}\n")
        os.chdir(os.path.join(root, "src"))

        for key in list(self.NON_ASCII) + ["HUB_API_ACCESS_TOKEN", "REPORT_TO_HUB", "HUB_USERNAME"]:
            os.environ.pop(key.upper(), None)
        data_layer.settings.clear()

    def tearDown(self):
        os.chdir(self._previous_cwd)
        os.environ.clear()
        os.environ.update(self._previous_environ)
        data_layer.settings.clear()
        data_layer.settings.update(self._previous_settings)
        self._directory.cleanup()

    def test_the_settings_file_is_processed_without_an_error(self):
        """
        It reports its own failures into the log and answers False, so a test that only
        checked the values it happened to set before giving up would pass over a function
        that aborted half way through.
        """
        with self.assertLogs(level="ERROR") as captured:
            logging.getLogger().error("placeholder, so assertLogs has something to catch")
            utils.initialization.load_and_process_settings_file()

        self.assertEqual([record for record in captured.records
                          if "Could not initialize application" in record.getMessage()], [])

    def test_a_umlaut_survives_being_read_from_the_settings_file(self):
        utils.initialization.load_and_process_settings_file()

        for key, value in self.NON_ASCII.items():
            with self.subTest(setting=key):
                self.assertEqual(os.environ.get(key.upper()), value)

    def test_a_umlaut_survives_being_written_back(self):
        """
        The settings are written again whenever one is changed through the api. Read with one
        encoding and written with another, the file degrades a little on every save.
        """
        utils.initialization.load_and_process_settings_file()
        utils.initialization.update_env_variables()

        os.environ.clear()
        os.environ.update({k: v for k, v in self._previous_environ.items()
                           if k.upper() not in {key.upper() for key in self.NON_ASCII}})
        utils.initialization.load_and_process_settings_file()

        for key, value in self.NON_ASCII.items():
            with self.subTest(setting=key):
                self.assertEqual(os.environ.get(key.upper()), value)

    def test_the_hierarchy_is_built_from_the_decoded_values(self):
        """
        What the app reports to the hub and publishes under. A wrongly decoded level reaches
        every one of those, so the path is the place the damage would actually be seen.
        """
        os.environ["ENTERPRISE"] = "acme"

        utils.initialization.load_and_process_settings_file()

        self.assertEqual(utils.hierarchy.path(), "acme/Goethestraße/Büro/Prüfstand Nr. 3")


class _Session:
    """
    Stands in for the session asking the hub whom the api access token belongs to.
    """

    def __init__(self, answer):
        self.headers = {}
        self._answer = answer

    def get(self, url: str, timeout=None):
        if isinstance(self._answer, Exception):
            raise self._answer
        return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: self._answer)


class TestReportingToTheHub(GlobalStateTestCase):
    """
    REPORT_TO_HUB decides whether the app contacts the hub on its own at all.
    """

    def setUp(self):
        super().setUp()
        for variable in ("REPORT_TO_HUB", "HUB_API_ACCESS_TOKEN", "HUB_USERNAME"):
            os.environ.pop(variable, None)

    def test_the_setting_turns_reporting_on_and_off(self):
        for value, expected in (("1", True), ("0", False), ("true", True), ("False", False), (" off ", False),
                                ("no", False), ("", True)):
            with self.subTest(value=value):
                os.environ["REPORT_TO_HUB"] = value
                self.assertIs(utils.initialization.reports_to_hub(), expected)

    def test_reporting_is_on_unless_it_is_turned_off(self):
        self.assertIs(utils.initialization.reports_to_hub(), True)

    def test_the_username_is_asked_for_with_a_token_as_long_as_it_is_unknown(self):
        for settings, expected in (({}, False),
                                   ({"HUB_API_ACCESS_TOKEN": "token"}, True),
                                   ({"HUB_API_ACCESS_TOKEN": "token", "HUB_USERNAME": "acme"}, False),
                                   ({"HUB_API_ACCESS_TOKEN": "token", "REPORT_TO_HUB": "0"}, False)):
            with self.subTest(settings=settings), mock.patch.dict(os.environ, settings):
                self.assertIs(utils.initialization.needs_hub_username(), expected)


class TestSettingsFile(GlobalStateTestCase):
    """
    load_and_process_settings_file: the settings file fills the environment, unless a variable is set already, and
    what is missing on the first start is generated and written back.
    """

    VARIABLES = ("APP_ID", "HUB_USERNAME", "GIT_ACCESS_TOKEN", "HIERARCHY_PATH", "NEW_SETTING",
                 *(setting.name.upper() for setting in utils.default_settings.DEFAULT_SETTINGS))
    """The variables the tests below read. Unset, so the environment running the tests does not leak into them."""

    def setUp(self):
        super().setUp()
        self.root = self.enter_app_directory()
        for variable in self.VARIABLES:
            os.environ.pop(variable, None)

    def _write_settings(self, **values: str):
        values = {"local_admin_password": "secret", "app_description": "press-3", "report_to_hub": "0", **values}
        with open(os.path.join(self.root, config.SETTINGS_FILENAME), "w", encoding="utf-8") as file:
            file.write("[env]\n" + "".join(f"{key} = {value}\n" for key, value in values.items()))

    def _read_settings(self) -> dict[str, str]:
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(os.path.join(self.root, config.SETTINGS_FILENAME), encoding="utf-8")
        return dict(parser.items("env"))

    def _write_file(self, filename: str, content: str):
        with open(os.path.join(self.root, filename), "w", encoding="utf-8") as file:
            file.write(content)

    def test_the_settings_become_environment_variables(self):
        self._write_settings(api_port="8181")

        self.assertFalse(utils.initialization.load_and_process_settings_file(), "Nothing had to be generated.")

        self.assertEqual((os.environ["API_PORT"], os.environ["APP_DESCRIPTION"]), ("8181", "press-3"))
        self.assertEqual(data_layer.settings["API_PORT"], "8181")

    def test_a_percent_sign_in_a_setting_is_a_percent_sign(self):
        """
        Most likely in a password. Taken for the start of a reference to another setting, as configparser does unless
        told otherwise, it kept the app from reading any setting at all.
        """
        for password in ("50%off", "100%", "a%%b", "%(site)s"):
            with self.subTest(password=password):
                os.environ.pop("LOCAL_ADMIN_PASSWORD", None)
                self._write_settings(local_admin_password=password, api_port="8181")

                utils.initialization.load_and_process_settings_file()

                self.assertEqual((os.environ["LOCAL_ADMIN_PASSWORD"], os.environ["API_PORT"]), (password, "8181"))
                self.assertEqual(self._read_settings()["local_admin_password"], password)

    def test_a_percent_sign_is_saved(self):
        self._write_settings()
        utils.initialization.load_and_process_settings_file()
        data_layer.settings.update({"LOCAL_ADMIN_PASSWORD": "50%off", "SITE": "Bremen"})

        utils.initialization.update_env_variables()

        saved = self._read_settings()
        self.assertEqual((saved["local_admin_password"], saved["site"]), ("50%off", "Bremen"))

    def test_an_environment_variable_wins_over_the_settings_file(self):
        """
        That is how a container is configured.
        """
        self._write_settings(api_port="8181")
        os.environ["API_PORT"] = "9000"

        utils.initialization.load_and_process_settings_file()

        self.assertEqual((os.environ["API_PORT"], data_layer.settings["API_PORT"]), ("9000", "9000"))
        self.assertEqual(self._read_settings()["api_port"], "8181")

    def _remembered(self) -> str | None:
        path = os.path.join(self.root, "data", "app_id")
        if not os.path.exists(path):
            return None
        with open(path, encoding=config.ENCODING) as file:
            return file.read().strip()

    def test_a_new_app_id_is_generated_and_kept_in_the_data_directory_alone(self):
        """
        A recreated container starts with a new settings file, and the data directory is what the container keeps.
        """
        self._write_settings()

        self.assertFalse(utils.initialization.load_and_process_settings_file(), "Nothing had to be generated.")

        app_id = os.environ["APP_ID"]
        self.assertEqual(str(uuid.UUID(app_id)), app_id)
        self.assertEqual(self._remembered(), app_id)
        self.assertEqual(data_layer.settings["APP_ID"], app_id)
        self.assertNotIn("app_id", self._read_settings())

    def test_a_recreated_container_keeps_its_app_id(self):
        """
        A new container starts with a new settings file, which names no app id. A new app id would register the app at
        the hub a second time.
        """
        self._write_settings()
        utils.initialization.load_and_process_settings_file()
        first = os.environ.pop("APP_ID")
        # The container is recreated: the settings file is a new one, the data directory is still there.
        self._write_settings()
        with self.assertLogs(config.APP_NAME.lower(), level="INFO") as logs:
            utils.initialization.load_and_process_settings_file()
        self.assertEqual(os.environ["APP_ID"], first)
        self.assertEqual(data_layer.settings["APP_ID"], first)
        self.assertFalse(any("Auto-generated app_id" in line for line in logs.output))

    def test_an_app_id_in_the_environment_wins_and_is_remembered(self):
        with open(os.path.join(self.root, "data", "app_id"), "w", encoding=config.ENCODING) as file:
            file.write("an-older-id\n")
        self._write_settings()
        os.environ["APP_ID"] = "press-3"

        utils.initialization.load_and_process_settings_file()

        self.assertEqual(os.environ["APP_ID"], "press-3")
        self.assertEqual(self._remembered(), "press-3")

    def test_an_app_id_in_the_settings_file_is_not_used(self):
        """
        Only the environment and the data directory name the app id.
        """
        with open(os.path.join(self.root, "data", "app_id"), "w", encoding=config.ENCODING) as file:
            file.write("the-remembered-id\n")
        self._write_settings(app_id="11111111-1111-1111-1111-111111111111")

        utils.initialization.load_and_process_settings_file()

        self.assertEqual(os.environ["APP_ID"], "the-remembered-id")
        self.assertEqual(data_layer.settings["APP_ID"], "the-remembered-id")
        self.assertEqual(self._remembered(), "the-remembered-id")

    def test_the_settings_page_keeps_the_app_id_out_of_the_settings_file(self):
        """
        Saving the settings writes every one of them into the settings file - the app id goes to the data directory.
        """
        self._write_settings()
        utils.initialization.load_and_process_settings_file()
        data_layer.settings["APP_ID"] = "press-4"

        utils.initialization.update_env_variables()

        self.assertEqual((os.environ["APP_ID"], self._remembered()), ("press-4", "press-4"))
        self.assertNotIn("app_id", self._read_settings())

    def test_an_app_id_which_can_not_be_remembered_is_reported_and_used_all_the_same(self):
        self._write_settings()
        os.rmdir(os.path.join(self.root, "data"))
        with open(os.path.join(self.root, "data"), "w", encoding=config.ENCODING) as file:
            file.write("Not a directory.")
        with self.assertLogs(config.APP_NAME.lower(), level="WARNING") as logs:
            utils.initialization.load_and_process_settings_file()
        self.assertEqual(str(uuid.UUID(os.environ["APP_ID"])), os.environ["APP_ID"])
        self.assertTrue(any("Could not remember the app id" in line for line in logs.output))

    def test_a_missing_password_is_generated_and_written_back_but_never_logged(self):
        """
        Logs are mirrored into the reports sent to the hub and to every mothership.
        """
        self._write_settings(local_admin_password="")

        with self.assertLogs(level="DEBUG") as logs:
            self.assertTrue(utils.initialization.load_and_process_settings_file())

        password = os.environ["LOCAL_ADMIN_PASSWORD"]
        self.assertEqual(len(password), 16)
        self.assertEqual(self._read_settings()["local_admin_password"], password)
        self.assertNotIn(password, "\n".join(logs.output))

    def test_a_missing_app_description_is_the_hostname(self):
        self._write_settings(app_description="")
        self.assertTrue(utils.initialization.load_and_process_settings_file())
        self.assertEqual(os.environ["APP_DESCRIPTION"], socket.gethostname())

    def test_an_empty_hub_token_is_not_set(self):
        """
        It would show up empty in the settings of the user interface and overwrite the real one when they are saved.
        """
        self._write_settings(hub_api_access_token="")
        utils.initialization.load_and_process_settings_file()
        self.assertNotIn("HUB_API_ACCESS_TOKEN", os.environ)
        self.assertNotIn("HUB_API_ACCESS_TOKEN", data_layer.settings)

    def test_the_api_access_token_is_read_from_its_file(self):
        self._write_settings()
        self._write_file("api_access_token.txt", "the-file-token\n")
        os.environ["HUB_API_ACCESS_TOKEN"] = "the-environment-token"

        with self.assertLogs(utils.initialization.logger, level="WARNING"):
            utils.initialization.load_and_process_settings_file()

        self.assertEqual(os.environ["HUB_API_ACCESS_TOKEN"], "the-file-token")

    def test_the_hub_username_is_asked_for_with_the_token(self):
        self._write_settings(report_to_hub="1")
        os.environ["HUB_API_ACCESS_TOKEN"] = "the-apps-own-token"
        session = _Session({"username": "acme"})

        with mock.patch.object(utils.resilient_session, "create_resilient_session", return_value=session):
            utils.initialization.load_and_process_settings_file()

        self.assertEqual(session.headers, {"Authorization": "Bearer the-apps-own-token"})
        self.assertEqual(os.environ["HUB_USERNAME"], "acme")
        self.assertEqual(os.environ["HIERARCHY_PATH"], "acme/press-3", "The enterprise is known from now on.")

    def test_the_hub_is_not_asked_by_an_app_which_does_not_report_to_it(self):
        self._write_settings(report_to_hub="0")
        os.environ["HUB_API_ACCESS_TOKEN"] = "the-apps-own-token"

        with mock.patch.object(utils.resilient_session, "create_resilient_session",
                               return_value=_Session({"username": "acme"})) as create_session:
            utils.initialization.load_and_process_settings_file()

        create_session.assert_not_called()
        self.assertNotIn("HUB_USERNAME", os.environ)

    def test_an_invalid_token_is_reported_and_the_rest_goes_on(self):
        self._write_settings(report_to_hub="1", api_port="8181")
        os.environ["HUB_API_ACCESS_TOKEN"] = "an-invalid-token"

        with mock.patch.object(utils.resilient_session, "create_resilient_session",
                               return_value=_Session(requests.HTTPError("401 Error"))), \
                self.assertLogs(utils.initialization.logger, level="ERROR") as logs:
            utils.initialization.load_and_process_settings_file()

        self.assertIn("invalid api access token", logs.output[0])
        self.assertNotIn("HUB_USERNAME", os.environ)
        self.assertEqual(os.environ["API_PORT"], "8181")

    def test_the_git_access_token_is_stored_as_a_key_file(self):
        key = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\n"
        os.environ["GIT_ACCESS_TOKEN"] = base64.b64encode(key.encode("utf-8")).decode("utf-8")
        self._write_settings()

        utils.initialization.load_and_process_settings_file()

        path = os.path.join(self.root, "git_access_token.txt")
        with open(path, encoding="utf-8") as file:
            self.assertEqual(file.read(), key)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, "ssh refuses a key others can read.")

    def test_a_malformed_git_access_token_does_not_stop_the_initialization(self):
        os.environ["GIT_ACCESS_TOKEN"] = base64.b64encode(b"\xff\xfe").decode("utf-8")
        self._write_settings()
        self._write_file("api_access_token.txt", "the-file-token\n")

        with self.assertLogs(utils.initialization.logger, level="ERROR") as logs:
            utils.initialization.load_and_process_settings_file()

        self.assertIn("Could not store the GIT_ACCESS_TOKEN", logs.output[0])
        self.assertEqual(os.environ["HUB_API_ACCESS_TOKEN"], "the-file-token")
        self.assertFalse(os.path.exists(os.path.join(self.root, "git_access_token.txt")))

    def _content(self) -> str:
        with open(os.path.join(self.root, config.SETTINGS_FILENAME), encoding="utf-8") as file:
            return file.read()

    def test_a_missing_settings_file_is_created_with_the_defaults(self):
        self.assertTrue(utils.initialization.load_and_process_settings_file(), "This is the first start.")

        settings = self._read_settings()
        self.assertEqual({name: value for name, value in settings.items()
                          if name not in ("local_admin_password", "app_description")},
                         {setting.name: setting.default for setting in utils.default_settings.DEFAULT_SETTINGS
                          if setting.name not in ("local_admin_password", "app_description")})
        self.assertEqual(len(settings["local_admin_password"]), 16)
        self.assertEqual(settings["app_description"], socket.gethostname())
        self.assertIn("# port of the api.\napi_port = 8181\n", self._content())
        self.assertEqual((os.environ["API_PORT"], data_layer.settings["API_PORT"]), ("8181", "8181"))

    def test_an_empty_settings_file_is_filled_with_the_defaults(self):
        self._write_file(config.SETTINGS_FILENAME, "")

        self.assertTrue(utils.initialization.load_and_process_settings_file())

        self.assertEqual(set(self._read_settings()),
                         {setting.name for setting in utils.default_settings.DEFAULT_SETTINGS})

    def test_a_setting_the_file_lacks_is_added_with_its_default(self):
        """
        That is how a setting a new version brings gets into the settings file after an update.
        """
        self._write_file(config.SETTINGS_FILENAME, "[env]\n# my own comment.\nsite = Stuttgart\narea = \n"
                                                   "local_admin_password = secret\napp_description = press-3\n"
                                                   "report_to_hub = 0\nmy_own_setting = 1\n")
        new = utils.default_settings.Setting("new_setting", "42", "what a new version brings.")

        with mock.patch.object(utils.default_settings, "DEFAULT_SETTINGS",
                               (*utils.default_settings.DEFAULT_SETTINGS, new)), \
                self.assertLogs(utils.initialization.logger, level="INFO") as logs:
            self.assertFalse(utils.initialization.load_and_process_settings_file(),
                             "A new setting does not make this the first start.")

        self.assertEqual((os.environ["NEW_SETTING"], data_layer.settings["NEW_SETTING"]), ("42", "42"))
        self.assertTrue(self._content().startswith(
            "[env]\n# my own comment.\nsite = Stuttgart\narea = \nlocal_admin_password = secret\n"
            "app_description = press-3\nreport_to_hub = 0\nmy_own_setting = 1\n"), self._content())
        self.assertTrue(self._content().rstrip().endswith("# what a new version brings.\nnew_setting = 42"),
                        self._content())
        self.assertTrue(any("new_setting" in line for line in logs.output), logs.output)

    def test_a_deleted_line_does_not_permit_what_it_switched_off(self):
        """
        Without these settings, the app executes no remote command, and installs and downloads nothing by itself.
        """
        self._write_settings()

        utils.initialization.load_and_process_settings_file()

        settings = self._read_settings()
        self.assertEqual((settings["allowed_commands"], settings["auto_install"], settings["auto_download"]),
                         ("", "0", "0"))
        self.assertEqual((os.environ["ALLOWED_COMMANDS"], os.environ["AUTO_INSTALL"], os.environ["AUTO_DOWNLOAD"]),
                         ("", "0", "0"))

    def test_a_settings_file_which_lacks_nothing_is_not_written(self):
        self._write_file(config.SETTINGS_FILENAME, "[env]\nLOCAL_ADMIN_PASSWORD=secret\n" + "".join(
            f"{setting.name}={setting.default or 'x'}\n" for setting in utils.default_settings.DEFAULT_SETTINGS
            if setting.name not in ("local_admin_password", "report_to_hub")) + "report_to_hub=0\n")
        content = self._content()

        self.assertFalse(utils.initialization.load_and_process_settings_file())

        self.assertEqual(self._content(), content)

    def test_an_environment_variable_wins_over_the_default_of_a_setting_the_file_lacks(self):
        self._write_settings()
        os.environ["API_PORT"] = "9000"

        utils.initialization.load_and_process_settings_file()

        self.assertEqual((os.environ["API_PORT"], data_layer.settings["API_PORT"]), ("9000", "9000"))
        self.assertEqual(self._read_settings()["api_port"], "8181")

    @unittest.skipUnless(os.name == "posix", "The size of a file can only be limited on posix.")
    def test_a_setting_which_can_not_be_added_to_the_file_is_used_all_the_same(self):
        """
        A settings file mounted read-only is one the app can still start with.
        """
        self._write_settings(site="Stuttgart")
        os.environ["ENTERPRISE"] = "acme"
        content = self._content()

        with full_disk(), self.assertLogs(utils.initialization.logger, level="WARNING") as logs:
            utils.initialization.load_and_process_settings_file()

        self.assertEqual(self._content(), content)
        self.assertEqual(os.environ["API_PORT"], "8181")
        self.assertEqual(os.environ["HIERARCHY_PATH"], "acme/Stuttgart/press-3")
        self.assertFalse(any("Could not initialize application" in line for line in logs.output), logs.output)

    def test_a_settings_file_which_can_not_be_read_is_reported_and_left_alone(self):
        self._write_file(config.SETTINGS_FILENAME, "local_admin_password = secret\n")

        with self.assertLogs(utils.initialization.logger, level="ERROR") as logs:
            self.assertFalse(utils.initialization.load_and_process_settings_file())

        self.assertIn("Could not initialize application", logs.output[0])
        self.assertEqual(self._content(), "local_admin_password = secret\n")

    def test_changed_settings_are_written_back(self):
        self._write_settings(api_port="8181", site="")
        os.environ["ENTERPRISE"] = "acme"
        utils.initialization.load_and_process_settings_file()
        data_layer.settings.update({"API_PORT": "9001", "SITE": "Stuttgart"})

        utils.initialization.update_env_variables()

        self.assertEqual((os.environ["API_PORT"], self._read_settings()["api_port"]), ("9001", "9001"))
        self.assertEqual(os.environ["HIERARCHY_PATH"], "acme/Stuttgart/press-3")

    @unittest.skipUnless(os.name == "posix", "The size of a file can only be limited on posix.")
    def test_the_settings_file_is_kept_if_changed_settings_can_not_be_written_back(self):
        self._write_settings(api_port="8181")
        utils.initialization.load_and_process_settings_file()
        settings = self._read_settings()
        data_layer.settings["API_PORT"] = "9001"

        with full_disk(), self.assertLogs(utils.initialization.logger, level="ERROR"):
            utils.initialization.update_env_variables()

        self.assertEqual(self._read_settings(), settings)

    @unittest.skipUnless(os.name == "posix", "The size of a file can only be limited on posix.")
    def test_the_settings_file_is_kept_if_a_generated_password_can_not_be_written_back(self):
        self._write_settings(local_admin_password="", api_port="8181")
        settings = self._read_settings()

        with full_disk(), self.assertLogs(utils.initialization.logger, level="ERROR"):
            utils.initialization.load_and_process_settings_file()

        self.assertEqual(self._read_settings(), settings)

    def test_settings_which_can_not_be_written_back_are_reported(self):
        with self.assertLogs(utils.initialization.logger, level="ERROR"):
            utils.initialization.update_env_variables()


class TestInstalledAppPackages(GlobalStateTestCase):
    """
    The packages in requirements.txt are installed in exactly the pinned version, or installed if AUTO_INSTALL allows.
    """

    def setUp(self):
        super().setUp()
        self.root = self.enter_app_directory()
        os.environ.pop("MCP", None)
        self.installed: dict[str, str] = {"requests": "2.34.2", "PyYAML": "6.0.3", "ruamel-yaml": "0.18.0"}
        distributions = lambda: [types.SimpleNamespace(metadata={"Name": name}, version=version)
                                 for name, version in self.installed.items()]
        for target, attribute, replacement in ((utils.initialization.importlib.metadata, "distributions",
                                                distributions),
                                               (utils.plugin_interface, "install_plugin_requirement", mock.DEFAULT)):
            patcher = mock.patch.object(target, attribute, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.install = utils.plugin_interface.install_plugin_requirement

    def _requirements(self, content: str, path: str = "requirements.txt"):
        path = os.path.join(self.root, "src", path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write(content)

    def test_matching_packages_are_left_alone(self):
        self._requirements("requests==2.34.2\npyyaml==6.0.3\nruamel.yaml==0.18.0\n")
        with self.assertNoLogs(utils.initialization.logger, level="ERROR"):
            utils.initialization.check_installed_app_packages()
        self.install.assert_not_called()

    def test_comments_and_packages_without_a_pinned_version_are_ignored(self):
        self._requirements("# The packages.\nrequests>=1.0\ntinydb  # Not pinned.\nPyYAML==6.0.3  # Pinned.\n")
        with self.assertNoLogs(utils.initialization.logger, level="ERROR"):
            utils.initialization.check_installed_app_packages()

    def test_a_missing_package_is_installed_with_auto_install(self):
        os.environ["AUTO_INSTALL"] = "1"
        self._requirements("tinydb==4.9.0\n")
        with self.assertLogs(utils.initialization.logger, level="ERROR"):
            utils.initialization.check_installed_app_packages()
        self.install.assert_called_once_with(package="tinydb==4.9.0")

    def test_a_missing_package_is_reported_without_auto_install(self):
        os.environ["AUTO_INSTALL"] = "0"
        self._requirements("tinydb==4.9.0\n")
        with self.assertLogs(utils.initialization.logger, level="CRITICAL"):
            utils.initialization.check_installed_app_packages()
        self.install.assert_not_called()

    def test_another_version_is_replaced_with_auto_install(self):
        os.environ["AUTO_INSTALL"] = "1"
        self._requirements("requests==2.31.0\n")
        with self.assertLogs(utils.initialization.logger, level="ERROR") as logs:
            utils.initialization.check_installed_app_packages()
        self.assertIn("Package version 2.34.2 differs from the one defined in requirements.txt: requests==2.31.0.",
                      logs.output[0])
        self.install.assert_called_once_with(package="requests==2.31.0")

    def test_another_version_is_reported_without_auto_install(self):
        os.environ["AUTO_INSTALL"] = "0"
        self._requirements("requests==2.31.0\n")
        with self.assertLogs(utils.initialization.logger, level="CRITICAL"):
            utils.initialization.check_installed_app_packages()
        self.install.assert_not_called()

    def test_the_requirements_of_the_interface_are_checked_as_well(self):
        os.environ["AUTO_INSTALL"] = "1"
        os.environ["MCP"] = "1"
        self._requirements("requests==2.34.2\n")
        self._requirements("fastapi==0.120.0\nrequests==2.0.0\n", path="interface/requirements.txt")
        self._requirements("mcp==1.20.0\n", path="interface/requirements-mcp.txt")

        with self.assertLogs(utils.initialization.logger, level="ERROR"):
            utils.initialization.check_installed_app_packages()

        self.assertEqual(sorted(call.kwargs["package"] for call in self.install.call_args_list),
                         ["fastapi==0.120.0", "mcp==1.20.0"],
                         "The version requirements.txt pins wins over the one of the interface.")

    def test_package_names_are_compared_as_pip_does(self):
        for written in ("ruamel.yaml", "Ruamel_YAML", "ruamel-yaml"):
            self.assertEqual(utils.initialization._normalize_package_name(written), "ruamel-yaml")


if __name__ == '__main__':
    unittest.main()
