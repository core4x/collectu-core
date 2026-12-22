"""
The types of the parameters of modules, checked and converted by Pydantic.

Each annotation of a module configuration (e.g. `list[str]`) is turned into a lenient one, which reads text the way
Collectu always has: a configuration file, the module editor and an environment variable give most values as text.
'5' is the number 5 for an `int`, 'off' is False for a `bool`, "['a', 'b']" is a list for a `list[str]`, and any other
text is the one item of that list. One Pydantic `TypeAdapter` is built for each annotation and kept.

The parameters are checked one by one and not by an adapter of the whole configuration class: that would create the
dataclass again, whose `__post_init__` validates it again, and it could not skip dynamic variables (`${...}`).
"""
import ast
import dataclasses
from datetime import datetime
from functools import lru_cache, partial
from types import NoneType, UnionType
from typing import Annotated, Any, ForwardRef, Optional, Union, get_args, get_origin

import pydantic
from pydantic_core import core_schema

# Internal imports.
from models.validations import convert, read_union_text, shortened

_BASIC_TYPES = (str, int, float, bool)
"""The types a value of a union is converted to, should it be none of the union's types."""


class UnsupportedFieldType(TypeError):
    """
    Pydantic can not check a value of this type.
    """
    pass


def _text(value: Any) -> Any:
    """
    :returns: The value as text: a name or an address given as a number (e.g. 502) is still a text.
    """
    return value if isinstance(value, str) or value is None else str(value)


def _bool(value: Any) -> Any:
    """
    :returns: A text as the bool it says, see `convert`.
    """
    return convert(bool, value) if isinstance(value, str) else value


