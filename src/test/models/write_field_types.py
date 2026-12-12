"""
Write field_types.json: what is stored for each type of parameter and each value in test_models_field_types.py.

Run from src: 'python -m test.models.write_field_types'. With '--compare', nothing is written: the number of values
stored differently than in the table is printed for each type.
"""
import json
import sys

# Internal imports.
from test.models.test_models_field_types import ANNOTATIONS, INPUTS, TABLE, key, outcome


def _table() -> dict[str, str]:
    """
    :returns: The outcome of every type and value, by their key.
    """
    return {key(label, value): outcome(annotation, value)
            for label, annotation in ANNOTATIONS.items() for value in INPUTS}


def main(arguments: list[str]):
    table = _table()
    if "--compare" not in arguments:
        TABLE.write_text(json.dumps(table, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8",
                         newline="\n")
        print(f"{len(table)} entries written to {TABLE}.")
        return
    before = json.loads(TABLE.read_text(encoding="utf-8"))
    total = 0
    for label in ANNOTATIONS:
        count = sum(table[key(label, value)] != before[key(label, value)] for value in INPUTS)
        if count:
            print(f"{label}: {count}")
            total += count
    print(f"total: {total}")


if __name__ == "__main__":
    main(sys.argv[1:])
