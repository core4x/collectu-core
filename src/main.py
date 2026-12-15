"""
The Collectu Core!

Visit:      https://collectu.de
Contact:    info@collectu.de
"""
import logging
import os
import sys
import time
import atexit

# Internal imports.
import config
import data_layer

logger = logging.getLogger()
"""The logger instance."""


def exit_handler():
    """
    This function gets called when the application exits.

    Note: The exit function is not called when the program is killed by a signal,
    when a Python fatal internal error is detected, or when os._exit() is called.
    """
    logger.info("Thank you for using {0}!".format(config.APP_NAME))
    # Export what is still held: atexit does not run before the app restarts itself (os.execv), but this does.
    telemetry = sys.modules.get("utils.telemetry")
    if telemetry is not None:
        telemetry.stop()


# This is the entrypoint of the application.
if __name__ == "__main__":
    exit_code: int = 0
    pipeline = None
    library = None
    try:
        # Set /src as working directory.
        os.chdir(sys.path[0])

        # Check the python version.
        if sys.version_info < (3, 11):
            raise Exception("Python 3.11 or a more recent version is required.")

        # Set up the logging.
        import utils.logging

        utils.logging.start(logger)

        logger.info("Current Python version is {0}".format(sys.version))

        # Exit handler.
        atexit.register(exit_handler)

        # Internal imports.
        # Caution: Make sure we have set the environment variables, before you (globally) try to access them.
        # Imported after configuring the logger, since importing can already cause log messages.
        import utils.initialization

        # Set the default environment variables and install plugins defined in the settings file.
        settings_updated = utils.initialization.load_and_process_settings_file()

        # Check if all requirements of third party packages are met.
        utils.initialization.check_installed_app_packages()

        import configuration_library
        from pipeline import Pipeline
        import utils.arg_parser
        import utils.hierarchy
        import utils.mothership_interface
        import utils.plugin_interface
        import utils.hub_connection
        import utils.updater
        import utils.telemetry

        # Export the metrics and logs of the app with OpenTelemetry, if an endpoint is named. Independent of the api.
        # As soon as the settings are loaded, so the loading of the modules and the configuration is exported too.
        # The version first: the export names it, and the update check would determine it only later.
        utils.updater.determine_version()
        utils.telemetry.start()

        # Load all available modules.
        utils.plugin_interface.load_modules()

        # Check if additional commands are given.
        utils.arg_parser.process_commands()

        if bool(int(os.environ.get('INITIAL_DOWNLOAD', '1'))) and (
                settings_updated and len(data_layer.registered_modules) == 0):
            if bool(os.environ.get('HUB_API_ACCESS_TOKEN', False)):
                utils.hub_connection.download_modules(requested_module_types="minimal")
            else:
                logger.warning(
                    "Could not initially download modules from hub since no HUB_API_ACCESS_TOKEN was provided.")

        library = configuration_library.ConfigurationLibrary()
        library.start()
        pipeline = Pipeline(library)
        utils.telemetry.watch(pipeline)

        if bool(int(os.environ.get('API', '1'))):
            # Once we set up the logger and initialized everything, we can import the other things.
            # This guarantees, that we already have set all environment variables.
            try:
                import interface.api_v1.app

                # Start the API.
                interface.api_v1.app.start(pipeline)
            except Exception as e:
                logger.error("Could not start api ({0}). Do you have a valid git access token?"
                             .format(str(e)), exc_info=config.EXC_INFO)
        elif bool(int(os.environ.get('MCP', '0'))):
            logger.error("In order to use the mcp, enable the api.")

        # The frontend is served by the api itself, on the same port.

        pipeline.auto_start()

        # Start the mothership reporting.
        utils.mothership_interface.start(pipeline)

        commits = utils.updater.check_for_updates()
        if commits:
            logger.warning(f"{commits} update(s) can be applied. Updating will overwrite any local changes and restart the application.")
        elif commits == 0:
            logger.info(f"{config.APP_NAME} is up-to-date.")

        # This loop is needed to keep the main script alive. Otherwise, the application and all daemon threads are closed.
        timer: int = 10
        """Time in seconds a function below will be called."""
        counter: int = timer
        while data_layer.running:
            if counter >= timer:
                counter = 0
                # This is called every 'timer' seconds.

                # If the internet connection is broken during initialization
                # (e.g., if the auto-start of collectu runs before the user configures the VPN),
                # the username cannot be retrieved. In that case, we will retry.
                if (os.environ.get("HUB_API_ACCESS_TOKEN", False) and
                        os.environ.get("REPORT_TO_HUB", False) and
                        not os.environ.get("HUB_USERNAME", False)):
                    try:
                        # Third party imports.
                        try:
                            import requests
                        except ImportError:
                            logger.error(
                                "Could not get your current username. "
                                "Authentication with hub '{0}' failed. Requests package is not installed."
                                .format(config.HUB_TEST_TOKEN_ADDRESS)
                            )
                        else:
                            response = requests.get(
                                url=config.HUB_TEST_TOKEN_ADDRESS,
                                timeout=(5, 5),
                                headers={"Authorization": f"Bearer {os.environ.get('HUB_API_ACCESS_TOKEN')}"})
                            response.raise_for_status()
                            username = response.json().get("username")
                            logger.info("Your authentication token belongs to {0}.".format(username))
                            os.environ["HUB_USERNAME"] = username
                            # The enterprise level of the ISA-95 hierarchy is this account,
                            # so the unified namespace path only becomes resolvable here.
                            utils.hierarchy.refresh()
                    except Exception as e:
                        logger.error("Could not get your current username. "
                                     "Authentication with hub '{0}' failed. You may be using an invalid api access token: {1}. "
                                     "Please check or create an api access token on your hub profile."
                                     .format(config.HUB_TEST_TOKEN_ADDRESS, str(e)), exc_info=config.EXC_INFO)

            counter += 1
            time.sleep(1)

    except KeyboardInterrupt:
        exit_code: int = 0
    except Exception as e:
        exit_code = 1
        logger.critical("A critical error occurred: {0}".format(str(e)), exc_info=config.EXC_INFO)
    finally:
        if pipeline is not None:
            pipeline.stop()
        if library is not None:
            # Writes the changes still queued - its worker is a daemon thread, which would end with the app.
            library.close()
        data_layer.running = False
    # Not part of finally, where it would replace a SystemExit passing through - such as the one of the command line,
    # with 1 for an unknown configuration file or 2 for an invalid option - and with it its exit code.
    sys.exit(exit_code)
