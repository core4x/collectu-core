"""
Validation functions for checking that data input fulfills the module requirements.

A requirement is read once, the first time it is used, into functions checking a data object
(see `_compile_requirement`): validating a data object then only runs those functions, rather
than reading the requirement's text again for every data object.
"""
import ast
import functools
import operator
from typing import Callable, Tuple, Union, List, Dict, Any

OPERATORS: Dict[str, Callable[[Any, Any], bool]] = {
    '==': operator.eq,
    '!=': operator.ne,
    '>=': operator.ge,
    '<=': operator.le,
    '<': operator.lt,
    '>': operator.gt,
}
"""
The comparison operators a requirement may use.

Comparisons are applied through these functions rather than by building a Python expression
and calling eval() on it. The right-hand side of a requirement is authored with the module,
but the left-hand side is a *data value*: interpolated into an expression inside quotes, a
value carrying a quote character would escape into the expression and run as code. Data
reaches this function straight from an input module (an mqtt payload, an opc ua node), which
would make that a remote code execution path.
"""

DATA_TYPES: tuple[str, ...] = ("str", "bool", "int", "float", "number", "list",
                               "strs", "bools", "ints", "floats", "numbers", "image", "images")
"""
The data types a 'key ... with <type>' expression may name, several joined by '/'. An `image` is an array as OpenCV
reads and writes one: height x width, or height x width x channels (see `is_image`).
"""


def is_image(value: Any) -> bool:
    """
    Whether a value is an image: an array of two or three dimensions, such as a numpy array - known by its `dtype` and
    `shape`, since the Core does not require numpy.
    """
    shape = getattr(value, "shape", None)
    return hasattr(value, "dtype") and isinstance(shape, tuple) and len(shape) in (2, 3)

Check = Callable[[dict], Tuple[bool, List[str]]]
"""A compiled expression or requirement: whether a data object fulfils it, and the messages saying why not."""


class ValidationError(Exception):
    """
    Base class for validation errors.
    """
    pass


def _compare(left: Any, comparison_operator: str, right: Any) -> bool:
    """
    Apply a comparison operator from a requirement.

    :param left: The left-hand operand, usually a value taken from the data object.
    :param comparison_operator: One of the keys of {@link OPERATORS}.
    :param right: The right-hand operand.

    :returns: The result of the comparison.
    """
    try:
        function = OPERATORS[comparison_operator]
    except KeyError:
        raise Exception(f"'{comparison_operator}' is an unknown operator.")
    return function(left, right)


def _as_literal(token: str) -> Any:
    """
    Read the right-hand side of a 'value' expression.

    Numbers, booleans and None are taken as the literal they spell; anything else is taken as
    the string it is written as, so '(value state == init)' compares against "init".

    :param token: The token as written in the requirement.

    :returns: The parsed value.
    """
    try:
        return ast.literal_eval(token)
    except (ValueError, SyntaxError):
        return token


def _check_data_type(data_type: str):
    """
    Make sure every data type a 'key ... with <type>' expression names is known.

    :param data_type: The data types, several joined by '/'.

    :raises Exception: If one of them is unknown.
    """
    for name in data_type.split("/"):
        if name not in DATA_TYPES:
            raise Exception(f"Unknown data type '{name}'.")


@functools.lru_cache(maxsize=256)
def _type_check(data_type: str) -> Callable[[Any], bool]:
    """
    Compile the data types of a 'key ... with <type>' expression into a function checking a value.

    :param data_type: The data types, several joined by '/', each one of DATA_TYPES.

    :returns: The function: True if the value is of one of the types.

    :raises Exception: If one of the types is unknown.
    """
    _check_data_type(data_type)
    names = data_type.split("/")
    # The type names a single value may have, and those every item of a list may have, for each list type.
    scalar = {name for name in names if name in ("str", "bool", "int", "float")}
    if "number" in names:
        scalar |= {"int", "float"}
    any_list = "list" in names
    image = "image" in names
    image_list = "images" in names
    item_types = [{"int", "float"} if name == "numbers" else {name[:-1]}
                  for name in names if name in ("strs", "bools", "ints", "floats", "numbers")]

    def check(value: Any) -> bool:
        if type(value).__name__ in scalar:
            return True
        if image and is_image(value):
            return True
        if isinstance(value, list):
            if any_list:
                return True
            if image_list and all(is_image(item) for item in value):
                return True
            for allowed in item_types:
                if all(type(item).__name__ in allowed for item in value):
                    return True
        return False

    return check


