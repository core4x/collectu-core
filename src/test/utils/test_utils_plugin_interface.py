"""
Rendering a module's docstring into the payload `GET /modules/` returns, and installing the
third-party requirements of a module.
"""
import dataclasses
import importlib
import os
import subprocess
import sys
import tempfile
import types
import typing
import unittest
from unittest import mock

# Internal imports.
import config
import data_layer
import modules
import utils.plugin_interface
from models.validations import Range
from test import helpers

try:
    import markdown
except ImportError:
    markdown = None

try:
    import uv
except ImportError:
    uv = None

DOCSTRING = """
Sign of life module.

| Key | Default |
|---|---|
| interval | 60 |

```json
{"fields": {"status": 1}}
```
"""


def module_class(name: str, docstring: str | None):
    """
    Builds a throwaway module with the given docstring and a class defined "in" it.

    `get_all_modules` reads the docstring off `sys.modules[cls.__module__]`, so the test
    has to register a real module object rather than pass a string.
    """
    module = types.ModuleType(name)
    module.__doc__ = docstring
    sys.modules[name] = module
    return type("Module", (), {"__module__": name})


class TestUtilsPluginInterface(unittest.TestCase):
    """
    This is the test for utils.plugin_interface.
    """

    def tearDown(self):
        """
        This method is called after each test.
        """
        for name in ("collectu_test_documented", "collectu_test_bare"):
            sys.modules.pop(name, None)

    def test_module_docstring_returns_the_docstring(self):
        """
        A documented module gives back exactly what it wrote.
        """
        cls = module_class("collectu_test_documented", DOCSTRING)
        self.assertEqual(DOCSTRING, utils.plugin_interface.module_docstring(cls),
                         "The docstring was not returned unchanged.")

    def test_module_docstring_returns_empty_string_without_one(self):
        """
        No docstring must be "", never None.
        """
        cls = module_class("collectu_test_bare", None)
        result = utils.plugin_interface.module_docstring(cls)
        self.assertEqual("", result, "A module without a docstring should give an empty string.")
        self.assertIsInstance(result, str, "The result must be a string, never None.")

    @unittest.skipIf(markdown is None, "The optional markdown package is not installed.")
    def test_tables_and_fences_are_converted(self):
        """
        The extensions are what make a module's own documentation render.
        """
        html = markdown.markdown(DOCSTRING, extensions=utils.plugin_interface.MARKDOWN_EXTENSIONS)
        self.assertIn("<table>", html, "A pipe table did not become a table.")
        self.assertIn("<th>", html, "The table lost its header cells.")
        self.assertIn('class="language-json"', html,
                      "A tagged fence did not carry its language to the client.")
        self.assertNotIn("|---|", html, "The pipe syntax survived into the output.")

    @unittest.skipIf(markdown is None, "The optional markdown package is not installed.")
    def test_rendering_an_empty_docstring_does_not_raise(self):
        """
        What `get_all_modules` does for a module with no docstring, end to end.
        """
        cls = module_class("collectu_test_bare", None)
        documentation = utils.plugin_interface.module_docstring(cls)
        html = markdown.markdown(documentation,
                                 extensions=utils.plugin_interface.MARKDOWN_EXTENSIONS)
        self.assertEqual("", html, "An empty docstring should render to nothing.")


@dataclasses.dataclass
class Threshold:
    """
    An entry of a nested list, as a module defines one.
    """
    key: str = dataclasses.field(metadata=dict(description="The key.", required=True, dynamic=True), default=None)
    limit: float = dataclasses.field(metadata=dict(description="The limit."), default=1.5)


@dataclasses.dataclass
class Node:
    """
    An entry holding entries of its own class.
    """
    name: str = dataclasses.field(metadata=dict(description="The name."), default="")
    children: list["Node"] = dataclasses.field(metadata=dict(description="The children."), default_factory=list)


@dataclasses.dataclass
class NestedConfiguration:
    """
    A configuration with nested lists.
    """
    thresholds: list[Threshold] = dataclasses.field(
        metadata=dict(description="The thresholds.", category="advanced"), default_factory=list)
    optional_thresholds: typing.Optional[typing.List[Threshold]] = dataclasses.field(
        metadata=dict(description="Maybe thresholds."), default=None)
    nodes: list[Node] = dataclasses.field(metadata=dict(description="The nodes."), default_factory=list)
    name: str = dataclasses.field(metadata=dict(description="A plain parameter."), default="x")


class _Opaque:
    """
    A class Pydantic cannot check, so a parameter of this type has no schema.
    """


@dataclasses.dataclass
class SchemaConfiguration:
    """
    A configuration whose parameters have, or have not, a schema.
    """
    limit: int = dataclasses.field(
        metadata=dict(description="The limit.", validate=Range(min=0, max=10, exclusive=False)), default=1)
    opaque: _Opaque = dataclasses.field(metadata=dict(description="Opaque."), default=None)
    count: "int" = dataclasses.field(metadata=dict(description="The count."), default=0)


class TestRegisterModule(unittest.TestCase):
    """
    A module whose requirements can not be read is reported when it is registered.
    """

    def test_a_requirement_which_can_not_be_read_is_logged_and_the_module_registered(self):
        broken = type("ProcessorModule", (), {"field_requirements": ["(key a with tuple)"], "tag_requirements": []})
        file = types.SimpleNamespace(ProcessorModule=broken)
        saved = dict(data_layer.registered_modules)
        try:
            with self.assertLogs(utils.plugin_interface.logger, level="ERROR") as logs:
                self.assertTrue(utils.plugin_interface.register_module("processors.test.broken_1", file))
        finally:
            registered = data_layer.registered_modules.get("processors.test.broken_1")
            data_layer.registered_modules.clear()
            data_layer.registered_modules.update(saved)
        self.assertIs(registered, broken)
        self.assertIn("field requirements of module 'processors.test.broken_1'", logs.output[0])
        self.assertIn("tuple", logs.output[0])


