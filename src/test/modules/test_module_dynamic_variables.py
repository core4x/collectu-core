"""
Dynamic variables: '${env.NAME}', '${local.key}' and '${module_id.key}' in a parameter, resolved by a module with
AbstractModule.dyn_parameter - or AbstractModule.dyn_value for a value which is no parameter - while it runs.
"""
import os
import unittest
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Union

# Internal imports.
import models
from modules.base.base import AbstractModule, DynamicVariableException
from test.helpers import FakeImage, GlobalStateTestCase


def _parameter(default=None, dynamic: bool = True):
    """A parameter of the module of the tests."""
    metadata = dict(description="A parameter.", required=False, dynamic=dynamic)
    if isinstance(default, (list, dict)):
        return field(metadata=metadata, default_factory=lambda: default)
    return field(metadata=metadata, default=default)


@dataclass
class _Entry:
    """A nested set of parameters, e.g. one of the thresholds of a module."""
    key: str = _parameter("")
    limit: float = _parameter(0.0)


class _Module(AbstractModule):

    @dataclass
    class Configuration(models.ProcessorModule):
        """The configuration of the module."""
        text: str = _parameter("")
        optional_text: Optional[str] = _parameter()
        number: int = _parameter(0)
        decimal: float = _parameter(0.0)
        either: int | float = _parameter(1)
        switch: bool = _parameter(False)
        texts: List[str] = _parameter([])
        headers: Dict[str, str] = _parameter({})
        body: Dict[str, Any] = _parameter({})
        anything: Any = _parameter()
        value: Union[str, float, int, bool, list] = _parameter("")
        fixed: int = _parameter(3, dynamic=False)
        entries: List[_Entry] = _parameter([], dynamic=False)


class _DynamicVariablesTestCase(GlobalStateTestCase):

    def setUp(self):
        super().setUp()
        os.environ["COLLECTU_TEST_PORT"] = "4840"
        self.source = models.Data(
            measurement="pressure",
            fields={"value": 7, "zero": 0, "decimal": 1.5, "nodes": "[1, 2]", "numbers": [1, 2], "on": "on",
                    "part_number": "12E5", "serial": "0x1F", "lot": "1_000", "quoted": "it's \"5\"",
                    "marker": "${env.COLLECTU_TEST_PORT}"},
            tags={"site": "Stuttgart"})
        self.put("source", SimpleNamespace(last_data=self.source))
        self.put("silent", SimpleNamespace(last_data=None))
        self.module = self._module()

    def _module(self, **parameters) -> _Module:
        module = _Module(_Module.Configuration(id="module", module_name="processors.test.module_1", **parameters))
        self.put("module", module)
        return module