def _is_same_data_type(data_type: str, value: Any) -> bool:
    """
    Check if the data type of a value matches the given one.

    :param data_type: The data type, several joined by '/', each one of DATA_TYPES.
    :param value: The value.

    :returns: True if it is of one of the types, otherwise false.
    """
    return _type_check(data_type)(value)


def _key_expression(variables: List[str]) -> Check:
    """
    Compile a 'key' expression: '(key a)', '(key !a)', '(key *)', each optionally followed by 'with <type>'.

    :param variables: The words of the expression.

    :returns: The check.
    """
    name = variables[1]
    excluded = name[1:] if name[0] == '!' else None
    data_type = None
    is_of_type = None
    if len(variables) >= 3 and variables[2] == "with":
        data_type = variables[3]
        is_of_type = _type_check(data_type)

    def check(data: dict) -> Tuple[bool, List[str]]:
        valid = True
        messages: List[str] = []
        if data_type is not None:
            for key, value in data.items():
                # '!a' checks every key except a, '*' every key, and 'a' only a.
                if excluded is not None:
                    if key == excluded:
                        continue
                elif name != '*' and key != name:
                    continue
                if not is_of_type(value):
                    valid = False
                    messages.append(f"The value '{value}' of key '{key}' is not of type {data_type} "
                                    f"but was {type(value).__name__}.")
        # Whether the key exists. '!a' followed by 'with' means every key except a, so a may exist then.
        if excluded is not None:
            if data_type is None and excluded in data:
                valid = False
                messages.append(f"The key '{excluded}' should not be in the data object but was.")
        elif name == '*':
            if not data:
                valid = False
                messages.append("There should be at least one key in the data object.")
        elif name not in data:
            valid = False
            messages.append(f"The key '{name}' should be in the data object but wasn't.")
        return valid, messages

    return check


def _keys_expression(variables: List[str]) -> Check:
    """
    Compile a 'keys' expression, which compares the number of keys: '(keys == 2)'.

    :param variables: The words of the expression.

    :returns: The check.
    """
    comparison_operator, number = variables[1], variables[2]
    if comparison_operator not in OPERATORS:
        raise Exception(f"'{comparison_operator}' is an unknown operator for checking the length of the data object.")
    if not number.isdigit():
        raise Exception(f"'{number}' is not a valid number for checking the length of the data object.")
    count = int(number)

    def check(data: dict) -> Tuple[bool, List[str]]:
        if _compare(len(data), comparison_operator, count):
            return True, []
        return False, [f"The length of the data object should be '{comparison_operator} {number}' "
                       f"but was '{len(data)}'."]

    return check


def _length_of_all_expression(variables: List[str]) -> Check:
    """
    Compile a 'length' expression about every list of the data object, or every one but one key:
    '(length * == 2)', '(length * equal)', '(length !event equal)'.

    :param variables: The words of the expression.

    :returns: The check.
    """
    excluded = variables[1][1:] if variables[1][0] == '!' else None
    comparison_operator = variables[2]
    if comparison_operator in OPERATORS:
        number = variables[3]
        if not number.isdigit():
            raise Exception(f"'{number}' is not a valid number for checking the length of a list.")
        length = int(number)
        message = f"All values should be lists of length '{comparison_operator} {number}'."

        def check(data: dict) -> Tuple[bool, List[str]]:
            for key, value in data.items():
                if key == excluded:
                    continue
                if not isinstance(value, list) or not _compare(len(value), comparison_operator, length):
                    return False, [message]
            return True, []

        return check

    if comparison_operator == 'equal':
        def check_equal(data: dict) -> Tuple[bool, List[str]]:
            lengths = set()
            for key, value in data.items():
                if key == excluded:
                    continue
                if type(value) is not list:
                    return False, ["All values should be lists of the same length."]
                lengths.add(len(value))
            if len(lengths) > 1:
                return False, ["All values should be lists of the same length."]
            return True, []

        return check_equal

    raise Exception(f"'{comparison_operator}' is an unknown operator for checking the length of a list.")


