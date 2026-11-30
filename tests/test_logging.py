import logging
import os


def test_file_logging_honors_log_file_env_and_avoids_production_log():
    import utils  # noqa: F401 - configures the singleton logger on import

    handlers = [
        handler
        for handler in logging.getLogger("scalping_bot").handlers
        if isinstance(handler, logging.FileHandler)
    ]
    assert handlers, "file handler must be configured"
    configured = os.path.normcase(os.path.normpath(handlers[0].baseFilename))
    expected = os.path.normcase(os.path.normpath(os.path.abspath(os.environ["LOG_FILE"])))
    assert configured == expected
    production = os.path.normcase(
        os.path.normpath(os.path.abspath(os.path.join("logs", "trading.log")))
    )
    assert configured != production
