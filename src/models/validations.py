"""
Validations of the configuration module data.
"""
from typing import get_origin, Any, Union, Optional, Pattern
import ast
from collections import defaultdict
from abc import ABC, abstractmethod
from dataclasses import fields
import re

MAX_CHOICES = 1000
"""The most possibilities of a `OneOf` that go into its JSON Schema as `enum`. More would bloat every module description
they are in, and no editor offers that many in one list. collectu-hub-api has the same limit."""


class ValidationError(Exception):
    """
    Base class for validation errors.
    The exception contains a list with error messages (str) and can be accessed like this: e.args[0]
    """
    pass


_MAXIMUM_LENGTH = 100
"""The number of characters of a value shown in an error message: a wrong value can be huge."""


def shortened(value: Any) -> str:
    """
    :returns: The value as text, cut to its first characters.
    """
    text = str(value)
    return text if len(text) <= _MAXIMUM_LENGTH else text[:_MAXIMUM_LENGTH] + "…"


def _types_of(union_types: tuple) -> tuple[type, ...]:
    """
    :param union_types: The types of a union, e.g. (str, list[str], None).
    :returns: The classes a value of the union is an instance of: list for list[str], and None's class for None.
    """
    return tuple(t for t in (get_origin(t) or t for t in union_types) if isinstance(t, type))


def read_union_text(union_types: tuple, text: str) -> Any:
    """
    A text given for a parameter of a union of other types than text as well (e.g. Union[str, int, list]), read as a
    literal of one of them: '0' is the number 0, and '[1, 2]' a list. Any other text stays a text, and so does every
    text of a union of text and None alone (Optional[str]): the name '2024' is no number.

    :param union_types: The types of the union, e.g. (str, int, list).
    :param text: The text.
    :returns: The value.
    """
    others = tuple(t for t in _types_of(union_types) if t not in (str, type(None)))
    if not others:
        return text
    try:
        value = ast.literal_eval(text)
    except Exception:
        return text
    return value if isinstance(value, others) else text


def convert(data_type: type, value: Any) -> Any:
    """
    Convert a value to a basic data type. Text becomes a bool by what it says rather than with bool(), which makes
    every text but the empty one True - 'false' and '0' (e.g. from ${env.NAME}) included.

    :param data_type: The data type, e.g. int or bool.
    :param value: The value to convert.

    :returns: The converted value.
    :raises ValueError: If a text says neither true nor false.
    """
    if data_type is bool and isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(f"'{value}' is neither true nor false.")
    return data_type(value)


def validate_module(module):
    """
    Module level validations. Here, the module configuration data (e.g. data type) is checked.
    Afterward, the field validation class (`validate` in the field metadata) is executed,
    if the value has the correct type, is not None and is not a dynamic variable.

    The type of each parameter is checked and converted by Pydantic, see `models.field_types`.

    :param module: The module configuration (instantiated data class) to be validated.

    :raises ValidationError: with a list of errors (can be accessed using: e.args[0]).
    """
    # Imported here, so importing the models does not import pydantic: the app imports them before it checks the
    # installed packages, and installs pydantic if it is missing (see main.py).
    from models.field_types import check_field_type

    errors = []

    for field in fields(module):
        value = getattr(module, field.name)
        # A parameter naming an environment variable (e.g. ${env.PASSWORD}) is checked with the value it has now, but
        # keeps naming it: the module reads it anew each time (see models.Module.__getattribute__), and a secret stays
        # out of the configuration. Every other parameter is stored as it is converted here, and read as it is stored.
        stored = getattr(module, "__dict__", {}).get(field.name)
        store = not (isinstance(stored, str) and "${env." in stored)

        # -------------------------
        # Dynamic variable case
        # -------------------------
        if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
            continue

        # -------------------------
        # Missing value
        # -------------------------
        if value is None:
            if field.metadata.get('required', False):
                errors.append(
                    f'Missing value for field {field.name} '
                    f'({field.metadata.get("description", "no description")}).'
                )
            # An optional field without value stays None (e.g. `str` with default None does not become "None").
            continue

        # -------------------------
        # TYPE
        # -------------------------
        converted, message = check_field_type(field.name, field.type, value)
        if message:
            # The type is wrong, so the validation class could not handle the value.
            errors.append(message)
            continue
        if store:
            setattr(module, field.name, converted)
            value = converted

        # -------------------------
        # VALIDATION CLASS
        # -------------------------
        validation_class = field.metadata.get('validate')
        if validation_class:
            try:
                validation_class.validate(field_name=field.name, value=value)
                if store:
                    setattr(module, field.name, validation_class.normalize(value))
            except ValidationError as e:
                errors.extend(e.args[0])
            except Exception as e:
                errors.append(f'Could not validate field {field.name} with value {value}: {str(e)}')

    if errors:
        raise ValidationError(errors)