class TestDescribeParameters(unittest.TestCase):
    """
    The parameter list of a configuration, nested dataclasses included.
    """

    def setUp(self):
        self.parameters = {parameter["key"]: parameter
                           for parameter in utils.plugin_interface.describe_parameters(NestedConfiguration)}
        self.schemas = {parameter["key"]: parameter
                        for parameter in utils.plugin_interface.describe_parameters(SchemaConfiguration)}

    def test_a_plain_parameter_has_no_nested_parameters(self):
        self.assertEqual("x", self.parameters["name"]["default"])
        self.assertNotIn("parameters", self.parameters["name"],
                         "A parameter holding no dataclass must not carry nested parameters.")

    def test_a_list_of_dataclasses_carries_their_parameters(self):
        nested = self.parameters["thresholds"]["parameters"]
        self.assertEqual(["key", "limit"], [parameter["key"] for parameter in nested])
        self.assertEqual({"key": "key", "data_type": "str", "required": True, "category": "basic",
                          "description": "The key.", "secret": False, "default": None, "dynamic": True,
                          "schema": {"type": "string"}}, nested[0])
        self.assertEqual(1.5, nested[1]["default"])
        self.assertEqual("advanced", self.parameters["thresholds"]["category"],
                         "The parameter itself is described as before.")

    def test_the_dataclass_is_found_inside_optional(self):
        nested = self.parameters["optional_thresholds"]["parameters"]
        self.assertEqual(["key", "limit"], [parameter["key"] for parameter in nested])

    def test_a_parameter_carries_its_schema(self):
        self.assertEqual({"maximum": 10, "minimum": 0, "type": "integer"}, self.schemas["limit"]["schema"])

    def test_a_parameter_whose_type_cannot_be_described_has_no_schema(self):
        self.assertNotIn("schema", self.schemas["opaque"])

    def test_the_schema_is_made_from_the_resolved_type(self):
        self.assertEqual({"type": "integer"}, self.schemas["count"]["schema"])

    def test_a_nested_parameter_carries_its_schema(self):
        self.assertEqual({"items": {"additionalProperties": True, "type": "object"}, "type": "array"},
                         self.parameters["thresholds"]["schema"])
        self.assertEqual({"type": "string"}, self.parameters["thresholds"]["parameters"][0]["schema"])

    def test_a_dataclass_holding_itself_ends(self):
        node = self.parameters["nodes"]["parameters"]
        children = next(parameter for parameter in node if parameter["key"] == "children")
        self.assertNotIn("parameters", children,
                         "A class already being described further up must not be described again.")


