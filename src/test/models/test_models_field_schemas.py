"""
The JSON Schema of the types of parameters, and the contract file collectu-hub-api copies.
"""
import json
import pathlib
import unittest
from typing import Annotated, Any, List, Union
from unittest import mock

# Third-party imports.
import pydantic

# Internal imports.
from models.field_schemas import field_schema, with_validation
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


class TestContract(unittest.TestCase):
    def test_the_contract_file_is_current(self):
        with open(CONTRACT_PATH, encoding="utf-8") as file:
            self.assertEqual(json.load(file), write_field_schemas.contract())


if __name__ == "__main__":
    unittest.main()