def _length_of_key_expression(variables: List[str]) -> Check:
    """
    Compile a 'length' expression about the list of one key, compared with a number or with the list of another key:
    '(length a == 2)', '(length a == b)'.

    :param variables: The words of the expression.

    :returns: The check.
    """
    name, comparison_operator, other = variables[1], variables[2], variables[3]
    if comparison_operator not in OPERATORS:
        raise Exception(f"'{comparison_operator}' is an unknown operator for comparing the length of lists.")
    length = int(other) if other.isdigit() else None

    def check(data: dict) -> Tuple[bool, List[str]]:
        if name not in data:
            return False, [f"The key '{name}' was not found in the data object."]
        value = data[name]
        if not isinstance(value, list):
            return False, [f"The value of key '{name}' should be a list."]
        if length is not None:
            if _compare(len(value), comparison_operator, length):
                return True, []
            return False, [f"The length of the list from key '{name}' should be '{comparison_operator} {other}' "
                           f"but was '{len(value)}'."]
        if other not in data:
            return False, [f"The key '{other}' was not found in the data object."]
        if not isinstance(data[other], list):
            return False, [f"The value of key '{other}' should be a list."]
        if _compare(len(value), comparison_operator, len(data[other])):
            return True, []
        return False, [f"The length of the list from key '{name}' should be '{comparison_operator} "
                       f"{len(data[other])}' but was '{len(value)}'."]

    return check


def _value_expression(variables: List[str]) -> Check:
    """
    Compile a 'value' expression, which compares the value of a key: '(value a == 1)', '(value state == init)'.

    :param variables: The words of the expression.

    :returns: The check.
    """
    name, comparison_operator, token = variables[1], variables[2], variables[3]
    if comparison_operator not in OPERATORS:
        raise Exception(f"'{comparison_operator}' is an unknown operator for comparing values.")
    literal = _as_literal(token)

    def check(data: dict) -> Tuple[bool, List[str]]:
        if name not in data:
            return False, [f"The key '{name}' was not found in the data object."]
        value = data[name]
        valid = _compare(value, comparison_operator, literal)
        if valid:
            return valid, []
        return valid, [f"The value of the key '{name}' should be '{comparison_operator} {token}' but was '{value}'."]

    return check


def _compile_expression(expression: str) -> Check:
    """
    Compile a single expression of a requirement - the text between a pair of brackets holding no further brackets.
    Its words are read once, so an unknown keyword, operator, number or data type is reported when the requirement
    is compiled, whatever the data.

    :param expression: The expression, e.g. 'key a with int'.

    :returns: The check. It raises if a comparison fails, e.g. a text compared with a number by '<'.

    :raises Exception: If the expression can not be read.
    """
    try:
        variables = expression.split(" ")
        kind = variables[0]
        if kind == "key":
            check = _key_expression(variables)
        elif kind == "keys":
            check = _keys_expression(variables)
        elif kind == "length":
            if variables[1] == '*' or variables[1][0] == '!':
                check = _length_of_all_expression(variables)
            else:
                check = _length_of_key_expression(variables)
        elif kind == "value":
            check = _value_expression(variables)
        else:
            raise Exception(f"Unknown expression: '{expression}'.")
    except Exception as e:
        raise Exception(f"Could not evaluate expression '{expression}': " + str(e))

    def evaluate(data: dict) -> Tuple[bool, List[str]]:
        try:
            valid, messages = check(data)
            if type(valid) is not bool:
                raise Exception(f"Evaluation of expression '{expression}' did not return a boolean.")
        except Exception as e:
            raise Exception(f"Could not evaluate expression '{expression}': " + str(e))
        return valid, messages

    return evaluate


def _join(node: ast.AST) -> Callable[[dict], bool]:
    """
    Compile what joins the expressions of a requirement - 'and', 'or', 'not', brackets and the names standing for
    the expressions - into a function of the results of the expressions. Nothing else is accepted, so a requirement
    is never run as code.

    :param node: The parsed text, the expressions replaced by names.

    :returns: The function, taking the result of each expression by its name.

    :raises Exception: For anything but these.
    """
    if isinstance(node, ast.BoolOp):
        operands = [_join(value) for value in node.values]
        if isinstance(node.op, ast.And):
            return lambda results: all(operand(results) for operand in operands)
        return lambda results: any(operand(results) for operand in operands)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        operand = _join(node.operand)
        return lambda results: not operand(results)
    if isinstance(node, ast.Name):
        name = node.id
        if not name.startswith("_expression_"):
            raise Exception(f"'{name}' is neither an expression in brackets nor 'and', 'or' or 'not'.")
        return lambda results: results[name]
    if isinstance(node, ast.Constant) and type(node.value) is bool:
        value = node.value
        return lambda results: value
    raise Exception(f"Only expressions in brackets joined by 'and', 'or' and 'not' are allowed, "
                    f"not '{ast.unparse(node)}'.")