class TestInstallPluginRequirement(unittest.TestCase):
    """
    Installing a requirement with uv where it is installed, and with pip where it is not or
    where uv fails.

    uv reads neither pip.conf nor PIP_INDEX_URL and brings its own certificates, so a network
    set up for pip alone can fail with uv. The fallback is what keeps such an installation
    installing, which is why it is asserted here.
    """

    UV_BINARY = os.path.join("venv", "bin", "uv")
    """Where the stand-in uv package says its binary is. Nothing runs it: subprocess.run is patched."""

    def setUp(self):
        # Every test here is about a requirement that still has to be installed.
        patcher = mock.patch.object(utils.plugin_interface, "requirement_is_installed",
                                    return_value=(False, "Requirement 'six' is not installed."))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ, {"AUTO_INSTALL": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        # The default installer, whatever the environment the tests run in says.
        os.environ.pop("PACKAGE_INSTALLER", None)
        patcher = mock.patch.object(config, "PACKAGE_INSTALLER", "uv")
        patcher.start()
        self.addCleanup(patcher.stop)
        # A stand-in for the uv package, so the tests do not depend on it being installed.
        self.uv = types.ModuleType("uv")
        self.uv.find_uv_bin = lambda: self.UV_BINARY
        patcher = mock.patch.dict(sys.modules, {"uv": self.uv})
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def install(*outcomes) -> tuple[int, list[list[str]]]:
        """
        Installs 'six==1.17.0' with subprocess.run answering the given outcomes in turn.

        :returns: The return code, and the commands that were run.
        """
        with mock.patch.object(subprocess, "run", side_effect=outcomes) as run:
            return_code = utils.plugin_interface.install_plugin_requirement("six==1.17.0")
        return return_code, [call.args[0] for call in run.call_args_list]

    def test_uv_comes_first_and_installs_into_the_running_interpreter(self):
        """
        Without --python, uv only installs into an activated venv or a .venv, and the Docker
        image's venv is neither.
        """
        self.assertEqual([("uv", [self.UV_BINARY, "pip", "install", "--link-mode", "copy",
                                  "--python", sys.executable, "six==1.17.0"]),
                          ("pip", [sys.executable, "-m", "pip", "install", "six==1.17.0"])],
                         utils.plugin_interface.installer_commands("six==1.17.0"))

    def test_uv_copies_the_files_rather_than_linking_them_out_of_its_cache(self):
        """
        A hard link keeps the permissions of uv's cache, which lies in the profile of the user who installed:
        on an installation several Windows users share, nobody else could read the package.
        """
        command = dict(utils.plugin_interface.installer_commands("six==1.17.0"))["uv"]
        self.assertEqual("copy", command[command.index("--link-mode") + 1])

    def test_pip_alone_without_uv(self):
        with mock.patch.dict(sys.modules, {"uv": None}):  # Makes 'import uv' raise ImportError.
            commands = utils.plugin_interface.installer_commands("six==1.17.0")
        self.assertEqual(["pip"], [installer for installer, _ in commands])

    def test_pip_alone_without_the_uv_binary(self):
        def binary_not_found():
            raise FileNotFoundError("Could not find the uv binary.")

        self.uv.find_uv_bin = binary_not_found
        commands = utils.plugin_interface.installer_commands("six==1.17.0")
        self.assertEqual(["pip"], [installer for installer, _ in commands])

    def test_pip_alone_where_the_setting_says_so(self):
        """
        Where the network is set up for pip only, every installation would otherwise begin with a uv that fails.
        The setting arrives as an environment variable, from the settings file as from anywhere else.
        """
        for value in ("pip", " PIP "):
            with self.subTest(value=value):
                os.environ["PACKAGE_INSTALLER"] = value
                commands = utils.plugin_interface.installer_commands("six==1.17.0")
                self.assertEqual([("pip", [sys.executable, "-m", "pip", "install", "six==1.17.0"])], commands)

    def test_pip_alone_where_the_environment_said_so_at_the_start(self):
        with mock.patch.object(config, "PACKAGE_INSTALLER", "pip"):
            commands = utils.plugin_interface.installer_commands("six==1.17.0")
        self.assertEqual(["pip"], [installer for installer, _ in commands])

    def test_an_empty_setting_is_the_default(self):
        os.environ["PACKAGE_INSTALLER"] = ""  # 'package_installer =' in the settings file.
        commands = utils.plugin_interface.installer_commands("six==1.17.0")
        self.assertEqual(["uv", "pip"], [installer for installer, _ in commands])

    def test_an_unknown_installer_is_reported_and_the_default_is_used(self):
        os.environ["PACKAGE_INSTALLER"] = "conda"
        with self.assertLogs(utils.plugin_interface.logger, level="WARNING") as logs:
            commands = utils.plugin_interface.installer_commands("six==1.17.0")
        self.assertEqual(["uv", "pip"], [installer for installer, _ in commands])
        self.assertIn("conda", "\n".join(logs.output), "The value which was not understood is missing from the log.")

    def test_nothing_is_reinstalled_by_force(self):
        """
        The flag reinstalled the whole dependency tree at the newest versions allowed, which
        could move a package requirements.txt pins.
        """
        for installer, command in utils.plugin_interface.installer_commands("six==1.17.0"):
            with self.subTest(installer=installer):
                self.assertNotIn("--force-reinstall", command)
                self.assertNotIn("--reinstall", command)

    def test_what_uv_installed_is_logged(self):
        """
        uv reports on stderr and leaves stdout empty, so the log is read from stderr.
        """
        with self.assertLogs(utils.plugin_interface.logger, level="INFO") as logs:
            return_code, commands = self.install(
                subprocess.CompletedProcess([], 0, stdout="", stderr="Installed 1 package in 12ms\n + six==1.17.0\n"))
        self.assertEqual(0, return_code)
        self.assertEqual(1, len(commands), "pip ran although uv succeeded.")
        self.assertIn("+ six==1.17.0", "\n".join(logs.output), "What uv installed is missing from the log.")

    def test_a_failing_uv_falls_back_to_pip(self):
        with self.assertLogs(utils.plugin_interface.logger, level="WARNING") as logs:
            return_code, commands = self.install(
                subprocess.CalledProcessError(2, [], stderr="error: invalid peer certificate: UnknownIssuer"),
                subprocess.CompletedProcess([], 0, stdout="Successfully installed six-1.17.0", stderr=""))
        self.assertEqual(0, return_code)
        self.assertEqual([self.UV_BINARY, sys.executable], [command[0] for command in commands])
        self.assertIn("UnknownIssuer", "\n".join(logs.output), "Why uv failed is missing from the log.")

    def test_a_uv_that_cannot_start_falls_back_to_pip(self):
        with self.assertLogs(utils.plugin_interface.logger, level="WARNING") as logs:
            return_code, commands = self.install(
                OSError(8, "Exec format error"),
                subprocess.CompletedProcess([], 0, stdout="Successfully installed six-1.17.0", stderr=""))
        self.assertEqual(0, return_code)
        self.assertEqual([self.UV_BINARY, sys.executable], [command[0] for command in commands])
        self.assertIn("Exec format error", "\n".join(logs.output), "Why uv failed is missing from the log.")

    def test_the_installation_fails_when_every_installer_does(self):
        with self.assertLogs(utils.plugin_interface.logger, level="WARNING") as logs:
            return_code, _ = self.install(
                subprocess.CalledProcessError(1, [], stderr="error: No solution found"),
                subprocess.CalledProcessError(1, [], stderr="ERROR: No matching distribution found"))
        self.assertEqual(1, return_code)
        output = "\n".join(logs.output)
        self.assertIn("No solution found", output, "uv's error is missing from the log.")
        self.assertIn("No matching distribution found", output, "pip's error is missing from the log.")

    @unittest.skipIf(uv is None, "The uv package is not installed.")
    def test_the_installed_uv_binary_runs(self):
        """
        The real package, not the stand-in: its binary is found and starts on this platform.
        """
        result = subprocess.run([uv.find_uv_bin(), "--version"], capture_output=True, text=True, check=True)
        self.assertTrue(result.stdout.startswith("uv "), "Unexpected version output: {0}".format(result.stdout))

    def test_a_requirement_which_is_installed_is_not_installed_again(self):
        with mock.patch.object(utils.plugin_interface, "requirement_is_installed", return_value=(True, "")):
            return_code, commands = self.install()
        self.assertEqual((return_code, commands), (0, []))

    def test_nothing_is_installed_without_auto_install(self):
        os.environ["AUTO_INSTALL"] = "0"
        with self.assertLogs(utils.plugin_interface.logger, level="CRITICAL"):
            return_code, commands = self.install()
        self.assertEqual((return_code, commands), (1, []))

    def test_an_unexpected_error_is_reported(self):
        with mock.patch.object(utils.plugin_interface, "installer_commands", side_effect=RuntimeError("Broken.")), \
                self.assertLogs(utils.plugin_interface.logger, level="ERROR"):
            self.assertEqual(utils.plugin_interface.install_plugin_requirement("six==1.17.0"), 1)


class TestRequirementIsInstalled(unittest.TestCase):
    """
    Whether a requirement of a module is met by what is installed, for every kind of specifier pip knows.
    """

    def test_an_installed_requirement_is_satisfied(self):
        import requests
        for requirement in ("requests", f"requests=={requests.__version__}", "requests>=1.0", "requests>=1.0,<999",
                            "Requests>=1.0"):
            with self.subTest(requirement=requirement):
                satisfied, message = utils.plugin_interface.requirement_is_installed(requirement)
                self.assertTrue(satisfied, message)

    def test_an_installed_requirement_in_another_version_is_not_satisfied(self):
        satisfied, message = utils.plugin_interface.requirement_is_installed("requests<1.0")
        self.assertFalse(satisfied)
        self.assertIn("is not satisfied", message)

    def test_a_requirement_which_is_not_installed_is_not_satisfied(self):
        satisfied, message = utils.plugin_interface.requirement_is_installed("collectu-test-not-installed==1.0")
        self.assertEqual((satisfied, message), (False, "Requirement 'collectu-test-not-installed' is not installed."))

    def test_a_requirement_whose_metadata_can_not_be_read_is_not_satisfied(self):
        """
        importlib.metadata gives None as the version of a package whose METADATA file this user may not read - a
        package another Windows user installed by hard link. No caller expects this function to raise.
        """
        with mock.patch.object(importlib.metadata, "version", return_value=None):
            for requirement in ("requests", "requests>=1.0"):
                with self.subTest(requirement=requirement):
                    satisfied, message = utils.plugin_interface.requirement_is_installed(requirement)
                    self.assertFalse(satisfied)
                    self.assertIn("its metadata can not be read", message)

    def test_a_malformed_requirement_is_not_satisfied(self):
        self.assertEqual(utils.plugin_interface.requirement_is_installed("requests>=>1"),
                         (False, "Malformed requirement string 'requests>=>1'."))

    def test_without_packaging_nothing_is_satisfied(self):
        with mock.patch.object(utils.plugin_interface, "Requirement", None):
            satisfied, message = utils.plugin_interface.requirement_is_installed("requests")
        self.assertFalse(satisfied)
        self.assertIn("'packaging' library is not installed", message)


class TestRequirementWithExtras(unittest.TestCase):
    """
    A requirement with extras (`package[extra]`) is only met if what the extras add is installed as well.
    """

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        patcher = mock.patch.object(sys, "path", [self.folder, *sys.path])
        patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, name: str, version: str, *requires: str):
        """
        Install a package without any code, which only has the metadata an installer writes.

        :param name: The name of the package.
        :param version: Its version.
        :param requires: Its requirements, as in `Requires-Dist`.
        """
        directory = os.path.join(self.folder, "{0}-{1}.dist-info".format(name.replace("-", "_"), version))
        os.mkdir(directory)
        with open(os.path.join(directory, "METADATA"), "w", encoding="utf-8") as file:
            file.write("Metadata-Version: 2.1\nName: {0}\nVersion: {1}\n".format(name, version))
            file.writelines("Requires-Dist: {0}\n".format(requirement) for requirement in requires)

    def assert_met(self, requirement: str):
        satisfied, message = utils.plugin_interface.requirement_is_installed(requirement)
        self.assertTrue(satisfied, message)

    def assert_not_met(self, requirement: str, reason: str):
        satisfied, message = utils.plugin_interface.requirement_is_installed(requirement)
        self.assertFalse(satisfied, message)
        self.assertIn("'{0}'".format(requirement), message)
        self.assertIn(reason, message)

    def test_a_missing_package_of_the_extra_is_noticed(self):
        self.install("collectu-detector", "1.0", 'collectu-trainer>=2; extra == "train"')
        self.assert_met("collectu-detector==1.0")
        self.assert_not_met("collectu-detector[train]==1.0", "'collectu-trainer' is not installed")
        self.install("collectu-trainer", "2.1")
        self.assert_met("collectu-detector[train]==1.0")

    def test_a_package_of_the_extra_in_another_version_is_noticed(self):
        self.install("collectu-detector", "1.0", 'collectu-trainer>=2; extra == "train"')
        self.install("collectu-trainer", "1.9")
        self.assert_not_met("collectu-detector[train]", "'collectu-trainer>=2' is not satisfied (installed: 1.9)")

    def test_one_missing_extra_of_several_is_noticed(self):
        self.install("collectu-detector", "1.0", 'collectu-trainer; extra == "train"', 'collectu-plot; extra == "plot"')
        self.install("collectu-trainer", "1.0")
        self.assert_met("collectu-detector[train]")
        self.assert_not_met("collectu-detector[train,plot]", "'collectu-plot' is not installed")

    def test_the_extras_of_a_package_of_the_extra_count_as_well(self):
        self.install("collectu-detector", "1.0", 'collectu-metrics[boxes]; extra == "train"')
        self.install("collectu-metrics", "1.0", 'collectu-boxes; extra == "boxes"')
        self.assert_not_met("collectu-detector[train]", "'collectu-boxes' is not installed")

    def test_extras_naming_each_other_are_followed_once(self):
        self.install("collectu-detector", "1.0", 'collectu-detector[train]; extra == "all"',
                     'collectu-detector[all]; extra == "train"', 'collectu-trainer; extra == "train"')
        self.assert_not_met("collectu-detector[all]", "'collectu-trainer' is not installed")
        self.install("collectu-trainer", "1.0")
        self.assert_met("collectu-detector[all]")

    def test_only_what_the_extra_adds_on_this_system_counts(self):
        """
        What a package always requires was installed along with it, and an installer skips what is meant for another
        system. An extra the package does not have adds nothing: pip installs the package and only warns.
        """
        self.install("collectu-detector", "1.0", "collectu-base", 'collectu-old; python_version < "3"',
                     'collectu-ancient; python_version < "3" and extra == "train"')
        self.assert_met("collectu-detector[train]")
        self.assert_met("collectu-detector[unknown]")

    def test_an_extra_is_found_however_it_is_written(self):
        self.install("collectu-detector", "1.0", 'collectu-trainer; extra == "full-train"')
        self.assert_not_met("collectu-detector[Full_Train]", "'collectu-trainer' is not installed")