def validate_configuration(configuration: list[Any]) -> dict[str, list[str]]:
    """
    Configuration level validations.
    Here, the complete configuration is validated (e.g. checking if all linked ids are given).

    :param configuration: The configuration list.

    :returns: A dict containing the ids of the modules and the according error messages.
    If no id is available, a '-' is used.
    """
    import data_layer
    # Imported here: the module classes import the models, which import this.
    from modules.base.base import AbstractReceivingModule
    from modules.base.inputs.base import AbstractInputModule

    def _is_kind(module, kind: type) -> bool:
        """
        :returns: Whether the class the module is registered with is of the given kind.
        """
        module_class = data_layer.registered_modules.get(getattr(module, "module_name", None))
        return isinstance(module_class, type) and issubclass(module_class, kind)

    errors = defaultdict(list)
    """All occurred errors with the module id as key and a list of error messages as strings."""

    module_ids: list[str] = [getattr(module, "id", "-") for module in configuration]
    """A list with all configured module ids."""

    modules_by_id: dict[str, Any] = {}
    """The modules by their id - the first one, should an id be given twice."""
    for module in configuration:
        modules_by_id.setdefault(str(getattr(module, "id", "-")), module)

    versions = defaultdict(list)
    """All module versions with the module_name as key and the list of versions as integers."""

    buffer_module = None
    """Is a buffer module defined?"""

    # Check if module ids are unique.
    for module_id in set([x for x in module_ids if module_ids.count(x) > 1]):
        errors[module_id].append("The module id is not unique.")

    for module in configuration:
        for field, value in module.__dict__.items():
            # Check if the id of the dynamic variable exist.
            if "${" in str(value) and "}" in str(value):
                # It should be a dynamic variable of the form: ${module_id.key}. Check if the id exists.
                extracted_variables = []
                """The extracted dynamic variables as str, without the markers (e.g. 'module_id.key')."""

                def _extract_variables(extracted_variables, input_string_temp: str):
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
                    else:
                        # If there are no more markers, we leave this function.
                        return
                    extracted_variables.append(result)
                    new_input_string = input_string_temp.replace("${" + result + "}", '')
                    # Recursively call this function until there are no more dynamic variables.
                    _extract_variables(extracted_variables, new_input_string)

                # Make input to string to be safe and extract dynamic variables if there are.
                _extract_variables(extracted_variables, str(value))
                if extracted_variables:
                    for variable_text in extracted_variables:
                        module_id = variable_text.split('.', 1)[0]
                        if module_id not in module_ids and module_id != "local" and module_id != "env":
                            errors[getattr(module, "id", "-")].append(f"The module with the id '{module_id}' of the "
                                                                      f"dynamic variable '{value}' does not exist.")

            # Check if the input_module exists, is an input module, and is the one of the file of this module - which
            # is what the registered names say: 'inputs.x.client_1' for 'inputs.x.client_1.tag' and '.variable'.
            if field == "input_module":
                input_module = modules_by_id.get(str(value))
                if input_module is None:
                    errors[getattr(module, "id", "-")].append(f"The given input_module '{value}' does not exist.")
                elif not _is_kind(input_module, AbstractInputModule):
                    errors[getattr(module, "id", "-")].append(f"The given input_module '{value}' is no input module.")
                else:
                    family = data_layer.module_name(getattr(module, 'module_name', 'undefined')
                                                    ).removesuffix('.tag').removesuffix('.variable')
                    if data_layer.module_name(getattr(input_module, "module_name", "-")) != family:
                        errors[getattr(module, "id", "-")].append(
                            f"The given input_module {value} should be a module with the name {family}, "
                            f"but was {getattr(input_module, 'module_name', '-')}.")

            # Check if the link ids exist and is of the correct module type: the class of the module decides, as it
            # does for the pipeline running it. Only tag, processor and output modules receive data.
            if field == "links":
                if not isinstance(value, list):
                    errors[getattr(module, "id", "-")].append(f"Links have to be given as list.")
                else:
                    for module_id in value:
                        linked_module = modules_by_id.get(str(module_id))
                        if linked_module is None:
                            errors[getattr(module, "id", "-")].append(f"A linked module with the id '{module_id}' "
                                                                      f"does not exist.")
                        elif not _is_kind(linked_module, AbstractReceivingModule):
                            errors[getattr(module, "id", "-")].append(f"The given link with the id '{module_id}' "
                                                                      "can not be a link. Input and variable "
                                                                      "modules have no input port.")

        # Buffer functionality.
        if getattr(module, "is_buffer", False):
            # Only one module can be a buffer.
            if buffer_module is None:
                buffer_module = module
            else:
                errors[getattr(module, "id", "-")].append(f"The module '{buffer_module.id}' is already "
                                                          f"defined as buffer. Only one module can be a buffer.")

            # If the module is a buffer (is_buffer), check that it can be a buffer.
            output_module = data_layer.registered_modules.get(getattr(module, "module_name", "-"), None)
            if not getattr(output_module, 'can_be_buffer', False):
                errors[getattr(module, "id", "-")].append(f"The module can not be a buffer.")
            if getattr(module, "buffered", False):
                errors[getattr(module, "id", "-")].append(f"The module itself is defined as a buffer "
                                                          f"and can not be buffered.")

    for module in configuration:
        if getattr(module, "buffered", False) and buffer_module is None:
            errors[getattr(module, "id", "-")].append(f"The module shall be buffered, "
                                                      f"but no buffer module was defined.")
        # Check if modules of the same type, have the same version. If not, use the latest version.
        if getattr(module, "version", 0):
            module_name = data_layer.module_name(getattr(module, 'module_name', 'undefined')
                                                 ).removesuffix('.tag').removesuffix('.variable')
            versions[module_name].append(getattr(module, "version"))

    for module_name, version_list in versions.items():
        if len(set(version_list)) > 1:
            errors["-"].append(f"Your configuration contains different versions of a module type ({module_name}). "
                               f"Please use only one version for modules of the same type.")

    return dict(errors.items())


