"""
The models are used for the deserialization of the configuration file.
"""
from dataclasses import dataclass, field, fields
from typing import Any
import string
import os
import random
import ast
import re

# Internal imports.
import models.validations

_ENVIRONMENT_MARKER: str = "${env."
"""How a reference to an environment variable begins, e.g. '${env.PLC_HOST}'."""

_ENVIRONMENT_VARIABLE = re.compile(r"\$\{env\.([^}]*)\}")
"""A reference to an environment variable. The name is everything up to the closing brace."""


def _with_environment_variables(text: str, data_type: Any) -> Any:
    """
    A text with the environment variables it names replaced by their values, converted to the type of its field.

    The text is converted by the same rules as a parameter given in the configuration (see `models.field_types`), and
    a parameter of any type takes the Python literal it says. A variable which is not set stays as it is, and so does a
    text which can not be converted: the validation reports it.

    :param text: The text.
    :param data_type: The type of the field, e.g. int.
    :returns: The value.
    """
    resolved = _ENVIRONMENT_VARIABLE.sub(lambda match: os.environ.get(match.group(1), match.group(0)), text)
    if data_type is str:
        return resolved
    if data_type is Any:
        try:
            return ast.literal_eval(resolved)
        except Exception:
            return resolved
    # Imported here, so importing the models does not import pydantic (see models.validations.validate_module).
    import models.field_types
    try:
        return models.field_types.field_adapter(data_type).validate_python(resolved)
    except Exception:
        return resolved


@dataclass
class Module:
    """
    The base module class.

    Every not required field has to provide a default value.
    """
    id: str = field(
        metadata=dict(description="The unique id of the module.",
                      category="general",
                      required=False),
        # A factory, so each module gets an id of its own rather than the one drawn when this file is imported.
        default_factory=lambda: ''.join(random.choice(string.ascii_lowercase + string.digits) for _ in range(19)))
    module_name: str = field(
        metadata=dict(description="The name of the module.",
                      category="general",
                      required=True),
        default=None)
    version: int = field(
        metadata=dict(description="The version of the module.",
                      category="general",
                      required=False),
        default=0)
    active: bool = field(
        metadata=dict(description="Is this module active.",
                      category="general",
                      required=False),
        default=True)
    name: str = field(
        metadata=dict(description="The user-specific name of the module.",
                      category="general",
                      required=False),
        default="")
    description: str = field(
        metadata=dict(description="The description of the module.",
                      category="general",
                      required=False),
        default="")
    panel: str = field(
        metadata=dict(description="The panel where the module is placed.",
                      category="general",
                      required=False),
        default="panel-1")
    x: int = field(
        metadata=dict(description="The x position of the module on the canvas.",
                      category="general",
                      required=False),
        default=0)
    y: int = field(
        metadata=dict(description="The y position of the module on the canvas.",
                      category="general",
                      required=False),
        default=0)
    start_priority: int = field(
        metadata=dict(description="The start (and stop) priority. "
                                  "A module with greater priority is started before (and stopped after) "
                                  "a module of the same type with a lower priority. "
                                  "If the start priority is 0, the regular starting order is used; a negative one "
                                  "starts the module after those. A card on a dashboard which has no position of its "
                                  "own is placed by it as well, higher first.",
                      category="general",
                      required=False),
        default=0)

    def __post_init__(self):
        # Module names are not case sensitive, so they are written one way: in lower case, as they are registered.
        if isinstance(self.module_name, str):
            self.module_name = self.module_name.lower()
        models.validations.validate_module(self)

    def __getattribute__(self, name):
        """
        Resolve the environment variables (`${env.NAME}`) of a parameter whenever it is read, and convert it to the type
        of its field - every parameter but a dynamic one, which the module resolves itself (see
        `AbstractModule.dyn_parameter`).

        Everything else is returned as it is stored: the validation of the module (see `__post_init__`) converted it to
        the type of its field already. It is read for every data object, so that takes no more than looking at it -
        converting it on every read cost about a hundred times a plain attribute, and converted the parameters a module
        inherits (`id`, `name`, ...) by what their text looked like: the name '2024' became the number 2024.

        A parameter naming an environment variable keeps naming it (see `validate_module`): it is read anew each time,
        and a secret given as ${env.PASSWORD} stays out of the configuration.
        """
        value = object.__getattribute__(self, name)
        if type(value) is not str or _ENVIRONMENT_MARKER not in value:
            return value
        field_ = object.__getattribute__(self, "__dataclass_fields__").get(name)
        if field_ is None or field_.metadata.get("dynamic", False):
            return value
        return _with_environment_variables(value, field_.type)


