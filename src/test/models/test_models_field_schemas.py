"""
The JSON Schema of the types of parameters, and the contract file collectu-hub-api copies.
"""
import json
import pathlib
import re
import unittest
from typing import Annotated, Any, List, Union
from unittest import mock

# Third-party imports.
import pydantic

# Internal imports.
from models.field_schemas import field_schema, parameter_schema, with_validation
from models.validations import NestedListClassValidation, OneOf, Range, Regex, Validation
from test.models import write_field_schemas
from test.models.test_models_field_types import Child

CONTRACT_PATH = pathlib.Path(__file__).with_name("field_schemas.json")


class _Opaque:
    """
    A plain class, which Pydantic cannot check.
    """
    pass


class TestFieldSchema(unittest.TestCase):
    def test_a_basic_type(self):
        self.assertEqual({"type": "integer"}, field_schema(int))

    def test_null_comes_last_in_a_union(self):
        self.assertEqual({"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]},
                         field_schema(Union[str, None, int]))

    def test_a_nested_class_is_an_object(self):
        self.assertEqual({"items": {"additionalProperties": True, "type": "object"}, "type": "array"},
                         field_schema(List[Child]))

    def test_a_type_needing_other_keywords_has_no_schema(self):
        for annotation in (tuple[int, str], list[tuple[Child, Any]]):
            with self.subTest(annotation=annotation):
                self.assertIsNone(field_schema(annotation))

    def test_a_type_pydantic_cannot_check_has_no_schema(self):
        self.assertIsNone(field_schema(_Opaque))
        self.assertIsNone(field_schema("int"))

    def test_the_schema_returned_is_a_copy(self):
        field_schema(list[int])["items"]["type"] = "changed"
        self.assertEqual({"items": {"type": "integer"}, "type": "array"}, field_schema(list[int]))

    def test_a_schema_is_made_once_per_type(self):
        annotation = Annotated[int, "made once"]
        original = pydantic.TypeAdapter.json_schema
        with mock.patch.object(pydantic.TypeAdapter, "json_schema", autospec=True, side_effect=original) as made:
            first = field_schema(annotation)
            second = field_schema(annotation)
        self.assertEqual({"type": "integer"}, first)
        self.assertEqual(first, second)
        self.assertEqual(1, made.call_count)


class TestWithValidation(unittest.TestCase):
    def test_no_keywords_leave_the_schema(self):
        self.assertEqual({"type": "string"}, with_validation({"type": "string"}, {}))

    def test_keywords_go_onto_the_type(self):
        self.assertEqual({"enum": ["a"], "type": "string"}, with_validation({"type": "string"}, {"enum": ["a"]}))

    def test_keywords_skip_null(self):
        self.assertEqual({"anyOf": [{"enum": ["a"], "type": "string"}, {"type": "null"}]},
                         with_validation({"anyOf": [{"type": "string"}, {"type": "null"}]}, {"enum": ["a"]}))

    def test_keywords_go_onto_the_entries_of_a_list(self):
        self.assertEqual({"items": {"enum": ["a"], "type": "string"}, "type": "array"},
                         with_validation({"items": {"type": "string"}, "type": "array"}, {"enum": ["a"]}))


class TestValidationSchema(unittest.TestCase):
    def test_one_of(self):
        self.assertEqual({"enum": ["a", "b"]}, OneOf(["a", "b"]).json_schema())
        self.assertEqual({"enum": ["a", "b"]}, OneOf(("a", "b"), case_sensitive=False).json_schema())
        self.assertEqual({"enum": [1, 2.5, True, None, "x"]}, OneOf([1, 2.5, True, None, "x"]).json_schema())
        for possibilities in ({"a"}, [], [object()]):
            with self.subTest(possibilities=possibilities):
                self.assertEqual({}, OneOf(possibilities).json_schema())

    def test_one_of_with_more_than_a_thousand_possibilities_has_no_enum(self):
        self.assertEqual({"enum": list(range(1000))}, OneOf(list(range(1000))).json_schema())
        self.assertEqual({}, OneOf(list(range(1001))).json_schema())

    def test_range(self):
        self.assertEqual({"exclusiveMinimum": 0, "exclusiveMaximum": 10}, Range(min=0, max=10).json_schema())
        self.assertEqual({"minimum": 0, "maximum": 10}, Range(min=0, max=10, exclusive=False).json_schema())
        self.assertEqual({"maximum": 1.5}, Range(max=1.5, exclusive=False).json_schema())
        self.assertEqual({}, Range().json_schema())
        self.assertEqual({}, Range(min=True, max="1").json_schema())

    def test_regex(self):
        self.assertEqual({"pattern": "^[a-z]+$"}, Regex("^[a-z]+$").json_schema())
        self.assertEqual({"pattern": "^(?:[a-z]+)"}, Regex("[a-z]+").json_schema())
        self.assertEqual({"pattern": r"^\w+$"}, Regex(r"^\w+$", flags=re.UNICODE).json_schema())
        self.assertEqual({"pattern": "^a$"}, Regex(re.compile("^a$")).json_schema())
        for regex in (Regex("^a$", flags=re.IGNORECASE), Regex("(?i)^a$"), Regex(b"^a$")):
            with self.subTest(regex=regex.regex):
                self.assertEqual({}, regex.json_schema())

    def test_other_validations_add_nothing(self):
        self.assertEqual({}, NestedListClassValidation(Child, "children").json_schema())


class TestParameterSchema(unittest.TestCase):
    def test_a_validation_is_added(self):
        self.assertEqual({"exclusiveMinimum": 0, "type": "integer"}, parameter_schema(int, Range(min=0)))

    def test_no_validation(self):
        self.assertEqual({"type": "string"}, parameter_schema(str, None))
        self.assertEqual({"type": "string"}, parameter_schema(str, object()))

    def test_an_unsupported_type_has_no_schema_whatever_the_validation(self):
        self.assertIsNone(parameter_schema(_Opaque, OneOf(["a"])))

    def test_a_validation_failing_to_describe_itself_adds_nothing(self):
        class Failing(Validation):
            def validate(self, field_name, value): ...
            def json_schema(self): raise RuntimeError("no")
        self.assertEqual({"type": "string"}, parameter_schema(str, Failing()))

    def test_a_validation_describing_itself_with_no_dict_adds_nothing(self):
        class Odd(Validation):
            def __init__(self, keywords): self.keywords = keywords
            def validate(self, field_name, value): ...
            def json_schema(self): return self.keywords
        for keywords in ('{"enum": ["a"]}', [("enum", ["a"])], 5):
            with self.subTest(keywords=keywords):
                self.assertEqual({"type": "string"}, parameter_schema(str, Odd(keywords)))
                self.assertEqual({"anyOf": [{"type": "string"}, {"type": "null"}]},
                                 parameter_schema(Union[str, None], Odd(keywords)))


class TestContract(unittest.TestCase):
    def test_the_contract_file_is_current(self):
        with open(CONTRACT_PATH, encoding="utf-8") as file:
            self.assertEqual(json.load(file), write_field_schemas.contract())


if __name__ == "__main__":
    unittest.main()
