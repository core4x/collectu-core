"""
Write field_schemas.json, the contract between the Core and collectu-hub-api: the JSON Schema the Core makes for each
annotation (and validation) below. collectu-hub-api reads the same texts with `ast` and must make the same schemas.

Run from src: 'python -m test.models.write_field_schemas'.
"""
import json
import pathlib
import re
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Set, Union

# Internal imports.
from models.field_schemas import field_schema
from models.validations import NestedListClassValidation, OneOf, Range, Regex
from test.models.test_models_field_types import Child

CONTRACT_PATH = pathlib.Path(__file__).with_name("field_schemas.json")


class Opaque:
    """
    A plain class, which Pydantic cannot check.
    """
    pass


TYPE_CASES = [
    ("str", None), ("int", None), ("float", None), ("bool", None), ("Any", None), ("datetime", None),
    ("list", None), ("List", None), ("dict", None), ("Dict", None), ("set[str]", None),
    ("list[str]", None), ("List[str]", None), ("list[int]", None), ("List[float]", None), ("list[Any]", None),
    ("Dict[str, str]", None), ("dict[str, str]", None), ("Dict[str, Any]", None), ("dict[str, Any]", None),
    ("Dict[str, List[str]]", None), ("Dict[str, Union[str, bool, int, float]]", None),
    ("Dict[str, Union[str, bool, int, float, list]]", None),
    ("Optional[str]", None), ("Optional[int]", None), ("Optional[float]", None), ("Optional[Any]", None),
    ("str | None", None), ("int | None", None), ("list[str] | None", None), ("Union[None, int]", None),
    ("Union[str, None, int]", None), ("Union[float, str]", None), ("Union[float, int]", None),
    ("Union[int, Union[str, float]]", None), ("Union[str, float, int, bool, list]", None),
    ("Union[str, int, float, bool, None]", None), ("str | float | int | bool", None), ('Literal["a", "b"]', None),
    ("Child", None), ("List[Child]", None), ("list[Child]", None), ("Optional[List[Child]]", None),
    ("Opaque", None), ("list[Opaque]", None), ("list[tuple[Child, Any]]", None), ("tuple[int, str]", None),
]
"""The annotations, written as in a module, and no validation."""

CASES = TYPE_CASES
"""The entries of the contract, in order."""

NAMESPACE: dict[str, Any] = {
    "Child": Child, "Opaque": Opaque,
    "OPERATIONS": ["add", "sub"], "NAME_PATTERN": "^[a-zA-Z_][a-zA-Z0-9_]{0,39}$",
    "LEVELS": {"low": 1, "high": 2}, "PREFIX": "none",
    "Any": Any, "Dict": Dict, "List": List, "Literal": Literal, "Optional": Optional, "Set": Set, "Union": Union,
    "datetime": datetime, "re": re,
    "OneOf": OneOf, "Range": Range, "Regex": Regex, "NestedListClassValidation": NestedListClassValidation,
}
"""The names the texts of the cases are evaluated with."""


def contract() -> list[dict]:
    """
    :returns: The entries of the contract: the annotation, the validation (both as text) and the schema made.
    """
    return [{"annotation": annotation, "validate": validate, "schema": field_schema(eval(annotation, NAMESPACE))}
            for annotation, validate in CASES]


def main():
    entries = contract()
    CONTRACT_PATH.write_text(json.dumps(entries, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                             encoding="utf-8", newline="\n")
    print(f"{len(entries)} entries written to {CONTRACT_PATH}.")


if __name__ == "__main__":
    main()
