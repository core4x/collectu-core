"""
A developer script, no test: validate configuration files and print their errors, to compare them before and after a
change of the validation.

Run from src: 'python -m test.models.validate_configurations ../configuration/*.yml > <a file outside the repository>'.
It prints {file name: {module id: sorted errors}} as JSON. Nothing is downloaded: a module which is not installed is an
error. Keep the output out of the repository: the configurations are the user's own.
"""
import json
import logging
import pathlib
import sys


def main(names: list[str]):
    logging.disable(logging.WARNING)
    # Imported here: importing them sets up the app, which is not wanted when this file is only imported.
    import utils.plugin_interface
    import configuration_validation

    utils.plugin_interface.load_modules()
    result = {}
    for name in names:
        text = pathlib.Path(name).read_text(encoding="utf-8")
        _, _, errors = configuration_validation.validate(text, downloads=[])
        result[pathlib.Path(name).name] = {module_id: sorted(messages) for module_id, messages in errors.items()}
    print(json.dumps(result, indent=1, sort_keys=True, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1:])
