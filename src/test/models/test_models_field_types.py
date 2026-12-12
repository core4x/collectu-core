"""
How the parameters of a module are checked and converted, for each type of parameter the modules use.
"""
import copy
import json
import pathlib
import subprocess
import sys
import threading
import unittest
from dataclasses import dataclass, field, make_dataclass
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Optional, Union

# Third-party imports.
import pydantic
from pydantic_core import core_schema

# Internal imports.
import models.validations
from models import field_types


@dataclass
class Child:
    """
    A nested parameter set, such as the thresholds of a module (List[Threshold]).
    """
    name: str = ""


ANNOTATIONS: dict[str, Any] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "Dict[str, str]": Dict[str, str],
    "list[str]": list[str],
    "str | None": str | None,
    "Optional[str]": Optional[str],
    "Union[str, float, int, bool, list]": Union[str, float, int, bool, list],
    "list[Any]": list[Any],
    "float | None": float | None,
    "dict[str, Any]": dict[str, Any],
    "Dict[str, Union[str, bool, int, float, list]]": Dict[str, Union[str, bool, int, float, list]],
    "Dict[str, Union[str, bool, int, float]]": Dict[str, Union[str, bool, int, float]],
    "List[float]": List[float],
    "Any": Any,
    "Union[float, str]": Union[float, str],
    "datetime": datetime,
    "list[int]": list[int],
    "int | None": int | None,
    "Union[float, int]": Union[float, int],
    "Union[str, int, float, bool, None]": Union[str, int, float, bool, None],
    "str | float | int | bool": str | float | int | bool,
    "list[str] | None": list[str] | None,
    "List[Child]": List[Child],
}
"""The types of parameters the modules use, by the way they are written."""

INPUTS = ["", "x", "0", "1", "5", "5.0", "1.5", "true", "False", "on", "maybe", "None", "[1, 2]", "['a', 'b']",
          "{'a': 1}", "a,b", "2024-01-01T00:00:00", 0, 1, 2, 5, 5.7, True, False, [1, "a"], ["1", "2"], ("a",),
          {"a": 1}, {"a": [1]}, [{"name": "a"}], [5], 1700000000]
"""Values given for a parameter: text as in a configuration file or an environment variable, and values of YAML."""

TABLE = pathlib.Path(__file__).parent / "field_types.json"
"""What is stored for each type and value, see write_field_types.py."""


def outcome(annotation: Any, value: Any) -> str:
    """
    :param annotation: The type of the parameter.
    :param value: The value given for it.
    :returns: 'ok: ' and the stored value, 'error', or 'crash: ' and the name of the exception raised.
    """
    module_class = make_dataclass("Module", [("f", annotation, field(metadata=dict(description="The parameter.",
                                                                                   required=False),
                                                                     default=None))])
    module = module_class(f=copy.deepcopy(value))
    try:
        models.validations.validate_module(module)
    except models.validations.ValidationError:
        return "error"
    except Exception as e:
        return f"crash: {type(e).__name__}"
    return f"ok: {module.f!r}"


def key(label: str, value: Any) -> str:
    """
    :returns: The key of a type and a value in the table.
    """
    return f"{label} | {value!r}"


class TestSameAsBefore(unittest.TestCase):
    """
    Every type of parameter, given every value, is stored as in the table.
    """

    def test_every_type_and_value(self):
        expected = json.loads(TABLE.read_text(encoding="utf-8"))
        self.assertEqual(len(expected), len(ANNOTATIONS) * len(INPUTS))
        for label, annotation in ANNOTATIONS.items():
            for value in INPUTS:
                with self.subTest(type=label, value=value):
                    self.assertEqual(outcome(annotation, value), expected[key(label, value)])


ERROR = object()
"""The value is not accepted."""

RULES = [  # (annotation, given, stored or ERROR): one row per line of the rules.
    (str, 5, "5"), (str, [1], "[1]"),
    (bool, "off", False), (bool, "", False), (bool, 2, ERROR),
    (int, "5.0", 5), (int, 5.7, ERROR),
    (datetime, "2026-10-01T12:30:00+00:00", datetime(2026, 10, 1, 12, 30, tzinfo=timezone.utc)),
    (datetime, 1700000000, ERROR),
    (list[str], "['a', 'b']", ["a", "b"]), (list[str], "ns=2;i=1", ["ns=2;i=1"]), (list[str], "0", ["0"]),
    (list[int], ("1",), [1]),
    (dict[str, str], "{'a': 1}", {"a": "1"}), (dict[str, int], {1: 1}, ERROR), (dict[str, Any], "x", ERROR),
    (Optional[int], "5", 5), (list[str] | None, "x", ["x"]),
    (Union[str, bool, int, float, list], "0", 0), (Union[str, bool, int, float, list], {"a": 1}, "{'a': 1}"),
    (Union[float, str], 5, 5.0),
    (Dict[str, Union[str, bool, int, float]], {"a": "true"}, {"a": "true"}),
    (Dict[str, Union[str, bool, int, float]], {"a": [1]}, ERROR),
    (list[Child], [{"name": "a"}], [{"name": "a"}]), (list[Child], [5], ERROR),
    (Any, "[1, 2]", "[1, 2]"), (tuple[int, str], ["1", "a"], (1, "a")),
]