@dataclass
class ProcessorModule(Module):
    """
    The abstract ProcessorModule class.
    """
    links: list[str] = field(
        metadata=dict(description="The links of this module.",
                      category="general",
                      required=False),
        default_factory=list)
    worker_count: int = field(
        metadata=dict(description="The number of threads processing the data objects passed to this module. "
                                  "Higher values can improve throughput, but the data may be processed out of order. "
                                  "Set to 0 to process every data object on a thread of its own. "
                                  "A module processing one data object at a time uses one thread, whatever is set.",
                      category="general",
                      required=False),
        default=1)
    latest_data_only: bool = field(
        metadata=dict(description="If true, only the latest data object of each module linking to this one waits to "
                                  "be processed: a newer one replaces it, and the replaced one is dropped. "
                                  "Use it for high-frequency data, where working off a backlog is pointless. "
                                  "Has no effect when worker_count is 0.",
                      category="general",
                      required=False),
        default=False)


@dataclass
class TagModule(Module):
    """
    The abstract TagModule class.
    """
    is_tag: bool = field(
        metadata=dict(description="Boolean indicating if the data is to be stored as tags.",
                      category="basic",
                      required=False),
        default=False)
    is_field: bool = field(
        metadata=dict(description="Boolean indicating if the data is to be stored as fields.",
                      category="basic",
                      required=False),
        default=True)
    replace_existing: bool = field(
        metadata=dict(description="Boolean indicating if the data shall replace all existing fields/tags.",
                      category="basic",
                      required=False),
        default=False)
    links: list[str] = field(
        metadata=dict(description="The links of this module.",
                      category="general",
                      required=False),
        default_factory=list)
    worker_count: int = field(
        metadata=dict(description="The number of threads processing the data objects passed to this module. "
                                  "Higher values can improve throughput, but the data may be processed out of order. "
                                  "Set to 0 to process every data object on a thread of its own. "
                                  "A module processing one data object at a time uses one thread, whatever is set.",
                      category="general",
                      required=False),
        default=1)
    latest_data_only: bool = field(
        metadata=dict(description="If true, only the latest data object of each module linking to this one waits to "
                                  "be processed: a newer one replaces it, and the replaced one is dropped. "
                                  "Use it for high-frequency data, where working off a backlog is pointless. "
                                  "Has no effect when worker_count is 0.",
                      category="general",
                      required=False),
        default=False)


@dataclass
class VariableModule(Module):
    """
    The abstract VariableModule class.
    """
    links: list[str] = field(
        metadata=dict(description="The links of this module.",
                      category="general",
                      required=False),
        default_factory=list)
    measurement: str = field(
        metadata=dict(description="The measurement name.",
                      category="basic",
                      required=False),
        default="test")


@dataclass
class InputModule(Module):
    """
    The abstract InputModule class.
    """
    pass


@dataclass
class OutputModule(Module):
    """
    The abstract OutputModule class.
    """
    buffered: bool = field(
        metadata=dict(description="If true, data is buffered, when the output module is not accessible. "
                                  "An output module with is_buffer is `True` has to be configured.",
                      category="basic",
                      required=False),
        default=False)
    is_buffer: bool = field(
        metadata=dict(description="Is this output module a buffer. "
                                  "Module attribute can_be_buffer has to be `True`. "
                                  "Exactly one buffer can be configured.",
                      category="basic",
                      required=False),
        default=False)
    latest_data_only: bool = field(
        metadata=dict(description="If true, only the latest data object of each module linking to this one waits to "
                                  "be stored: a newer one replaces it, and the replaced one is dropped. "
                                  "Use it for high-frequency data, where working off a backlog is pointless.",
                      category="general",
                      required=False),
        default=False)