class TestModuleRegistry(helpers.GlobalStateTestCase):
    """
    The classes a module file provides are registered by the name a configuration uses for them.
    """

    def test_an_input_file_provides_up_to_three_modules(self):
        module = types.SimpleNamespace(InputModule="input", VariableModule="variable", TagModule="tag")
        self.assertEqual(utils.plugin_interface.module_registry_entries("inputs.opc_ua.client_1", module),
                         [("inputs.opc_ua.client_1", "input"),
                          ("inputs.opc_ua.client_1.variable", "variable"),
                          ("inputs.opc_ua.client_1.tag", "tag")])

    def test_only_the_classes_a_file_has_are_registered(self):
        module = types.SimpleNamespace(VariableModule="variable", OutputModule="output")
        self.assertEqual(utils.plugin_interface.module_registry_entries("inputs.general.random_1", module),
                         [("inputs.general.random_1.variable", "variable")])

    def test_output_and_processor_files_provide_one_module(self):
        module = types.SimpleNamespace(OutputModule="output", ProcessorModule="processor")
        self.assertEqual(utils.plugin_interface.module_registry_entries("outputs.general.logger_1", module),
                         [("outputs.general.logger_1", "output")])
        self.assertEqual(utils.plugin_interface.module_registry_entries("processors.general.filter_1", module),
                         [("processors.general.filter_1", "processor")])

    def test_files_of_another_kind_provide_nothing(self):
        module = types.SimpleNamespace(OutputModule="output")
        self.assertEqual(utils.plugin_interface.module_registry_entries("base.base", module), [])
        self.assertFalse(utils.plugin_interface.register_module("base.base", module))
        self.assertEqual(data_layer.registered_modules, {})

    def test_the_entries_are_registered(self):
        self.assertTrue(utils.plugin_interface.register_module("outputs.general.logger_1",
                                                               types.SimpleNamespace(OutputModule="output")))
        self.assertEqual(data_layer.registered_modules, {"outputs.general.logger_1": "output"})