class Validation(ABC):
    """
    The base class for all custom field-level validations.
    """

    @abstractmethod
    def validate(self, field_name: str, value: Any):
        """
        Called by the __post_init__ of the module.

        :param field_name: The field name.
        :param value: The value of the field.

        :raises ValidationError: with error messages as list if the validation was not successful.
        """
        ...

    def normalize(self, value: Any) -> Any:
        """
        Called after a successful validation. What is returned is the value the module gets.

        :param value: The valid value of the field.

        :returns: The value in the form the module works with.
        """
        return value

    def json_schema(self) -> dict:
        """
        What the validation adds to the JSON Schema of the type of the parameter. It tells the module editor what is
        accepted, while `validate` stays the check.

        :returns: The keywords of the schema, none by default.
        """
        return {}


class OneOf(Validation):
    """
    Checks if the value is one of the given possibilities.

    With `case_sensitive=False`, the module gets the value as the possibilities spell it, whatever the case it was
    configured in. Modules compare these values exactly and hand them to libraries, so a value accepted but left as it
    is would not be the possibility it stands for.

    :param possibilities: The given possibilities as list.
    :param case_sensitive: If False, the case of a string does not matter.
    """

    def __init__(self, possibilities: list, case_sensitive: bool = True):
        self.possibilities = possibilities
        self.case_sensitive = case_sensitive

    def _spelled(self, value: Any) -> Any:
        """
        Looks up how the possibilities spell a value. An exact match wins over one that differs in case.

        :param value: The value.

        :returns: The possibility the value stands for, or the value if there is none.
        """
        if self.case_sensitive or not isinstance(value, str) or value in self.possibilities:
            return value
        for possibility in self.possibilities:
            if isinstance(possibility, str) and possibility.casefold() == value.casefold():
                return possibility
        return value

    def normalize(self, value: Any) -> Any:
        """
        Called after a successful validation. What is returned is the value the module gets.

        :param value: The valid value of the field.

        :returns: The value as the possibilities spell it.
        """
        if type(value) == list:
            return [self._spelled(val) for val in value]
        return self._spelled(value)

    def json_schema(self) -> dict:
        """
        What the validation adds to the JSON Schema of the type of the parameter. It tells the module editor what is
        accepted, while `validate` stays the check.

        :returns: `enum` with the possibilities, if they are a non-empty list or tuple of at most MAX_CHOICES str, int,
        float, bool or None. `case_sensitive` changes nothing. Else nothing.
        """
        if (type(self.possibilities) in (list, tuple) and 0 < len(self.possibilities) <= MAX_CHOICES
                and all(type(possibility) in (str, int, float, bool, type(None)) for possibility in self.possibilities)):
            return {"enum": list(self.possibilities)}
        return {}

    def validate(self, field_name: str, value: Any):
        """
        Called by the __post_init__ of the module.

        :param field_name: The field name.
        :param value: The value of the field.

        :raises ValidationError: with error messages as list if the validation was not successful.
        """
        if type(value) == list:
            for val in value:
                if self._spelled(val) not in self.possibilities:
                    raise ValidationError([f"The value of the field '{field_name}' has to be "
                                           f"one of '{self.possibilities}' but was '{val}'."])
        else:
            if self._spelled(value) not in self.possibilities:
                raise ValidationError([f"The value of the field '{field_name}' has to be "
                                       f"one of '{self.possibilities}' but was '{value}'."])



