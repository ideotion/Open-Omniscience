"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism

Copyright (C) 2026 Ideotion

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>.

For inquiries, contact: open-omniscience@ideotion.com
"""

"""
Centralized Logging Configuration for Open Omniscience

This module provides a standardized logging setup for all components,
including file and console logging with consistent formatting.

Author: Ideotion
"""

import contextlib
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from src.monitoring.secret_scrub import protect_handler
from src.utils.console_hold import HeldConsoleHandler

# Ensure audit directory exists. Row 1238: ``OO_AUDIT_DIR`` moves it (the test suite points it at a folder of its own, so a panic
# wipe a test makes never reaches the real logs); the panic wipe erases this same folder, wherever it is.
AUDIT_DIR = Path(os.path.abspath(os.environ.get("OO_AUDIT_DIR") or (Path(__file__).parent.parent.parent / "audit")))
AUDIT_DIR.mkdir(exist_ok=True, parents=True)

#: Row 1238: the log files the app's modules set up in ``AUDIT_DIR`` (``setup_logging(name)`` writes ``<name>.log``). The panic wipe
#: erases these, their rotations and their lock and temp files, and nothing else in the folder, so a folder ``OO_AUDIT_DIR`` names
#: that holds other programs' logs keeps them. tests/test_panic_wipe_audit_logs_row1238.py checks every ``setup_logging`` call in
#: ``src`` names one of these; a file set up under another name in this process is added to ``OPENED_LOG_FILES`` and erased too.
APP_LOG_FILES = (
    "api.log",
    "api.keyword.log",
    "api.keyword_analysis.log",
    "duckduckgo.log",
    "services.article_intelligence.log",
    "source_management_api.log",
    "source_manager.log",
)
#: Rotations the handlers keep (``backupCount``): the wipe takes ``<file>.1`` .. ``<file>.5`` as the app's, no other number.
LOG_ROTATIONS = 5
OPENED_LOG_FILES: set[str] = set()


def setup_logging(
    name: str, log_file: str | None = None, level: int = logging.INFO
) -> logging.Logger:
    """
    Set up a logger with file and console handlers.

    Args:
        name: Name of the logger (e.g., "scraper", "api").
        log_file: Name of the log file (default: {name}.log).
        level: Logging level (default: INFO).

    Returns:
        Configured logger instance.
    """
    if log_file is None:
        log_file = f"{name}.log"

    # Create logger
    logger = logging.getLogger(name)
    logger.setLevel(level)

    # Avoid duplicate handlers
    if logger.handlers:
        return logger

    # File handler (rotating log)
    file_path = AUDIT_DIR / log_file
    OPENED_LOG_FILES.add(file_path.name)
    file_handler = RotatingFileHandler(
        filename=file_path,
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=LOG_ROTATIONS,
        encoding="utf-8",
    )
    file_handler.setLevel(level)

    # Console handler: held while the terminal panel is drawn in this window (console_hold)
    console_handler = HeldConsoleHandler()
    console_handler.setLevel(level)

    # Formatter
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    file_handler.setFormatter(formatter)
    console_handler.setFormatter(formatter)

    # Add handlers. Each is behind the passphrase filter: a record any module writes through this logger (a
    # ``logger.exception`` among them) carries what the exception said, and the audit file keeps it.
    logger.addHandler(protect_handler(file_handler))
    logger.addHandler(protect_handler(console_handler))
    return logger


def scrub_api_log_for_server(name: str = "api", log_file: str = "api.log") -> dict:
    """Row 1237 (R1111), moved by row 1255: past search text out of the api log and its rotations, called by the server's own
    start path (``src.api.main._serve``) only. It used to run inside :func:`setup_logging`, so every process that imported
    ``src.api.main`` ran it: re-analysis workers (spawn and forkserver re-import the main module before the child knows its
    parent) and command-line subcommands beside a live server, any of which could replace the file under the server's handler.
    Row 1241 (R1112, R1131): then past typed text out of the other logs (``log_typed_scrub``), the same way.

    Each logger's own file handler is closed first and reopens on its next record (a ``FileHandler`` whose stream is ``None``
    opens it again), so the rewrite replaces a file nothing in this process holds open (Windows refuses to replace an open
    file) and later lines go to the new file. Records logged before this call are in the file and are kept as they were."""
    from src.utils.log_query_scrub import STATE as scrub_state
    from src.utils.log_query_scrub import scrub_api_logs
    from src.utils.log_typed_scrub import LOG_FILES, scrub_typed_logs
    from src.utils.log_typed_scrub import STATE as typed_state

    targets = {os.path.abspath(AUDIT_DIR / f) for f in (log_file, *LOG_FILES)}
    owners = {name, *(f[: -len(".log")] for f in LOG_FILES)}
    # One file handler per logger (``setup_logging`` adds one); found in a comprehension, its own frame (no loop under the try below).
    held = [h for n in sorted(owners) for h in logging.getLogger(n).handlers
            if isinstance(h, logging.FileHandler) and os.path.abspath(h.baseFilename) in targets]
    _hold_handlers(held)
    try:
        state = scrub_api_logs(AUDIT_DIR, log_file)
        scrub_typed_logs(AUDIT_DIR)
    finally:
        _release_handlers(held)
    logger = logging.getLogger(name)
    if scrub_state.get("left"):
        logger.warning(
            "Past search text could not be removed from %d api log item(s) (a file, or the log folder); the next start tries again (row 1237)",
            len(scrub_state["left"]),
        )
    if typed_state.get("left"):
        logger.warning(
            "Past typed text could not be removed from %d log item(s) (a file, or the log folder); the next start tries again (row 1241)",
            len(typed_state["left"]),
        )
    return state


def _hold_handlers(held: list[logging.FileHandler]) -> None:
    """Take each handler's lock and close its file (it reopens on its next record)."""
    for h in held:
        h.acquire()
        stream = h.stream
        if stream is not None:
            h.stream = None  # type: ignore[assignment]
            with contextlib.suppress(Exception):
                stream.flush()
            with contextlib.suppress(Exception):
                stream.close()


def _release_handlers(held: list[logging.FileHandler]) -> None:
    for h in reversed(held):
        with contextlib.suppress(Exception):
            h.release()


def uvicorn_log_config() -> dict:
    """The server's own logging configuration (``uvicorn.config.LOGGING_CONFIG``) with every one of its handlers behind the
    passphrase filter (``secret_scrub.SecretFilter``): the server writes the exception that escaped the application to the
    console as it made its message (``Exception in ASGI application``), and the console of a launcher can be a file. A copy,
    never the module's own dictionary: that is the server's, and a second server in the process would otherwise inherit it.

    The access handler's formatter is ours (``src/utils/access_log.py``): the server's unpacks five arguments from every record,
    and the filter hands it a record with none when it withheld the line or rewrote it as one text, which made the logging module
    print ``--- Logging error ---`` for each such request and write no access line."""
    import copy

    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["oo_passphrase"] = {"()": "src.monitoring.secret_scrub.SecretFilter"}
    for handler in config["handlers"].values():
        handler["filters"] = [*handler.get("filters", []), "oo_passphrase"]
        if handler.get("class") == "logging.StreamHandler":
            handler["class"] = "src.utils.console_hold.HeldConsoleHandler"  # the window is the terminal panel's while it draws
    config["formatters"]["access"]["()"] = "src.utils.access_log.AccessFormatter"
    return config


# Example usage
if __name__ == "__main__":
    # Test logger
    logger = setup_logging("test")
    logger.info("This is a test log message.")