def _iso(value: Any) -> Any:
    """
    :returns: A text as the date and time in ISO 8601 it says. Numbers are no date and time.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    raise ValueError("Input should be a date and time in ISO 8601")


def _list_text(value: Any) -> Any:
    """
    :returns: A text as the list it says ("['a', 'b']"), and any other text or other value as the one item of a list.
    """
    if isinstance(value, (list, tuple, set, frozenset)):
        return value
    if isinstance(value, str):
        try:
            read = ast.literal_eval(value)
        except Exception:
            return [value]
        if isinstance(read, list):
            return read
    return [value]


def _read_union_text(union_types: tuple, value: Any) -> Any:
    """
    :returns: A text as the value of a union it says, see `read_union_text`.
    """
    return read_union_text(union_types, value) if isinstance(value, str) else value


def _fall_back(first: type, value: Any, handler: pydantic.ValidatorFunctionWrapHandler) -> Any:
    """
    A value of none of the types of a union, converted to the first basic type of the union (e.g. 5 for Union[float,
    str] becomes 5.0).

    :param first: The first of the union's types which is a basic type.
    """
    try:
        return handler(value)
    except pydantic.ValidationError as error:
        try:
            return field_adapter(first).validate_python(value)
        except pydantic.ValidationError:
            raise error from None


def _instance_of(cls: type) -> Any:
    """
    :returns: A type accepting an instance of the class, checked with isinstance alone. pydantic.InstanceOf builds the
    class's own schema as well (for JSON), which takes the metadata of the class's fields for Pydantic's own: a key
    'default' there fails, and a field of a type Pydantic does not know makes the whole parameter unknown.
    """
    return Annotated[cls, pydantic.GetPydanticSchema(lambda source, handler: core_schema.is_instance_schema(cls))]


class _Build:
    """
    Marks the types built for one adapter. typing keeps the types it builds and hands an equal one back, and
    typing.Union[int, float] equals Union[float, int], also inside a list. Marked, the types of one adapter are never
    taken for those of another one. Pydantic ignores the mark.
    """
    __slots__ = ()


def _marked(annotation: Any, build: _Build) -> Any:
    """
    :returns: A type, marked as one of the given build. A class needs no mark: it is no union, nor does it hold one.
    """
    return annotation if isinstance(annotation, type) else Annotated[annotation, build]


def _plain(annotation: Any, build: _Build) -> Any:
    """
    :returns: A type of a union: unchanged, so the union keeps the value of the type it is.
    """
    if dataclasses.is_dataclass(annotation):
        return _lenient(annotation, top=False, build=build)
    return _marked(annotation, build)


def _lenient(annotation: Any, top: bool, build: _Build) -> Any:
    """
    :param annotation: The type of a parameter, or of an item in it.
    :param top: Whether it is the type of the parameter itself. Only a union which is reads text and falls back to
    its first basic type.
    :param build: The mark of the types built for this adapter.
    :returns: The type Pydantic checks.
    """
    if annotation is str:
        return Annotated[str, pydantic.BeforeValidator(_text)]
    if annotation is bool:
        return Annotated[bool, pydantic.BeforeValidator(_bool)]
    if annotation is datetime:
        return Annotated[datetime, pydantic.BeforeValidator(_iso)]
    if isinstance(annotation, type) and dataclasses.is_dataclass(annotation):
        # A nested set of parameters (e.g. List[Threshold]) is stored as it is given. NestedListClassValidation checks
        # its content.
        return Union[_instance_of(annotation), dict[str, Any]]

    origin, arguments = get_origin(annotation), get_args(annotation)
    if annotation is list or origin is list:
        items = _lenient(arguments[0], top=False, build=build) if arguments else Any
        return Annotated[list[items], pydantic.BeforeValidator(_list_text), build]
    if annotation is dict or origin is dict:
        key_type, value_type = arguments or (Any, Any)
        values = _lenient(value_type, top=False, build=build)
        return Annotated[dict[_marked(key_type, build), values], pydantic.BeforeValidator(_literal), build]
    if origin in (Union, UnionType):
        others = [t for t in arguments if t is not NoneType]
        if len(others) == 1:
            return Optional[_lenient(others[0], top=top, build=build)]
        union = Union[tuple(_plain(t, build) for t in arguments)]
        if not top:
            return union
        first = next((t for t in arguments if t in _BASIC_TYPES), None)
        if first is not None:
            union = Annotated[union, pydantic.WrapValidator(partial(_fall_back, first))]
        return Annotated[union, pydantic.BeforeValidator(partial(_read_union_text, arguments))]
    return _marked(annotation, build)


def _adapter(annotation: Any) -> pydantic.TypeAdapter:
    """
    :returns: The adapter checking a parameter of the given type.
    :raises UnsupportedFieldType: If Pydantic can not check the type.
    """
    if isinstance(annotation, (str, ForwardRef)):
        # A type written as text (`from __future__ import annotations`) would be read in this module's namespace.
        raise UnsupportedFieldType(f"The type {annotation!r} is written as text.")
    try:
        adapter = pydantic.TypeAdapter(_lenient(annotation, top=True, build=_Build()))
    except Exception as e:
        # Not only Pydantic's own errors: typing refuses e.g. a bare Union, and a class's own schema may fail.
        raise UnsupportedFieldType(f"{type(e).__name__}: {e}") from e
    if not adapter.pydantic_complete:
        # A type naming another one as text, which can not be found (e.g. list['Threshold']).
        raise UnsupportedFieldType(f"The type {annotation} names a type which is not defined.")
    return adapter


@lru_cache(maxsize=None)
def _cached_adapter(annotation: Any, spelling: str) -> pydantic.TypeAdapter:
    """
    :param annotation: The type.
    :param spelling: How it is written. typing.Union[int, float] equals typing.Union[float, int], and so does a type
    holding one of them, but a value of neither falls back to the union's first type, so the order tells them apart.
    :returns: The adapter of a type, built once.
    """
    return _adapter(annotation)


_ADAPTERS: dict[int, tuple[Any, pydantic.TypeAdapter]] = {}
"""The adapters by the identity of the type they were asked for: the type of a module's field is the same object each
time, and is found here without writing it out. An entry holds its type, so no other object gets its id."""


def field_adapter(annotation: Any) -> pydantic.TypeAdapter:
    """
    :param annotation: The type of a parameter, as written in the configuration class of a module.
    :returns: The adapter checking and converting a value of the parameter, built once for each type. A type which can
    not be hashed (e.g. Annotated[int, {"unit": "ms"}]) gets one for each object of it.
    :raises UnsupportedFieldType: If Pydantic can not check the type.
    """
    entry = _ADAPTERS.get(id(annotation))
    if entry is not None and entry[0] is annotation:
        return entry[1]
    try:
        hash(annotation)
        spelling = repr(annotation)
    except Exception:
        adapter = _adapter(annotation)
    else:
        adapter = _cached_adapter(annotation, spelling)
    _ADAPTERS[id(annotation)] = (annotation, adapter)
    return adapter


def convert_resolved(annotation: Any, value: Any) -> Any:
    """
    The value of a parameter whose dynamic variables were replaced, in the type of the parameter.

    A parameter of any type takes the literal a text says. A parameter taking text among other types keeps a value of
    a type of its own: converted to the first type which fits, a date and time would become a text.

    :param annotation: The type of the parameter, as written in the configuration class of a module.
    :param value: The value.
    :returns: The converted value.
    :raises pydantic.ValidationError: If the value does not fit the type.
    :raises UnsupportedFieldType: If Pydantic can not check the type.
    """
    if annotation is Any:
        return _literal(value)
    if not isinstance(value, str) and get_origin(annotation) in (Union, UnionType):
        types = [t for t in get_args(annotation) if t is not NoneType]
        if str in types and len(types) > 1:
            return value
    return field_adapter(annotation).validate_python(value)


def _literal(value: Any) -> Any:
    """
    :returns: A text as the Python literal it says ('5' as 5, "[1, 2]" as a list). Any other text or value as it is.
    """
    if not isinstance(value, str):
        return value
    try:
        return ast.literal_eval(value)
    except Exception:
        return value


def check_field_type(name: str, annotation: Any, value: Any) -> tuple[Any, str | None]:
    """
    Check the value of a parameter by its type, and convert it.

    :param name: The name of the parameter.
    :param annotation: Its type, as written in the configuration class of the module.
    :param value: The value given. It is not changed.
    :returns: The converted value and None, or the given value and the error message.
    """
    try:
        return field_adapter(annotation).validate_python(value), None
    except UnsupportedFieldType:
        return value, (f"Unknown field type {annotation} for field {name}. "
                       f"This data type is not supported and cannot be checked.")
    except pydantic.ValidationError as e:
        reason = e.errors(include_url=False, include_context=False, include_input=False)[0]["msg"]
    except Exception as e:
        # The check of the type itself failed, e.g. the validator of a class of the module raised a TypeError.
        reason = f"{type(e).__name__}: {e}"
    return value, (f"Expected field {name} to be of type {annotation}. "
                   f"Got {shortened(value)} of type {type(value)} instead ({shortened(reason)}).")
