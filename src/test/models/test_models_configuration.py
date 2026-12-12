"""
The configuration models every module configuration derives from: their defaults, their validation, and the
environment variables they resolve.
"""
import os
import unittest
from dataclasses import dataclass, field
from typing import Any, Optional, Union
from unittest import mock

# Internal imports.
import models
from models.validations import ValidationError


@dataclass
class _Configuration(models.ProcessorModule):
    """
    The configuration of a module with a parameter of each kind.
    """
    host: str = field(
        metadata=dict(description="The host.",
                      required=False),
        default="localhost")
    port: int = field(
        metadata=dict(description="The port.",
                      required=False),
        default=4840)
    timeout: float = field(
        metadata=dict(description="The timeout in seconds.",
                      required=False),
        default=1.0)
    secure: bool = field(
        metadata=dict(description="Connect securely.",
                      required=False),
        default=False)
    nodes: list[str] = field(
        metadata=dict(description="The nodes.",
                      required=False),
        default_factory=list)
    topic: str = field(
        metadata=dict(description="The topic.",
                      required=False,
                      dynamic=True),
        default="${local.measurement}")


@dataclass
class _Union(models.ProcessorModule):
    """
    The configuration of a module with parameters of a union of types.
    """
    default_value: Union[str, bool, int, float, list] = field(
        metadata=dict(description="The default value.",
                      required=False),
        default=0)
    label: Optional[str] = field(
        metadata=dict(description="The label.",
                      required=False),
        default=None)


@dataclass
class _Any(models.ProcessorModule):
    """
    The configuration of a module with a parameter of any type.
    """
    value: Any = field(
        metadata=dict(description="Anything.",
                      required=False),
        default=None)


def _module(**parameters) -> _Configuration:
    return _Configuration(**{"id": "module", "module_name": "processors.test.module_1", **parameters})


class TestDefaults(unittest.TestCase):
    """
    What a module configuration holds for the parameters a configuration leaves out.
    """

    def test_a_module_needs_nothing_but_its_id_and_name(self):
        module = models.Module(id="module", module_name="inputs.test.client_1")
        self.assertEqual((module.version, module.active, module.name, module.description, module.panel,
                          module.x, module.y, module.start_priority),
                         (0, True, "", "", "panel-1", 0, 0, 0))

    def test_the_defaults_of_each_module_type(self):
        processor = models.ProcessorModule(id="processor", module_name="processors.test.module_1")
        self.assertEqual((processor.links, processor.latest_data_only, processor.worker_count), ([], False, 1))
        tag = models.TagModule(id="tag", module_name="inputs.test.client_1.tag")
        self.assertEqual((tag.is_tag, tag.is_field, tag.replace_existing, tag.links, tag.latest_data_only,
                          tag.worker_count), (False, True, False, [], False, 1))
        variable = models.VariableModule(id="variable", module_name="inputs.test.client_1.variable")
        self.assertEqual((variable.measurement, variable.links), ("test", []))
        output = models.OutputModule(id="output", module_name="outputs.test.collector_1")
        self.assertEqual((output.buffered, output.is_buffer, output.latest_data_only), (False, False, False))

    def test_input_and_output_modules_have_no_links(self):
        """
        An input module holds what its variable and tag modules use, and an output module is where the data ends.
        """
        self.assertFalse(hasattr(models.InputModule(id="input", module_name="inputs.test.client_1"), "links"))
        self.assertFalse(hasattr(models.OutputModule(id="output", module_name="outputs.test.collector_1"), "links"))

    def test_the_module_name_is_written_in_lower_case(self):
        """
        Module names are not case sensitive, so they are written one way: as the modules are registered.
        """
        module = models.Module(id="module", module_name="Inputs.Test.Client_1")
        self.assertEqual(module.module_name, "inputs.test.client_1")

    def test_a_list_default_is_not_shared_between_modules(self):
        first, second = _module(id="first"), _module(id="second")
        first.links.append("target")
        first.nodes.append("ns=2;i=1")
        self.assertEqual((second.links, second.nodes), ([], []))

    def test_each_module_gets_an_id_of_its_own(self):
        """
        The default id was drawn once, as the models were imported, so all modules without an id shared it and the
        configuration reported their ids as not unique.
        """
        first, second = (models.Module(module_name="inputs.test.client_1") for _ in range(2))
        self.assertNotEqual(first.id, second.id)
        self.assertRegex(first.id, "^[a-z0-9]{19}$")