class TestFieldAdapter(unittest.TestCase):
    """
    models.field_types: the type of a parameter, checked by Pydantic.
    """

    def test_the_rules(self):
        for annotation, given, expected in RULES:
            with self.subTest(annotation=annotation, given=given):
                value, message = field_types.check_field_type("f", annotation, given)
                if expected is ERROR:
                    self.assertTrue(message.startswith(f"Expected field f to be of type {annotation}. Got "))
                    self.assertEqual(value, given)
                else:
                    self.assertEqual((value, message), (expected, None))

    def test_one_adapter_per_annotation(self):
        self.assertIs(field_types.field_adapter(list[str]), field_types.field_adapter(list[str]))

    def test_the_order_of_a_union_is_kept(self):
        """
        Union[int, float] equals Union[float, int], but a value of neither type falls back to the first one.
        """
        for union, expected in ((Union[int, float], int), (Union[float, int], float),
                                (list[Union[int, float]], int), (list[Union[float, int]], float)):
            with self.subTest(union=union):
                value, _ = field_types.check_field_type("f", union, True)
                self.assertIs(type(value[0] if isinstance(value, list) else value), expected)

    def test_an_annotation_which_can_not_be_hashed_is_checked_anyway(self):
        self.assertEqual(field_types.check_field_type("f", Annotated[int, {"unit": "ms"}], "5"), (5, None))

    def test_an_unsupported_annotation(self):
        class Opaque:
            pass

        with self.assertRaises(field_types.UnsupportedFieldType):
            field_types.field_adapter(Opaque)
        self.assertEqual(field_types.check_field_type("f", Opaque, 1),
                         (1, f"Unknown field type {Opaque} for field f. "
                             f"This data type is not supported and cannot be checked."))

    def test_a_type_pydantic_fails_on_is_unsupported(self):
        """
        Every type Pydantic can not build an adapter for is reported as unknown, as before, rather than crashing.
        """
        for annotation in (Union, Optional, Annotated[int, pydantic.Field(gt="a")], dict[str]):
            with self.subTest(annotation=annotation):
                value, message = field_types.check_field_type("f", annotation, 1)
                self.assertEqual(value, 1)
                self.assertTrue(message.startswith("Unknown field type "))

    def test_a_type_failing_while_checking_is_reported(self):
        class Broken:
            @classmethod
            def __get_pydantic_core_schema__(cls, source, handler):
                def fail(value):
                    raise TypeError("Broken.")
                return core_schema.no_info_plain_validator_function(fail)

        value, message = field_types.check_field_type("f", Broken, 1)
        self.assertEqual(value, 1)
        self.assertTrue(message.startswith(f"Expected field f to be of type {Broken}. Got 1 "))

    def test_a_nested_class_is_checked_by_its_class_alone(self):
        """
        Its fields are checked by NestedListClassValidation. Their metadata is the module's own, and a key such as
        'default' means nothing to Pydantic.
        """
        @dataclass
        class Row:
            limit: float = field(metadata=dict(description="The limit.", required=False, default=5), default=0)

        self.assertEqual(field_types.check_field_type("f", List[Row], [{"limit": 1}]), ([{"limit": 1}], None))
        self.assertEqual(field_types.check_field_type("f", List[Row], [Row(1)]), ([Row(1)], None))

    def test_adapters_built_at_the_same_time_all_work(self):
        """
        Modules start at the same time (one thread each), and may have parameters of the same type.
        """
        annotation = dict[str, list[float]]  # Used by no other test, so it is built here.
        barrier, results = threading.Barrier(8), []

        def check():
            barrier.wait()
            results.append(field_types.check_field_type("f", annotation, {"a": ["1.5"]}))

        threads = [threading.Thread(target=check) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(results, [({"a": [1.5]}, None)] * 8)

    def test_a_redefined_nested_class_is_checked_as_the_new_one(self):
        """
        A module updated from the hub is imported again, so its nested parameter set is a new class.
        """
        def define():
            @dataclass
            class Threshold:
                limit: float = 0

            return Threshold

        old, new = define(), define()
        self.assertEqual(field_types.check_field_type("f", list[new], [new(1)]), ([new(1)], None))
        self.assertIsNotNone(field_types.check_field_type("f", list[new], [old(1)])[1])


class TestStart(unittest.TestCase):
    """
    What the app imports before it checks the installed packages.
    """

    def test_pydantic_is_not_imported_before_the_packages_are_checked(self):
        """
        main.py imports utils.logging and utils.initialization before check_installed_app_packages, which installs a
        missing or other version of a required package. Pydantic is one of them, so it must not be loaded by then.
        """
        code = "import sys, utils.logging, utils.initialization; print('pydantic' in sys.modules)"
        result = subprocess.run([sys.executable, "-c", code], cwd=pathlib.Path(__file__).parents[2],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "False")
