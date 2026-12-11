"""
The models are used for the deserialization of the configuration file.
"""
from dataclasses import dataclass, field, fields
import string
import os
import random
import ast

# Internal imports.
import models.validations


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
        models.validations.validate_module(self)

    def __getattribute__(self, name):
        """
        Replace all environment variables if attribute is accessed for non-dynamic attributes.
        """
        input_value = super().__getattribute__(name)
        if input_value is None:
            # A parameter without value stays None. Converted to its type, a text parameter became 'None', so a missing
            # required one was never reported.
            return input_value
        # Get the field metadata.
        try:
            dataclass_fields = super().__getattribute__('__dataclass_fields__')
            field_meta = dataclass_fields.get(name).metadata if name in dataclass_fields else {}
        except AttributeError:
            field_meta = {}

        if field_meta.get("dynamic", False):
            # Do not check dynamic variables. This should be done in the modules themselves.
            return input_value

        # Get the data type.
        annotations = getattr(type(self), '__annotations__', {})
        data_type = annotations.get(name, None)

        # Replace dynamic environment variables.
        try:
            extracted_variables: list[str] = []
            """The extracted dynamic variables as str, without the markers (e.g. 'REST_Test.[0]')."""

            def _extract_variables(input_string_temp: str):
                """
                Recursively search for variables in string.
                """
                start = input_string_temp.find("${")
                if start != -1:
                    end = input_string_temp[start:].find("}")
                    if end != -1:
                        end = start + end
                else:
                    # No end found.
                    return

                # Check if the markers were found in the string.
                if start != -1 and end != -1 and start < end:
                    result = input_string_temp[start + len("${"):end]
                elif start != -1 and end == -1:
                    # Found an incomplete marker.
                    return
                else:
                    # If there are no more markers, we leave this function.
                    return

                extracted_variables.append(result)
                new_input_string = input_string_temp.replace("${" + result + "}", '')
                # Recursively call this function until there are no more dynamic variables.
                _extract_variables(new_input_string)

            # Make input to string to be safe and extract dynamic variables if there are.
            _extract_variables(str(input_value))

            processed_input_string = input_value
            if extracted_variables:
                for variable_text in extracted_variables:
                    marker_type = variable_text.split('.', 1)[0]
                    key = variable_text.split('.', 1)[1]

                    if marker_type == "env":
                        value = os.getenv(key, None)
                        if value is not None:
                            # Replace the input with the value.
                            processed_input_string = processed_input_string.replace("${" + variable_text + "}",
                                                                                    str(value))

            input_value = processed_input_string
            # Try to convert to the given data type.
            if data_type in [str, int, float, bool, list]:
                try:
                    input_value = models.validations.convert(data_type, processed_input_string)
                except Exception as e:
                    pass
            else:
                # Try to convert to the expected type.
                try:
                    input_value = ast.literal_eval(processed_input_string)
                except Exception as e:
                    pass

        except Exception as e:
            pass
        return input_value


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
