#!/bin/bash
set -e

# List of directories that need to be writable.
REQUIRED_DIRS=(
    "/collectu-core/configuration"
    "/collectu-core/logs"
    "/collectu-core/data"
    "/collectu-core/src/modules/inputs"
    "/collectu-core/src/modules/outputs"
    "/collectu-core/src/modules/processors"
    "/collectu-core/src/interface"
    # The git directory of the interface submodule. Its src/interface/.git only points here, so a volume on
    # src/interface needs one here as well - or a recreated container leaves that pointer dangling.
    "/collectu-core/.git/modules"
)

# The custom module folder, if one is set: a volume mounted there is owned by root until here. It is
# imported as the package `modules.<name>`, so only an identifier is a valid name - which also keeps
# a value like `../..` from turning the chown below on anything outside the modules.
if [ -n "${CUSTOM_MODULE_FOLDER:-}" ]; then
    if [[ "${CUSTOM_MODULE_FOLDER}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
        REQUIRED_DIRS+=("/collectu-core/src/modules/${CUSTOM_MODULE_FOLDER}")
    else
        echo "Warning: CUSTOM_MODULE_FOLDER '${CUSTOM_MODULE_FOLDER}' is no valid folder name (letters, digits, underscores) (skipping)."
    fi
fi

echo "Ensuring permissions for mounted volumes..."
for dir in "${REQUIRED_DIRS[@]}"; do
    # Create the directory if it doesn't exist (e.g., if volume wasn't mounted).
    mkdir -p "$dir"
    # Attempt chown — may fail if running as non-root (e.g. Kubernetes).
    chown -R appuser:appuser "$dir" 2>/dev/null || echo "Warning: Could not chown '$dir' (skipping)."
done

# Path to the mounted git access token.
GIT_ACCESS_TOKEN_PATH="/collectu-core/git_access_token.txt"
if [ -f "$GIT_ACCESS_TOKEN_PATH" ]; then
    chown appuser:appuser "$GIT_ACCESS_TOKEN_PATH" 2>/dev/null || echo "Warning: Could not chown git access token (skipping)."
    chmod 600 "$GIT_ACCESS_TOKEN_PATH" 2>/dev/null || echo "Warning: Could not chmod git access token (skipping)."
fi

echo "Starting Collectu Core..."

# Use gosu to drop to appuser if running as root, otherwise exec directly.
if [ "$(id -u)" = "0" ]; then
    if [ "${RUN_AS_ROOT}" = "1" ]; then
        echo "RUN_AS_ROOT=1 — running as root."
        exec python main.py
    else
        exec gosu appuser python main.py
    fi
else
    exec python main.py
fi