CSS_COLORS: tuple[str, ...] = ("Transparent", "AliceBlue", "AntiqueWhite", "Aqua", "Aquamarine", "Azure", "Beige",
                               "Bisque", "Black", "BlanchedAlmond", "Blue", "BlueViolet", "Brown", "BurlyWood",
                               "CadetBlue", "Chartreuse", "Chocolate", "Coral", "CornflowerBlue", "Cornsilk",
                               "Crimson", "Cyan", "DarkBlue", "DarkCyan", "DarkGoldenRod", "DarkGray", "DarkGrey",
                               "DarkGreen", "DarkKhaki", "DarkMagenta", "DarkOliveGreen", "DarkOrange", "DarkOrchid",
                               "DarkRed", "DarkSalmon", "DarkSeaGreen", "DarkSlateBlue", "DarkSlateGray",
                               "DarkSlateGrey", "DarkTurquoise", "DarkViolet", "DeepPink", "DeepSkyBlue", "DimGray",
                               "DimGrey", "DodgerBlue", "FireBrick", "FloralWhite", "ForestGreen", "Fuchsia",
                               "Gainsboro", "GhostWhite", "Gold", "GoldenRod", "Gray", "Grey", "Green", "GreenYellow",
                               "HoneyDew", "HotPink", "IndianRed", "Indigo", "Ivory", "Khaki", "Lavender",
                               "LavenderBlush", "LawnGreen", "LemonChiffon", "LightBlue", "LightCoral", "LightCyan",
                               "LightGoldenRodYellow", "LightGray", "LightGrey", "LightGreen", "LightPink",
                               "LightSalmon", "LightSeaGreen", "LightSkyBlue", "LightSlateGray", "LightSlateGrey",
                               "LightSteelBlue", "LightYellow", "Lime", "LimeGreen", "Linen", "Magenta", "Maroon",
                               "MediumAquaMarine", "MediumBlue", "MediumOrchid", "MediumPurple", "MediumSeaGreen",
                               "MediumSlateBlue", "MediumSpringGreen", "MediumTurquoise", "MediumVioletRed",
                               "MidnightBlue", "MintCream", "MistyRose", "Moccasin", "NavajoWhite", "Navy", "OldLace",
                               "Olive", "OliveDrab", "Orange", "OrangeRed", "Orchid", "PaleGoldenRod", "PaleGreen",
                               "PaleTurquoise", "PaleVioletRed", "PapayaWhip", "PeachPuff", "Peru", "Pink", "Plum",
                               "PowderBlue", "Purple", "RebeccaPurple", "Red", "RosyBrown", "RoyalBlue",
                               "SaddleBrown", "Salmon", "SandyBrown", "SeaGreen", "SeaShell", "Sienna", "Silver",
                               "SkyBlue", "SlateBlue", "SlateGray", "SlateGrey", "Snow", "SpringGreen", "SteelBlue",
                               "Tan", "Teal", "Thistle", "Tomato", "Turquoise", "Violet", "Wheat", "White",
                               "WhiteSmoke", "Yellow", "YellowGreen")