class TestModuleDescriptions(helpers.GlobalStateTestCase):
    """
    What the editor learns about the installed modules: their parameters, their requirements and whether they can be
    installed here.
    """

    def setUp(self):
        super().setUp()
        data_layer.registered_modules.update(helpers.MODULES)

    @staticmethod
    def _describe(name: str, **filters) -> dict:
        return next(module for module in utils.plugin_interface.get_all_modules(**filters)
                    if module["module_name"] == name)

    def test_every_module_is_described_with_its_type(self):
        types_by_name = {module["module_name"]: module["module_type"]
                         for module in utils.plugin_interface.get_all_modules()}
        self.assertEqual(types_by_name, {"inputs.test.client_1": "input", "inputs.test.client_1.variable": "input",
                                         "inputs.test.client_1.tag": "input", "inputs.test.source_1.variable": "input",
                                         "processors.test.multiplier_1": "processor",
                                         "outputs.test.collector_1": "output", "outputs.test.buffer_1": "output"})

    def test_the_modules_are_filtered_by_type(self):
        for flag, prefix in (("inputs", "inputs."), ("outputs", "outputs."), ("processors", "processors.")):
            with self.subTest(filter=flag):
                names = [module["module_name"] for module in utils.plugin_interface.get_all_modules(**{flag: True})]
                self.assertTrue(names)
                self.assertTrue(all(name.startswith(prefix) for name in names), names)

    def test_the_parameters_are_described(self):
        parameters = {parameter["key"]: parameter
                      for parameter in self._describe("processors.test.multiplier_1")["parameters"]}
        self.assertEqual(parameters["factor"], {"key": "factor", "data_type": "int", "required": False,
                                                "category": "basic", "description": "The factor.", "secret": False,
                                                "default": 2, "dynamic": True, "schema": {"type": "integer"}})
        self.assertEqual((parameters["links"]["data_type"], parameters["links"]["default"],
                          parameters["links"]["category"]), ("list[str]", [], "general"))
        self.assertTrue(parameters["module_name"]["required"])

    def test_what_is_particular_to_a_module_type_is_described(self):
        self.assertTrue(self._describe("outputs.test.buffer_1")["can_be_buffer"])
        self.assertFalse(self._describe("outputs.test.collector_1")["can_be_buffer"])
        processor = self._describe("processors.test.multiplier_1")
        self.assertEqual((processor["field_requirements"], processor["tag_requirements"]),
                         (["(key value with number)"], []))
        self.assertNotIn("can_be_buffer", processor)

    def test_the_documentation_is_rendered(self):
        description = self._describe("outputs.test.collector_1")
        self.assertEqual(description["documentation"], helpers.__doc__)
        if markdown is not None:
            self.assertIn("<p>", description["documentation_html"])

    def test_a_module_of_an_unknown_type_is_left_out(self):
        data_layer.registered_modules["helpers.test_1"] = helpers.Collector
        with self.assertLogs(utils.plugin_interface.logger, level="ERROR"):
            names = [module["module_name"] for module in utils.plugin_interface.get_all_modules()]
        self.assertNotIn("helpers.test_1", names)

    def test_the_requirement_status_says_whether_a_module_can_be_imported(self):
        class Missing(helpers.Collector):
            third_party_requirements = ["collectu-test-missing==1.0", "requests"]

            @classmethod
            def import_third_party_requirements(cls) -> bool:
                raise ImportError("No module named 'collectu_test_missing'")

        data_layer.registered_modules = data_layer.ModuleRegistry({"outputs.test.collector_1": helpers.Collector,
                                                                   "outputs.test.missing_1": Missing})

        self.assertEqual(utils.plugin_interface.get_plugin_requirement_status(),
                         [{"name": "outputs.test.collector_1", "description": "An output of the tests.",
                           "requirements": [], "installed": True},
                          {"name": "outputs.test.missing_1", "description": "An output of the tests.",
                           "requirements": ["collectu-test-missing==1.0", "requests"], "installed": False}])
        self.assertEqual(utils.plugin_interface.get_list_of_all_module_requirements(),
                         ["collectu-test-missing==1.0", "requests"])

    def test_a_module_whose_requirements_fail_to_load_otherwise_is_not_installed(self):
        """
        pyads, for one, raises an OSError on import where the TwinCAT ADS library it wraps is missing. Such a module
        must not take the whole listing down, which is why it comes first here.
        """
        class Broken(helpers.Collector):
            third_party_requirements = ["pyads"]

            @classmethod
            def import_third_party_requirements(cls) -> bool:
                raise FileNotFoundError("Could not find module 'TcAdsDll.dll'.")

        data_layer.registered_modules = data_layer.ModuleRegistry({"outputs.test.broken_1": Broken,
                                                                   "outputs.test.collector_1": helpers.Collector})

        with self.assertLogs(utils.plugin_interface.logger, level="WARNING") as logs:
            status = utils.plugin_interface.get_plugin_requirement_status()
        self.assertEqual([(module["name"], module["installed"]) for module in status],
                         [("outputs.test.broken_1", False), ("outputs.test.collector_1", True)])
        self.assertIn("TcAdsDll.dll", "\n".join(logs.output), "Why the requirements failed is missing from the log.")

    def test_the_requirements_of_all_modules_are_listed_once_and_sorted(self):
        data_layer.registered_modules = data_layer.ModuleRegistry({
            "outputs.a_1": types.SimpleNamespace(third_party_requirements=["b==1", "A>=2"]),
            "outputs.b_1": types.SimpleNamespace(third_party_requirements=["b==1", "a"])})
        self.assertEqual(utils.plugin_interface.get_list_of_all_module_requirements(), ["a", "A>=2", "b==1"])