@functools.lru_cache(maxsize=1024)
def _compile_requirement(requirement: str) -> Check:
    """
    Compile a requirement: its innermost expressions into checks, and what joins them ('and', 'or', 'not' and the
    brackets around them) into a function of their results (see `_join`).

    Cached by the text of the requirement, so each one is compiled once. A requirement which can not be compiled
    raises every time it is used.

    :param requirement: The requirement, starting with '(' and ending with ')'.

    :returns: The check.

    :raises Exception: If the requirement can not be read.
    """
    if not requirement[0] == "(" or not requirement[-1] == ")":
        raise Exception(f"Could not evaluate requirement '{requirement}': "
                        f"A requirement has to start with '(' and end with ')'.")
    # Extract the single expressions from the string. An expression is defined to be in between '(' and ')'.
    open_brackets = []
    expressions = []
    for index, char in enumerate(requirement):
        if char == '(':
            open_brackets.append(index)
        if char == ')':
            expressions.append(requirement[open_brackets.pop() + 1:index])
    # Only the innermost expressions are checks; the others are made of them.
    expressions = [expression for expression in expressions if '(' not in expression and ')' not in expression]
    checks = [(expression, _compile_expression(expression)) for expression in expressions]

    # Each innermost expression, with its brackets, becomes a name the result of its check is given as.
    names: dict[str, str] = {}
    joined = requirement
    for expression in expressions:
        if expression not in names:
            names[expression] = f"_expression_{len(names)}"
            joined = joined.replace("(" + expression + ")", names[expression])
    try:
        join = _join(ast.parse(joined, mode="eval").body)
    except Exception as e:
        raise Exception(f"Could not evaluate requirement '{requirement}': " + str(e))

    def evaluate(data: dict) -> Tuple[bool, List[str]]:
        results: dict[str, bool] = {}
        messages: List[str] = []
        for expression, check in checks:
            expression_valid, expression_messages = check(data)
            results[names[expression]] = expression_valid
            messages.extend(expression_messages)
        return join(results), messages

    return evaluate


def check_requirements(requirements: List[str]):
    """
    Compile requirements without validating any data, to report a requirement which can not be read before the first
    data object reaches it.

    :param requirements: The requirements.

    :raises ChildProcessError: For the first requirement which can not be read.
    """
    for requirement in requirements or []:
        try:
            _compile_requirement(requirement.strip())
        except Exception as e:
            raise ChildProcessError(f"Could not evaluate requirement '{requirement}': " + str(e))


def format_message(messages: List[Dict[str, Union[List[str], str]]]) -> List[str]:
    """
    This function flattens the message object from the validate function.
    Means, the dictionary is converted to a simple list of all messages.
    The requirement entries are placed inside the message string. Each list element starts with \n.
    If no message for a requirement exists, it is removed.

    :param messages: The message object received from the validate function.

    :returns: A list of all messages.
    """
    formatted_messages = []

    # The messages object looks like this:
    # [{'requirement': '(key * with str/int/bool)',
    # 'messages': ["Value '1.89' of key 'additionalProp1' is not of type str/int/bool."]}]
    # We format it to this:
    # ["(key * with str/int/bool): Value '1.89' of key 'additionalProp1' is not of type str/int/bool."]
    for item in messages:
        messages_per_req = item.get("messages", [])
        requirement = item.get("requirement", "(Unknown requirement)")
        for message in messages_per_req:
            formatted_messages.append(f"\n{requirement}: {message}")
    # Remove duplicates from the list.
    formatted_messages = list(dict.fromkeys(formatted_messages))
    return formatted_messages


def validate(data: dict, requirements: List[str]) -> Tuple[bool, int, List[Dict[str, Union[List[str], str]]]]:
    """
    Validates the given data in dependence of the requirements.

    :param data: The fields or the tags of a data object.
    :param requirements: The requirements, of which at least one has to be fulfilled.

    :returns: Is the data valid, the index of the first valid requirement (-1 if no requirement is valid),
    and a dict with the requirement (key: requirement) and the according validation messages (key: messages).

    :raises ChildProcessError: If a requirement can not be read, or a comparison fails.
    """
    messages: List[Dict[str, Union[List[str], str]]] = []
    if not requirements:
        # If there are no requirements (empty list), we directly return.
        return True, -1, messages

    requirement_index = -1
    for index, requirement in enumerate(requirements):
        try:
            requirement_valid, requirement_messages = _compile_requirement(requirement.strip())(data)
        except Exception as e:
            raise ChildProcessError(f"Could not evaluate requirement '{requirement}': " + str(e))
        messages.append({"requirement": requirement, "messages": requirement_messages})
        if requirement_valid and requirement_index == -1:
            requirement_index = index
    return requirement_index != -1, requirement_index, messages