class TestDynParameter(_DynamicVariablesTestCase):
    """
    A parameter is read by its name, and has the type its field declares.
    """

    def _read(self, name: str, value: Any) -> Any:
        return self._module(**{name: value}).dyn_parameter(name)

    def _assert_read(self, name: str, value: Any, expected: Any):
        """Fails unless the parameter with the value is read as the expected value - in its type: 1 is not 1.0."""
        read = self._read(name, value)
        self.assertEqual((read, type(read)), (expected, type(expected)))

    def test_a_parameter_without_variables_is_returned_as_it_is_configured(self):
        for name, value in (("text", "hello"), ("number", 5), ("decimal", 1.5), ("switch", True),
                            ("texts", ["a", "b"]), ("headers", {"a": "1"}), ("body", {"a": 1}), ("value", 2.5)):
            with self.subTest(name):
                self._assert_read(name, value, value)

    def test_a_variable_has_the_type_the_field_declares(self):
        for name, value, expected in (("text", "${source.value}", "7"),
                                      ("optional_text", "${source.value}", "7"),
                                      ("number", "${source.value}", 7),
                                      ("number", "${env.COLLECTU_TEST_PORT}", 4840),
                                      ("decimal", "${source.value}", 7.0),
                                      ("either", "${source.value}", 7),
                                      ("either", "${source.decimal}", 1.5),
                                      ("switch", "${source.on}", True),
                                      ("switch", "${source.zero}", False),
                                      ("texts", "${source.nodes}", ["1", "2"]),
                                      ("texts", "${source.site}", ["Stuttgart"]),
                                      ("value", "${source.value}", 7),
                                      ("value", "${source.nodes}", [1, 2])):
            with self.subTest(name, value=value):
                self._assert_read(name, value, expected)

    def test_a_text_stays_a_text_whatever_it_looks_like(self):
        """
        E.g. a part number, which is a number if read as a Python literal.
        """
        for value, expected in (("${source.part_number}", "12E5"), ("${source.serial}", "0x1F"),
                                ("lot ${source.lot}", "lot 1_000"), ("2024", "2024"), ("[1, 2]", "[1, 2]")):
            with self.subTest(value):
                self._assert_read("text", value, expected)

    def test_a_parameter_of_any_type_takes_the_literal_its_text_says(self):
        self._assert_read("anything", "${source.nodes}", [1, 2])
        self._assert_read("anything", "${source.site}", "Stuttgart")

    def test_a_parameter_taking_text_among_others_keeps_a_value_of_another_type(self):
        """
        E.g. the date and time a field is compared with, which would be a text otherwise.
        """
        moment, image = datetime(2026, 10, 1), FakeImage()
        self.source.fields.update(moment=moment, image=image)
        self._assert_read("value", "${source.moment}", moment)
        self.assertIs(self._read("value", "${source.image}"), image)

    def test_a_parameter_without_a_value_stays_without_one(self):
        self.assertIsNone(self._read("optional_text", None))
        self.assertIsNone(self._read("anything", None))

    def test_variables_in_the_entries_of_a_dict_are_replaced(self):
        self._assert_read("headers", {"Site": "${source.site}", "${source.site}": "v${source.value}"},
                          {"Site": "Stuttgart", "Stuttgart": "v7"})
        self._assert_read("body", {"count": 5, "nested": {"sites": ["${source.site}", 1]}},
                          {"count": 5, "nested": {"sites": ["Stuttgart", 1]}})

    def test_a_variable_in_the_entries_of_a_dict_has_the_type_the_dict_declares(self):
        self._assert_read("headers", {"Count": "${source.value}"}, {"Count": "7"})
        self._assert_read("body", {"count": "${source.value}", "numbers": ["${source.value}", "v${source.value}"]},
                          {"count": 7, "numbers": [7, "v7"]})

    def test_a_value_never_changes_the_dict_around_it(self):
        self.source.fields["injected"] = "a', 'admin': 'yes"
        self._assert_read("headers", {"user": "${source.injected}"}, {"user": "a', 'admin': 'yes"})
        self._assert_read("headers", {"user": "${source.quoted}"}, {"user": "it's \"5\""})

    def test_a_variable_in_a_value_is_not_resolved(self):
        """
        Otherwise, whoever sends the data could read the environment variables, e.g. a password.
        """
        self._assert_read("text", "${source.marker}", "${env.COLLECTU_TEST_PORT}")
        self._assert_read("text", "${source.marker} ${env.COLLECTU_TEST_PORT}", "${env.COLLECTU_TEST_PORT} 4840")

    def test_a_parameter_which_is_not_dynamic_can_be_read_as_well(self):
        self._assert_read("fixed", 5, 5)

    def test_a_parameter_of_a_nested_configuration(self):
        entry = _Entry(key="${source.value}", limit="${source.decimal}")
        self.assertEqual(self.module.dyn_parameter("key", of=entry), "7")
        self.assertEqual(self.module.dyn_parameter("limit", of=entry), 1.5)

    def test_the_parameter_is_named_if_it_can_not_be_read(self):
        for name, value, reason in (("number", "${source.site}", "Stuttgart"),
                                    ("decimal", "${source.missing}", "Could not find key 'missing'"),
                                    ("text", "${env.COLLECTU_TEST_UNSET}", "COLLECTU_TEST_UNSET")):
            with self.subTest(name), self.assertRaises(DynamicVariableException) as raised:
                self._read(name, value)
            self.assertIn(f"'{name}'", str(raised.exception))
            self.assertIn(reason, str(raised.exception))

    def test_an_unknown_parameter_raises(self):
        with self.assertRaises(AttributeError):
            self.module.dyn_parameter("unknown")