OUTPUT_MODULE = '''"""
An output module of the tests.
"""
from modules.base.outputs.base import AbstractOutputModule


class OutputModule(AbstractOutputModule):
    description = "{description}"

    def _run(self, data):
        pass
'''
"""The code of a module file, as it is downloaded from the hub."""

INPUT_MODULE = '''"""
An input module of the tests, with its variable and tag module.
"""
from modules.base.inputs.base import AbstractInputModule, AbstractTagModule, AbstractVariableModule


class InputModule(AbstractInputModule):
    pass


class VariableModule(AbstractVariableModule):
    pass


class TagModule(AbstractTagModule):
    def _run(self):
        return {}
'''


class _ModuleFolderTestCase(helpers.GlobalStateTestCase):
    """
    Runs each test with a module folder of its own: src/modules of a directory laid out like a checkout, whose
    packages are found as the modules package's, in place of the checkout's. What the test imports is forgotten
    afterwards.
    """

    def setUp(self):
        super().setUp()
        self.root = self.enter_app_directory()
        self.folder = os.path.join(self.root, "src", "modules")
        os.makedirs(self.folder)

        patcher = mock.patch.dict(sys.modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in list(sys.modules):
            if name.startswith(("modules.inputs", "modules.outputs", "modules.processors", "modules.custom")):
                del sys.modules[name]

        saved_path, saved_modules_path = list(sys.path), list(modules.__path__)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), saved_path))
        self.addCleanup(lambda: modules.__path__.__setitem__(slice(None), saved_modules_path))
        # The test's folder alone: the checkout's own module folder holds whatever modules are installed there (it is
        # git-ignored), which would be loaded and listed along with the ones of the test. The base classes the test
        # modules subclass stay importable, as helpers imported them already and they are found in sys.modules.
        modules.__path__[:] = [self.folder]
        os.environ.pop("CUSTOM_MODULE_FOLDER", None)

    def write(self, path: str, code: str) -> str:
        """
        Write a module file and the __init__.py of each package on the way to it.

        :param path: The path below the module folder.
        :param code: The code.
        :returns: The path of the file.
        """
        file = os.path.join(self.folder, path)
        directory = os.path.dirname(file)
        while directory != self.folder:
            os.makedirs(directory, exist_ok=True)
            open(os.path.join(directory, "__init__.py"), "a").close()
            directory = os.path.dirname(directory)
        with open(file, "w", encoding="utf-8") as handle:
            handle.write(code)
        importlib.invalidate_caches()
        return file


