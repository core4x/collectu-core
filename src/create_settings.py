"""
Creates the settings file with the defaults, so it can be edited before the first start:

    python src/create_settings.py

The install scripts do so as well. Without it, the first start creates the file. An existing one is left as it is.
"""
import os
import sys

# Internal imports.
import config
import utils.initialization


def main():
    """
    Create the settings file and print where it is.
    """
    # The app runs in its src folder as well (see main.py).
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.abspath(os.path.join("..", config.SETTINGS_FILENAME))
    if os.path.exists(path):
        print(f"The settings file exists already: {path}")
        return
    utils.initialization.complete_settings_file(path)
    if not os.path.exists(path):
        # The reason was logged.
        sys.exit(f"The settings file could not be created: {path}")
    _hand_over(path)
    print(f"Created the settings file: {path}")


def _hand_over(path: str):
    """
    Give the settings file to whom the installation belongs to. The install script is run as root, and the user would
    not be allowed to edit the file otherwise.

    :param path: The path of the settings file.
    """
    if hasattr(os, "chown"):
        owner = os.stat(os.path.dirname(path))
        try:
            os.chown(path, owner.st_uid, owner.st_gid)
        except PermissionError:
            # Only root may give a file away, and nobody else has to.
            pass


if __name__ == "__main__":
    main()