class TestDynValue(_DynamicVariablesTestCase):
    """
    A value which is no parameter of its own, e.g. an entry of a dict, has the given type - or, without one, the
    type it has.
    """

    def _raises(self, value, data_type=Any) -> str:
        with self.assertRaises(DynamicVariableException) as raised:
            self.module.dyn_value(value, data_type)
        return str(raised.exception)

    def _dyn_value(self, value, data_type=Any):
        return self.module.dyn_value(value, data_type)

    def test_a_value_without_variables_is_returned_as_it_is(self):
        self.assertEqual(self._dyn_value("hello"), "hello")
        self.assertEqual(self._dyn_value(5), 5)
        self.assertIsNone(self._dyn_value(None))
        self.assertIsNone(self._dyn_value(None, str))

    def test_without_a_type_a_text_is_the_literal_it_says(self):
        self.assertEqual(self._dyn_value("[1, 2]"), [1, 2])
        self.assertEqual(self._dyn_value("{'a': 1}"), {"a": 1})
        self.assertEqual(self._dyn_value("${source.nodes}"), [1, 2])

    def test_an_environment_variable(self):
        self.assertEqual(self._dyn_value("${env.COLLECTU_TEST_PORT}"), 4840)

    def test_a_missing_environment_variable_raises(self):
        self.assertIn("Could not find key 'COLLECTU_TEST_UNSET' in environment variables.",
                      self._raises("${env.COLLECTU_TEST_UNSET}"))

    def test_a_field_or_tag_of_the_last_data_of_another_module(self):
        self.assertEqual(self._dyn_value("${source.value}"), 7)
        self.assertEqual(self._dyn_value("${source.site}"), "Stuttgart")

    def test_a_value_which_is_falsy_is_found(self):
        self.assertEqual(self._dyn_value("${source.zero}"), 0)

    def test_what_another_module_does_not_have_raises(self):
        self.assertIn("Could not find key 'missing' in fields or tags.", self._raises("${source.missing}"))
        self.assertIn("Could not find module with the id 'unknown'.", self._raises("${unknown.value}"))
        self.assertIn("Referenced module has no latest data.", self._raises("${silent.value}"))

    def test_the_data_object_being_processed(self):
        moment = datetime(2026, 10, 1)
        self.module.current_input_data = models.Data(measurement="temperature", fields={"value": 21.5},
                                                     tags={"unit": "C"}, time=moment)
        self.assertEqual(self._dyn_value("${local.value}"), 21.5)
        self.assertEqual(self._dyn_value("${local.unit}"), "C")
        self.assertEqual(self._dyn_value("${local.measurement}"), "temperature")
        self.assertEqual(self._dyn_value("${local.time}"), moment)
        self.assertIn("Could not find key 'missing' in fields or tags.", self._raises("${local.missing}"))

    def test_local_without_a_data_object_being_processed_raises(self):
        self.assertIn("Only tag, output, and processor modules support 'local'.", self._raises("${local.value}"))

    def test_variables_inside_a_text_are_replaced(self):
        self.module.current_input_data = models.Data(measurement="temperature")
        self.assertEqual(self._dyn_value("${source.site}/${local.measurement}:${env.COLLECTU_TEST_PORT}"),
                         "Stuttgart/temperature:4840")

    def test_a_variable_named_twice_is_replaced_twice(self):
        self.assertEqual(self._dyn_value("${source.site}/${source.site}"), "Stuttgart/Stuttgart")

    def test_a_single_variable_keeps_the_type_of_its_value(self):
        self.assertEqual(self._dyn_value("${source.value}"), 7)
        self.assertEqual(self._dyn_value("v${source.value}"), "v7")

    def test_a_text_starting_with_a_variable_and_ending_with_a_brace_is_kept(self):
        self.assertEqual(self._dyn_value("${source.site}\n{% for key in data %}{{ key }}{% endfor %}"),
                         "Stuttgart\n{% for key in data %}{{ key }}{% endfor %}")
        self.assertEqual(self._dyn_value("${source.site} {'a': 1}"), "Stuttgart {'a': 1}")

    def test_the_value_is_converted_to_the_given_type(self):
        self.assertEqual(self._dyn_value("${source.value}", str), "7")
        self.assertIsInstance(self._dyn_value("${source.value}", float), float)
        self.assertEqual(self._dyn_value("${env.COLLECTU_TEST_PORT}", int), 4840)
        self.assertEqual(self._dyn_value("{'a': 1}", dict), {"a": 1})
        self.assertEqual(self._dyn_value({"a": "${source.value}"}, dict[str, int]), {"a": 7})
        self.assertIs(self._dyn_value("False", bool), False)
        self.assertEqual(self._dyn_value("${source.value}", list), [7])

    def test_a_value_which_does_not_fit_the_type_raises(self):
        self.assertIn("Stuttgart", self._raises("${source.site}", int))

    def test_an_incomplete_marker_raises(self):
        self.assertIn("Found an incomplete marker", self._raises("${env.COLLECTU_TEST_PORT"))

    def test_a_marker_without_a_module_and_a_key_raises(self):
        self.assertIn("'${value}'", self._raises("${value}"))


if __name__ == '__main__':
    unittest.main()