class TestLoadModules(_ModuleFolderTestCase):
    """
    The modules of the custom module folder are loaded after the others, and win over them.
    """

    def setUp(self):
        super().setUp()
        os.environ["CUSTOM_MODULE_FOLDER"] = "custom"
        self.write("custom/outputs/test/collector_1.py", OUTPUT_MODULE.format(description="Custom."))

    def test_the_modules_of_the_custom_module_folder_are_registered(self):
        utils.plugin_interface.load_modules()
        self.assertEqual(data_layer.registered_modules["outputs.test.collector_1"].description, "Custom.")

    def test_an_input_file_registers_its_variable_and_tag_modules(self):
        self.write("custom/inputs/test/client_1.py", INPUT_MODULE)
        utils.plugin_interface.load_modules()
        self.assertEqual(sorted(name for name in data_layer.registered_modules if name.startswith("inputs.")),
                         ["inputs.test.client_1", "inputs.test.client_1.tag", "inputs.test.client_1.variable"])

    def test_a_module_in_a_folder_written_in_capitals_is_registered_in_lower_case(self):
        self.write("inputs/Test/Client_1.py", INPUT_MODULE)
        self.write("custom/outputs/Test/Other_1.py", OUTPUT_MODULE.format(description="Other."))

        utils.plugin_interface.load_modules()

        self.assertEqual(sorted(name for name in data_layer.registered_modules if "test.client_1" in name
                                or "test.other_1" in name),
                         ["inputs.test.client_1", "inputs.test.client_1.tag", "inputs.test.client_1.variable",
                          "outputs.test.other_1"])
        self.assertEqual(data_layer.registered_modules["Outputs.Test.Other_1"].description, "Other.")

    def test_a_custom_module_wins_over_one_of_the_same_name(self):
        data_layer.registered_modules["outputs.test.collector_1"] = helpers.Collector
        with self.assertLogs(utils.plugin_interface.logger, level="WARNING") as logs:
            utils.plugin_interface.load_modules()
        self.assertEqual(data_layer.registered_modules["outputs.test.collector_1"].description, "Custom.")
        self.assertIn("is now overwritten with the one in your custom module folder", "\n".join(logs.output))

    def test_a_module_which_can_not_be_imported_does_not_stop_the_others(self):
        self.write("custom/outputs/test/broken_1.py", "def broken(:\n")
        with self.assertLogs(utils.plugin_interface.logger, level="WARNING") as logs:
            utils.plugin_interface.load_modules()
        self.assertIn("outputs.test.collector_1", data_layer.registered_modules)
        self.assertNotIn("outputs.test.broken_1", data_layer.registered_modules)
        self.assertIn("broken_1", "\n".join(logs.output))

    def test_only_the_module_types_of_the_custom_module_folder_are_imported(self):
        # A test of a module imports what it needs to run, which the app does not have to have.
        self.write("custom/tests/test_collector_1.py", "import a_package_the_app_does_not_have\n")
        self.write("custom/helpers.py", "# No module.\n")
        with self.assertNoLogs(utils.plugin_interface.logger, level="WARNING"):
            utils.plugin_interface.load_modules()
        self.assertIn("outputs.test.collector_1", data_layer.registered_modules)
        self.assertNotIn("modules.custom.helpers", sys.modules)

    def test_only_the_module_types_of_the_module_folder_are_imported(self):
        self.write("outputs/test/installed_1.py", OUTPUT_MODULE.format(description="Installed."))
        self.write("scripts/update.py", "import a_package_the_app_does_not_have\n")
        with self.assertNoLogs(utils.plugin_interface.logger, level="WARNING"):
            utils.plugin_interface.load_modules()
        self.assertEqual(data_layer.registered_modules["outputs.test.installed_1"].description, "Installed.")

    def test_without_a_custom_module_folder_none_is_loaded(self):
        os.environ.pop("CUSTOM_MODULE_FOLDER")
        self.assertIsNone(utils.plugin_interface.get_custom_module_folder())
        utils.plugin_interface.load_modules()
        self.assertNotIn("outputs.test.collector_1", data_layer.registered_modules)

    def test_a_custom_module_folder_which_does_not_exist_is_ignored(self):
        os.environ["CUSTOM_MODULE_FOLDER"] = "missing"
        self.assertIsNone(utils.plugin_interface.get_custom_module_folder())