"""The CSS colour names, as CSS spells them (and Transparent): what a dashboard card is coloured with."""
HEX_COLOR: Pattern = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
"""A colour in hex: #rgb, #rrggbb or #rrggbbaa."""


class Color(Validation):
    """
    Checks if the value is a colour: hex (#16a34a) or a CSS colour name in any case (green, Green), as a dashboard
    card and a cockpit of collectu-hub-api take it. A name is given to the module as CSS_COLORS spells it.

    Nothing else is a colour - neither an expression of CSS (`url(...)`, `rgb(...)`) nor a name of a theme - so a
    colour can be put into a style as it is.
    """
    names = OneOf(possibilities=list(CSS_COLORS), case_sensitive=False)

    def validate(self, field_name: str, value: Any):
        """
        Called by the __post_init__ of the module.

        :param field_name: The field name.
        :param value: The value of the field.

        :raises ValidationError: with error messages as list if the validation was not successful.
        """
        if isinstance(value, str) and (HEX_COLOR.match(value) or self.names._spelled(value) in CSS_COLORS):
            return
        raise ValidationError([f"The value of the field '{field_name}' has to be a colour - hex (#16a34a) or a "
                               f"CSS colour name (Green) - but was '{value}'."])

    def normalize(self, value: Any) -> Any:
        """
        Called after a successful validation. What is returned is the value the module gets.

        :param value: The valid value of the field.

        :returns: A name as CSS_COLORS spells it, hex as it is.
        """
        return value if HEX_COLOR.match(value) else self.names.normalize(value)

class Range(Validation):
    """
    Checks if the value is in between a min and max value (exclusive).

    :param min: The min value.
    :param max: The max value.
    :param exclusive: Exclusive or inclusive the given range.
    """

    def __init__(self, min: Optional[Union[int, float]] = None, max: Optional[Union[int, float]] = None,
                 exclusive: bool = True):
        self.min = min
        self.max = max
        self.exclusive = exclusive

    def json_schema(self) -> dict:
        """
        What the validation adds to the JSON Schema of the type of the parameter. It tells the module editor what is
        accepted, while `validate` stays the check.

        :returns: `exclusiveMinimum` and `exclusiveMaximum` if exclusive, else `minimum` and `maximum`. A limit is
        added only if it is an int or a float.
        """
        low, high = (("exclusiveMinimum", "exclusiveMaximum") if self.exclusive else ("minimum", "maximum"))
        keywords = {}
        if type(self.min) in (int, float):
            keywords[low] = self.min
        if type(self.max) in (int, float):
            keywords[high] = self.max
        return keywords

    def validate(self, field_name: str, value: Union[int, float]):
        """
        Called by the __post_init__ of the module.

        :param field_name: The field name.
        :param value: The value of the field.

        :raises ValidationError: with error messages as list if the validation was not successful.
        """
        if self.exclusive:
            if self.min is not None and self.max is not None:
                if value <= self.min or value >= self.max:
                    raise ValidationError([f"The value of the field '{field_name}' has to be "
                                           f"in between '{self.min}' and '{self.max}' but was '{value}'."])
            elif self.min is not None:
                if value <= self.min:
                    raise ValidationError([f"The value of the field '{field_name}' has to be "
                                           f"in bigger than '{self.min}' but was '{value}'."])
            elif self.max is not None:
                if value >= self.max:
                    raise ValidationError([f"The value of the field '{field_name}' has to be "
                                           f"in smaller than '{self.max}' but was '{value}'."])
            else:
                # No min or max limits were given, we do nothing.
                pass
        else:
            if self.min is not None and self.max is not None:
                if value < self.min or value > self.max:
                    raise ValidationError([f"The value of the field '{field_name}' has to be "
                                           f"in between '{self.min}' and '{self.max}' (inclusive) but was '{value}'."])
            elif self.min is not None:
                if value < self.min:
                    raise ValidationError([f"The value of the field '{field_name}' has to be "
                                           f"bigger or equal than '{self.min}' but was '{value}'."])
            elif self.max is not None:
                if value > self.max:
                    raise ValidationError([f"The value of the field '{field_name}' has to be "
                                           f"smaller or equal than '{self.max}' but was '{value}'."])
            else:
                # No min or max limits were given, we do nothing.
                pass