class TestValidation(unittest.TestCase):
    """
    A module configuration is validated as it is created.
    """

    def test_the_panel_is_any_name(self):
        for panel in ("panel-1", "panel-6", "Presse"):
            self.assertEqual(_module(panel=panel).panel, panel)

    def test_the_start_priority_may_be_negative(self):
        # A negative priority starts a module after the ones without (0), and places its card after theirs.
        self.assertEqual(_module(start_priority=0).start_priority, 0)
        self.assertEqual(_module(start_priority=-1).start_priority, -1)

    def test_values_are_converted_to_the_type_of_their_parameter(self):
        module = _module(port="502", timeout="1.5", nodes=[1, 2], start_priority="3", x=10.0)
        self.assertEqual((module.port, module.timeout, module.nodes, module.start_priority, module.x),
                         (502, 1.5, ["1", "2"], 3, 10))

    def test_a_value_which_can_not_be_converted_is_reported(self):
        with self.assertRaises(ValidationError) as raised:
            _module(port="five hundred")
        self.assertEqual(len(raised.exception.args[0]), 1)
        self.assertIn("Expected field port to be of type <class 'int'>", raised.exception.args[0][0])

    def test_all_errors_are_reported_at_once(self):
        with self.assertRaises(ValidationError) as raised:
            _module(port="five hundred", timeout="slow")
        self.assertEqual(len(raised.exception.args[0]), 2)

    def test_a_missing_required_number_is_reported(self):
        @dataclass
        class Required(models.OutputModule):
            port: int = field(
                metadata=dict(description="The port.",
                              required=True),
                default=None)

        with self.assertRaises(ValidationError) as raised:
            Required(id="output", module_name="outputs.test.collector_1")
        self.assertEqual(raised.exception.args[0], ["Missing value for field port (The port.)."])

    def test_a_missing_required_text_is_reported(self):
        """
        Read as its type, a missing text became 'None', which passed the validation, and the module started with the
        host 'None'.
        """
        @dataclass
        class Required(models.InputModule):
            host: str = field(
                metadata=dict(description="The host.",
                              required=True),
                default=None)

        with self.assertRaises(ValidationError) as raised:
            Required(id="input", module_name="inputs.test.client_1")
        self.assertEqual(raised.exception.args[0], ["Missing value for field host (The host.)."])

    def test_the_module_name_is_required(self):
        with self.assertRaises(ValidationError) as raised:
            models.Module(id="module")
        self.assertEqual(raised.exception.args[0], ["Missing value for field module_name (The name of the module.)."])

    def test_an_optional_text_without_a_value_stays_none(self):
        self.assertIsNone(_module(host=None).host)

    def test_a_text_becomes_a_boolean_by_what_it_says(self):
        """
        bool() makes every text but the empty one True, 'false' included. A parameter of the module itself is
        converted as it is read, an inherited one (active) by the validation.
        """
        for text, expected in (("true", True), ("Yes", True), ("1", True), ("on", True),
                               ("false", False), ("No", False), ("0", False), ("OFF", False), ("", False)):
            with self.subTest(text=text):
                self.assertIs(_module(secure=text).secure, expected)
                self.assertIs(_module(active=text).active, expected)

    def test_a_text_which_is_no_boolean_is_reported(self):
        for parameter in ("secure", "active"):
            with self.subTest(parameter=parameter):
                with self.assertRaises(ValidationError) as raised:
                    _module(**{parameter: "maybe"})
                self.assertIn(f"Expected field {parameter} to be of type <class 'bool'>", raised.exception.args[0][0])


class TestReadingParameters(unittest.TestCase):
    """
    A parameter is read as validation stored it, with the type of its field - the parameters every module inherits
    (id, name, ...) as well as its own.
    """

    def test_an_inherited_text_parameter_stays_a_text(self):
        """
        They were converted by what their text looked like when read: the name '2024' became the number 2024, and the
        id '123' the number 123, which no link found.
        """
        module = _module(id="123", name="2024", description="[1, 2]", panel="1e3")
        self.assertEqual((module.id, module.name, module.description, module.panel), ("123", "2024", "[1, 2]", "1e3"))

    def test_an_inherited_number_is_stored_as_one(self):
        module = _module(start_priority="5", worker_count="3", x="12")
        self.assertEqual((module.start_priority, module.worker_count, module.x), (5, 3, 12))
        self.assertEqual((module.__dict__["start_priority"], module.__dict__["worker_count"]), (5, 3))

    def test_a_parameter_is_stored_with_the_type_of_its_field(self):
        module = _module(port="502", timeout="2.5", secure="true", nodes="['a', 'b']")
        self.assertEqual({name: module.__dict__[name] for name in ("port", "timeout", "secure", "nodes")},
                         {"port": 502, "timeout": 2.5, "secure": True, "nodes": ["a", "b"]})

    def test_a_text_for_a_union_with_other_types_is_read_as_one_of_them(self):
        """
        The OPC UA server creates a variable of the type of its default value: '0' has to be the number 0.
        """
        for text, expected in (("0", 0), ("1.5", 1.5), ("True", True), ("[1, 2]", [1, 2]), ("on", "on"),
                               ("None", "None"), ("{'a': 1}", "{'a': 1}")):
            with self.subTest(text=text):
                module = _Union(id="module", module_name="processors.test.module_1", default_value=text)
                self.assertEqual(module.default_value, expected)
                self.assertIs(type(module.default_value), type(expected))

    def test_a_text_for_an_optional_text_stays_a_text(self):
        module = _Union(id="module", module_name="processors.test.module_1", label="2024")
        self.assertEqual(module.label, "2024")

    def test_a_list_parameter_is_the_stored_list(self):
        module = _module(links=["a", "b"])
        self.assertIs(module.links, module.__dict__["links"])