class TestModuleFiles(_ModuleFolderTestCase):
    """
    Writing a module file, as it is downloaded from the hub, and listing the module files there are.
    """

    def test_a_module_is_written_imported_and_registered(self):
        code = OUTPUT_MODULE.format(description="Downloaded.")
        utils.plugin_interface.write_module_to_file(module_name="outputs.test.collector_1", code=code)

        with open(os.path.join(self.folder, "outputs", "test", "collector_1.py"), encoding="utf-8") as file:
            self.assertEqual(file.read(), code)
        for package in ("outputs", os.path.join("outputs", "test")):
            self.assertTrue(os.path.isfile(os.path.join(self.folder, package, "__init__.py")), package)
        self.assertEqual(data_layer.registered_modules["outputs.test.collector_1"].description, "Downloaded.")

    def test_a_new_version_replaces_the_one_imported_before(self):
        for description in ("First.", "Second."):
            with self.assertLogs(utils.plugin_interface.logger, level="INFO"):
                utils.plugin_interface.write_module_to_file(module_name="outputs.test.collector_1",
                                                            code=OUTPUT_MODULE.format(description=description))
        self.assertEqual(data_layer.registered_modules["outputs.test.collector_1"].description, "Second.")

    def test_a_file_is_only_written_if_asked(self):
        utils.plugin_interface.write_module_to_file(module_name="outputs.test.collector_1", code="# Code.\n",
                                                    import_module=False)
        self.assertTrue(os.path.isfile(os.path.join(self.folder, "outputs", "test", "collector_1.py")))
        self.assertEqual(data_layer.registered_modules, {})

    def test_a_module_of_an_unknown_type_is_not_written(self):
        with self.assertRaises(Exception):
            utils.plugin_interface.write_module_to_file(module_name="helpers.test_1", code="# Code.\n")
        self.assertEqual(os.listdir(self.folder), [])

    def test_a_name_which_is_a_path_is_refused(self):
        """
        It would lead out of the modules folder.
        """
        outside = os.path.join(self.root, "outside")
        existing = os.path.join(self.root, "existing.py")
        with open(existing, "w", encoding="utf-8") as file:
            file.write("# Not a module.\n")
        for name in (f"outputs.{outside}", f"outputs.{outside}/new_1", f"outputs.{existing[:-len('.py')]}",
                     "outputs.test/collector_1", "outputs.test..collector_1", "outputs."):
            for custom_folder in ("", "custom"):
                with self.subTest(name=name, custom_folder=custom_folder):
                    os.environ["CUSTOM_MODULE_FOLDER"] = custom_folder
                    with self.assertRaisesRegex(ValueError, "module name"):
                        utils.plugin_interface.write_module_to_file(module_name=name, code="# Code.\n",
                                                                    import_module=False)
        self.assertFalse(os.path.exists(outside + ".py") or os.path.exists(outside))
        self.assertFalse(os.path.exists(os.path.join(self.folder, "outputs")))
        with open(existing, encoding="utf-8") as file:
            self.assertEqual(file.read(), "# Not a module.\n")

    def test_a_module_of_the_custom_module_folder_is_updated_there(self):
        os.environ["CUSTOM_MODULE_FOLDER"] = "custom"
        custom = self.write("custom/outputs/test/collector_1.py", "# Old code.\n")

        utils.plugin_interface.write_module_to_file(module_name="outputs.test.collector_1", code="# New code.\n",
                                                    import_module=False)

        with open(custom, encoding="utf-8") as file:
            self.assertEqual(file.read(), "# New code.\n")
        self.assertFalse(os.path.exists(os.path.join(self.folder, "outputs")))

    def test_the_module_files_are_listed_by_module_name(self):
        os.environ["CUSTOM_MODULE_FOLDER"] = "custom"
        self.write("outputs/test/collector_1.py", "# An output.\n")
        self.write("custom/processors/test/multiplier_1.py", "# A processor.\n")
        self.write("custom/helpers.py", "# No module.\n")

        files = utils.plugin_interface.get_all_module_files()
        self.assertEqual(list(files), ["outputs.test.collector_1"])
        self.assertEqual(files["outputs.test.collector_1"]["code"], "# An output.\n")

        custom_files = utils.plugin_interface.get_all_custom_module_files()
        self.assertEqual(list(custom_files), ["processors.test.multiplier_1"])
        self.assertEqual(custom_files["processors.test.multiplier_1"]["code"], "# A processor.\n")

    def test_a_module_named_in_another_case_is_written_in_lower_case(self):
        utils.plugin_interface.write_module_to_file(module_name="Outputs.Test.Collector_1", code="# Code.\n",
                                                    import_module=False)

        self.assertIn("outputs", os.listdir(self.folder))
        self.assertIn("test", os.listdir(os.path.join(self.folder, "outputs")))
        self.assertIn("collector_1.py", os.listdir(os.path.join(self.folder, "outputs", "test")))

    def test_an_existing_file_named_in_another_case_is_updated(self):
        """
        Rather than a second file next to it, which would register the same module once more.
        """
        os.environ["CUSTOM_MODULE_FOLDER"] = "custom"
        custom = self.write("custom/outputs/Test/Collector_1.py", "# Old code.\n")

        utils.plugin_interface.write_module_to_file(module_name="outputs.test.collector_1", code="# New code.\n",
                                                    import_module=False)

        with open(custom, encoding="utf-8") as file:
            self.assertEqual(file.read(), "# New code.\n")
        self.assertEqual([name for name in os.listdir(os.path.dirname(custom)) if name != "__init__.py"],
                         ["Collector_1.py"])
        self.assertFalse(os.path.exists(os.path.join(self.folder, "outputs")))

    def test_module_files_are_listed_by_their_module_name_in_lower_case(self):
        os.environ["CUSTOM_MODULE_FOLDER"] = "custom"
        self.write("outputs/Test/Collector_1.py", "# An output.\n")
        self.write("custom/processors/Test/Multiplier_1.py", "# A processor.\n")

        self.assertEqual(list(utils.plugin_interface.get_all_module_files()), ["outputs.test.collector_1"])
        self.assertEqual(list(utils.plugin_interface.get_all_custom_module_files()), ["processors.test.multiplier_1"])

    def test_without_a_custom_module_folder_there_are_no_custom_module_files(self):
        os.environ.pop("CUSTOM_MODULE_FOLDER", None)
        self.assertEqual(utils.plugin_interface.get_all_custom_module_files(), {})


if __name__ == "__main__":
    unittest.main()
