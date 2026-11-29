# spec: specs/proc_lib/project_log.spec.md
"""The project's one logging module: a log per module and one common log, through this file only.

Carried by headspec (`headspec shared`); a change belongs there, not in this copy. Every module gets its
logger from `get_logger`, which writes `<log dir>/<module>.log` and `<log dir>/common.log`, both rotated,
so a run's story is readable per module and as a whole.
"""

from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

__all__ = ["COMMON_LOG", "configure", "get_logger"]

COMMON_LOG = "common"
_MAX_BYTES = 5_000_000
_BACKUPS = 3
_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_directory = Path("logs")


def configure(directory: Path) -> None:
    """Where the log files go; call once at start, before the first `get_logger`."""
    global _directory
    _directory = directory


def _handler(name: str) -> logging.Handler:
    _directory.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        _directory / f"{name}.log", maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter(_FORMAT))
    return handler


def get_logger(module: str) -> logging.Logger:
    """The logger of one module: its own file and the common one. Asking twice adds no second handler."""
    logger = logging.getLogger(f"project.{module}")
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(_handler(module))
        logger.addHandler(_handler(COMMON_LOG))
    return logger
