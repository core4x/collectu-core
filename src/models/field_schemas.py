"""
The JSON Schema of the types of the parameters of modules, made by Pydantic.

The module editor picks its fields, choices and warnings from the schema of a parameter. Pydantic's schema of the type
is kept only if it uses the few keywords the editor understands, and none for a type it cannot describe. The Core stays
the authority: collectu-hub-api builds the same schemas from the code of a module without importing it, and a contract
file generated from here (`test/models/field_schemas.json`) pins that both give the same answer.
"""
import copy
from typing import Any

import pydantic

# Internal imports.
from models.field_types import UnsupportedFieldType, field_adapter
from models.validations import Validation

SCHEMA_KEYWORDS = frozenset({"type", "anyOf", "items", "additionalProperties", "uniqueItems", "format", "enum",
                             "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "pattern"})
"""The keywords a schema may use."""

_SCHEMAS: dict[int, tuple[pydantic.TypeAdapter, dict | None]] = {}
"""The schemas by the identity of the adapter they were made by. An entry holds its adapter, so no other object gets
its id."""


def _uses_only_keywords(schema: dict) -> bool:
    """
    :returns: Whether every key of the schema and of the schemas in it is one of the keywords.
    """
    if not set(schema) <= SCHEMA_KEYWORDS:
        return False
    members = list(schema.get("anyOf", ()))
    if "items" in schema:
        members.append(schema["items"])
    if isinstance(schema.get("additionalProperties"), dict):
        members.append(schema["additionalProperties"])
    return all(isinstance(member, dict) and _uses_only_keywords(member) for member in members)


def field_schema(annotation: Any) -> dict | None:
    """
    :param annotation: The type of a parameter, as written in the configuration class of a module.
    :returns: Its JSON Schema, a copy which may be changed. None if Pydantic cannot check the type, or its schema needs
    keywords other than SCHEMA_KEYWORDS.
    """
    try:
        adapter = field_adapter(annotation)
    except UnsupportedFieldType:
        return None
    entry = _SCHEMAS.get(id(adapter))
    if entry is None or entry[0] is not adapter:
        try:
            schema = adapter.json_schema()
        except Exception:
            schema = None
        if schema is not None and not _uses_only_keywords(schema):
            schema = None
        entry = _SCHEMAS[id(adapter)] = (adapter, schema)
    return copy.deepcopy(entry[1])


def with_validation(schema: dict, keywords: dict) -> dict:
    """
    :param schema: The schema of a parameter's type.
    :param keywords: What its validations add, see `Validation.json_schema`.
    :returns: A new schema with the keywords put where they hold: on each type of a union but null (a value left empty
    is not checked), and on the entries of a list (OneOf checks every one).
    """
    if not keywords:
        return schema
    if "anyOf" in schema:
        return {**schema, "anyOf": [member if member == {"type": "null"} else with_validation(member, keywords)
                                    for member in schema["anyOf"]]}
    if schema.get("type") == "array" and isinstance(schema.get("items"), dict):
        return {**schema, "items": with_validation(schema["items"], keywords)}
    return {**schema, **keywords}


def parameter_schema(annotation: Any, validation: Any) -> dict | None:
    """
    :param annotation: The type of a parameter, as written in the configuration class of a module.
    :param validation: Its `validate=` metadata, anything but a `Validation` adds nothing.
    :returns: The schema of the type with what the validation adds, see `with_validation`. None if the type has no
    schema. A validation that fails to describe itself, or describes itself with anything but a dict, adds nothing.
    """
    schema = field_schema(annotation)
    if schema is None or not isinstance(validation, Validation):
        return schema
    try:
        keywords = validation.json_schema()
        return with_validation(schema, keywords) if isinstance(keywords, dict) else schema
    except Exception:
        return schema
