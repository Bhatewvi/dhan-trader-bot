"""Shared test configuration.

Redirects the application log to a temporary file before any test module
imports config/utils, so test runs never pollute the production
logs/trading.log used by real paper sessions. A deliberately provided
LOG_FILE environment variable still wins.
"""

import os
import tempfile

os.environ.setdefault(
    "LOG_FILE", os.path.join(tempfile.gettempdir(), "dhan_trader_bot_test.log")
)