class Regex(Validation):
    """
    Performs a regular expression validation with the given regular expression string.
    Succeeds if the given value matches regex.

    :param regex: The regular expression string to use.
    :param flags: The expression’s behaviour can be modified by specifying a flags value.
    :param error: Error message to raise in case of a validation error.
                  Can be interpolated with `{input}` and `{regex}`.
    """

    def __init__(self, regex: Union[str, bytes, Pattern], flags=0, error: Optional[str] = None):
        self.regex = (re.compile(regex, flags) if isinstance(regex, (str, bytes)) else regex)
        self.error = error or "{input} does not match expected pattern {regex}."

    def json_schema(self) -> dict:
        """
        What the validation adds to the JSON Schema of the type of the parameter. It tells the module editor what is
        accepted, while `validate` stays the check.

        :returns: `pattern`, if the pattern is a str whose flags are only re.UNICODE. Flags such as re.IGNORECASE, an
        inline `(?i)` and bytes patterns can not be put into a JSON Schema pattern. `re.match` anchors at the start,
        so a pattern not starting with `^` is wrapped to be anchored there too. Else nothing.
        """
        pattern = self.regex.pattern
        if not isinstance(pattern, str) or self.regex.flags != re.UNICODE:
            return {}
        return {"pattern": pattern if pattern.startswith("^") else "^(?:" + pattern + ")"}

    def validate(self, field_name: str, value: Any):
        """
        Called by the __post_init__ of the module.

        :param field_name: The field name.
        :param value: The value of the field.

        :raises ValidationError: with error messages as list if the validation was not successful.
        """
        if self.regex.match(value) is None:
            raise ValidationError([self.error.format(input=value, regex=self.regex.pattern)])


class NestedListClassValidation(Validation):
    """
    Checks if the given configuration of a nested class (e.g. List[Threshold]) is correct.

    :param child_class: The nested class used for deserializing the received configuration.
    :param child_field_name: The field name of the nested configuration.
    """

    def __init__(self, child_class, child_field_name: str):
        self.child_class = child_class
        self.child_field_name = child_field_name

    def validate(self, field_name: str, value: Any):
        """
        Called by the __post_init__ of the module.

        :param field_name: The field name.
        :param value: The value of the field.

        :raises ValidationError: with error messages as list if the validation was not successful.
        """
        errors = []
        if field_name != self.child_field_name or type(value) != list:
            errors.append(f"The parameter '{self.child_field_name}' of type 'list' is missing. "
                          f"Got '{field_name}' of type '{type(field_name)}' instead.")
        for input_field in value:
            try:
                self.child_class(**input_field)
            except ValidationError as e:
                errors.extend(e.args[0])
        if errors:
            raise ValidationError(errors)
