"""Logging setup with optional JSON formatting and a rotating file handler."""
from __future__ import annotations

import json
import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Any

LOGGER_NAME = "pmbot"


class JsonFormatter(logging.Formatter):
    """Render log records as one JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class ContextFilter(logging.Filter):
    """Attach the current trading context (mode/market) to every record."""

    def __init__(self) -> None:
        super().__init__()
        self.context: dict[str, Any] = {}

    def set_context(self, **kwargs: Any) -> None:
        self.context.update(kwargs)

    def filter(self, record: logging.LogRecord) -> bool:
        fields = dict(getattr(record, "extra_fields", {}) or {})
        fields.update(self.context)
        record.extra_fields = fields
        return True


context_filter = ContextFilter()


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a child logger under the ``pmbot`` namespace."""
    if not name:
        return logging.getLogger(LOGGER_NAME)
    if name.startswith(LOGGER_NAME):
        return logging.getLogger(name)
    return logging.getLogger(f"{LOGGER_NAME}.{name}")


def configure_logging(
    level: str = "INFO",
    log_file: str | Path | None = None,
    json_logs: bool = False,
    *,
    force: bool = True,
) -> logging.Logger:
    """Configure root ``pmbot`` logging.

    Logs go to stderr and, when ``log_file`` is given, to a rotating file
    (5 MB x 3).  Returns the ``pmbot`` logger.
    """
    root = logging.getLogger(LOGGER_NAME)
    if force:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    root.propagate = False

    fmt = "%(asctime)s %(levelname)-7s %(name)-24s %(message)s"
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(JsonFormatter() if json_logs else logging.Formatter(fmt))
    stream.addFilter(context_filter)
    root.addHandler(stream)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(JsonFormatter() if json_logs else logging.Formatter(fmt))
        file_handler.addFilter(context_filter)
        root.addHandler(file_handler)

    return root


__all__ = ["configure_logging", "get_logger", "context_filter", "JsonFormatter", "LOGGER_NAME"]