class TestEnvironmentVariables(unittest.TestCase):
    """
    '${env.NAME}' in a parameter is replaced by that environment variable whenever the parameter is read, which keeps
    a secret out of the configuration.
    """

    def setUp(self):
        # The variables a test sets are removed again afterward.
        patcher = mock.patch.dict(os.environ, {"COLLECTU_TEST_HOST": "10.0.0.1", "COLLECTU_TEST_PORT": "502",
                                               "COLLECTU_TEST_NODES": "", "COLLECTU_TEST_ANY": ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_parameter_is_replaced_by_the_environment_variable(self):
        self.assertEqual(_module(host="${env.COLLECTU_TEST_HOST}").host, "10.0.0.1")

    def test_the_value_takes_the_type_of_the_parameter(self):
        self.assertEqual(_module(port="${env.COLLECTU_TEST_PORT}").port, 502)

    def test_a_boolean_takes_what_the_variable_says(self):
        """
        bool() made 'false' and '0' True, so a module could not be switched off with an environment variable.
        """
        for text, expected in (("false", False), ("0", False), ("true", True), ("1", True)):
            with self.subTest(text=text):
                os.environ["COLLECTU_TEST_ENABLED"] = text
                self.assertIs(_module(secure="${env.COLLECTU_TEST_ENABLED}").secure, expected)
                self.assertIs(_module(active="${env.COLLECTU_TEST_ENABLED}").active, expected)

    def test_a_variable_for_a_union_is_read_as_one_of_its_types(self):
        module = _Union(id="module", module_name="processors.test.module_1",
                        default_value="${env.COLLECTU_TEST_PORT}", label="${env.COLLECTU_TEST_PORT}")
        self.assertEqual((module.default_value, module.label), (502, "502"))

    def test_a_list_takes_the_variable_as_a_list(self):
        os.environ["COLLECTU_TEST_NODES"] = "['ns=2;i=1', 'ns=2;i=2']"
        self.assertEqual(_module(nodes="${env.COLLECTU_TEST_NODES}").nodes, ["ns=2;i=1", "ns=2;i=2"])
        os.environ["COLLECTU_TEST_NODES"] = "ns=2;i=1"
        self.assertEqual(_module(nodes="${env.COLLECTU_TEST_NODES}").nodes, ["ns=2;i=1"])

    def test_a_parameter_of_any_type_reads_the_variable_as_a_literal(self):
        os.environ["COLLECTU_TEST_ANY"] = "5"
        module = _Any(id="m", module_name="processors.test.module_1", value="${env.COLLECTU_TEST_ANY}")
        self.assertEqual(module.value, 5)

    def test_variables_inside_a_text_are_replaced(self):
        module = _module(host="opc.tcp://${env.COLLECTU_TEST_HOST}:${env.COLLECTU_TEST_PORT}")
        self.assertEqual(module.host, "opc.tcp://10.0.0.1:502")

    def test_the_variable_is_read_whenever_the_parameter_is(self):
        module = _module(host="${env.COLLECTU_TEST_HOST}")
        os.environ["COLLECTU_TEST_HOST"] = "10.0.0.2"
        self.assertEqual(module.host, "10.0.0.2")

    def test_the_configuration_keeps_naming_the_variable(self):
        """
        The value is read, but not stored: a secret given as ${env.PASSWORD} stays out of the configuration the api
        shows, also for a parameter whose value is converted.
        """
        module = _module(host="${env.COLLECTU_TEST_HOST}", port="${env.COLLECTU_TEST_PORT}")
        self.assertEqual((module.host, module.port), ("10.0.0.1", 502))
        self.assertEqual((module.__dict__["host"], module.__dict__["port"]),
                         ("${env.COLLECTU_TEST_HOST}", "${env.COLLECTU_TEST_PORT}"))

    def test_a_variable_which_is_no_number_is_reported(self):
        os.environ["COLLECTU_TEST_PORT"] = "none"
        with self.assertRaises(ValidationError):
            _module(port="${env.COLLECTU_TEST_PORT}")

    def test_an_unset_variable_is_left_as_it_is(self):
        self.assertEqual(_module(host="${env.COLLECTU_TEST_UNSET}").host, "${env.COLLECTU_TEST_UNSET}")

    def test_a_reference_to_another_module_is_left_as_it_is(self):
        """
        Only environment variables are resolved here. The data of other modules is resolved by the module, with _dyn.
        """
        self.assertEqual(_module(host="${other.host}").host, "${other.host}")

    def test_a_dynamic_parameter_is_left_to_the_module(self):
        """
        Its value can depend on the data object being processed, so the module resolves it itself, with _dyn.
        """
        self.assertEqual(_module(topic="${env.COLLECTU_TEST_HOST}").topic, "${env.COLLECTU_TEST_HOST}")


if __name__ == '__main__':
    unittest.main()
