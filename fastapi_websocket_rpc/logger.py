from __future__ import annotations

import logging
import os
from enum import Enum
from typing import TYPE_CHECKING

from typing_extensions import override

if TYPE_CHECKING:
    from loguru import Logger

ENV_VAR = "WS_RPC_LOGGING"


class LoggingModes(Enum):
    """Select the output for loggers under the fastapi_ws_rpc namespace."""

    NO_LOGS = 0
    UVICORN = 1
    SIMPLE = 2
    LOGURU = 3


# The other modes leave the logger to the application.
CONFIGURING_MODES = {LoggingModes.NO_LOGS, LoggingModes.UVICORN}


class _UvicornHandler(logging.Handler):
    """Pass records to the uvicorn.error logger, which writes them where Uvicorn logs.

    It or its parent gets the handlers when Uvicorn or its Gunicorn worker starts.
    """

    @override
    def emit(self, record: logging.LogRecord) -> None:
        logging.getLogger("uvicorn.error").handle(record)


class LoggingConfig:
    """Configure RPC logging without disabling unrelated application loggers."""

    def __init__(self) -> None:
        self._mode: LoggingModes | None = None

    def get_mode(self) -> LoggingModes:
        """Read the selected mode, defaulting to the WS_RPC_LOGGING environment setting."""
        if self._mode is None:
            mode = LoggingModes.__members__.get(
                os.environ.get(ENV_VAR, "").upper(), LoggingModes.SIMPLE
            )
            self.set_mode(mode)
            return mode
        return self._mode

    def set_mode(
        self, mode: LoggingModes = LoggingModes.UVICORN, level: int = logging.INFO
    ) -> None:
        """Set output for the RPC namespace, optionally reusing Uvicorn's handlers.

        SIMPLE and LOGURU only undo an earlier UVICORN or NO_LOGS. Otherwise they keep the
        handlers, level and propagation that the application gave the fastapi_ws_rpc logger.
        """
        previous, self._mode = self._mode, mode
        if CONFIGURING_MODES.isdisjoint({previous, mode}):
            return
        namespace = logging.getLogger("fastapi_ws_rpc")
        namespace.handlers.clear()
        namespace.setLevel(level if mode == LoggingModes.UVICORN else logging.NOTSET)
        namespace.propagate = mode not in CONFIGURING_MODES
        if mode == LoggingModes.UVICORN:
            namespace.addHandler(_UvicornHandler())
        elif mode == LoggingModes.NO_LOGS:
            namespace.addHandler(logging.NullHandler())


logging_config = LoggingConfig()


def get_logger(name: str) -> logging.Logger | Logger:
    """Get a logger for RPC modules and downstream integrations."""
    if logging_config.get_mode() == LoggingModes.LOGURU:
        from loguru import logger  # noqa: PLC0415 - loguru is an optional dependency.

        return logger
    return logging.getLogger(f"fastapi_ws_rpc.{name}")
