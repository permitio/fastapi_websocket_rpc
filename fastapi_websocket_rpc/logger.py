from __future__ import annotations

import logging
import os
from asyncio import CancelledError
from enum import Enum
from pathlib import Path
from traceback import walk_tb
from typing import TYPE_CHECKING

from typing_extensions import override

if TYPE_CHECKING:
    from loguru import Logger

ENV_VAR = "WS_RPC_LOGGING"
RPC_PACKAGE = "fastapi_websocket_rpc"
# It wraps the callbacks of the application.
PUBSUB_PACKAGE = "fastapi_websocket_pubsub"


class LoggingModes(Enum):
    """Select the output for loggers under the fastapi_ws_rpc namespace."""

    NO_LOGS = 0
    UVICORN = 1
    SIMPLE = 2
    LOGURU = 3


# The other modes leave the logger to the application.
CONFIGURING_MODES = {LoggingModes.NO_LOGS, LoggingModes.UVICORN}


def _loguru_logger() -> Logger:
    try:
        from loguru import logger  # noqa: PLC0415 - loguru is an optional dependency.
    except ImportError as error:
        raise RuntimeError(
            "Install fastapi-websocket-rpc[loguru] for the LOGURU logging mode."
        ) from error
    return logger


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

        Raises:
            RuntimeError: LOGURU needs the loguru extra.
        """
        if mode == LoggingModes.LOGURU:
            _loguru_logger()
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


logging_config: LoggingConfig = LoggingConfig()
# A setting that cannot work must fail here, not while an error is logged.
logging_config.get_mode()


def get_logger(name: str) -> logging.Logger | Logger:
    """Get a logger for RPC modules and downstream integrations."""
    if logging_config.get_mode() == LoggingModes.LOGURU:
        return _loguru_logger()
    return logging.getLogger(f"fastapi_ws_rpc.{name}")


def _find_place(error: BaseException) -> str | None:
    """Return the first line outside the wrapping packages, or else the last one of pubsub."""
    place = None
    for frame, line in walk_tb(error.__traceback__):
        path = Path(frame.f_code.co_filename)
        if path.parent.name != RPC_PACKAGE:
            place = f"{'/'.join(path.parts[-2:])}:{line}"
            if path.parent.name != PUBSUB_PACKAGE:
                return place
    if isinstance(error.__cause__, CancelledError):
        # Both packages raise their own error for a callback that ended as cancelled.
        return _find_place(error.__cause__) or place
    return place


def describe_error(error: Exception, method: str | None = None) -> str:
    """Tell what failed and where, without the text of the error, which may hold peer input.

    Args:
        error: Its place is the first line of the application that it passed.
        method: Name of the RPC method that failed, if one did.
    """
    description = f"({type(error).__name__})"
    if method is not None:
        description += f" in method {method!r}"
    place = _find_place(error)
    return description if place is None else f"{description} at {place}"
