"""
PawWatch Logging Configuration
Structured JSON logging for production, coloured console logging for development.
"""
from __future__ import annotations

import logging
import logging.config
import sys

from app.core.config import settings


def setup_logging() -> None:
    level = settings.LOG_LEVEL.upper()

    if settings.is_production:
        # JSON structured logs for log aggregators (CloudWatch, Datadog, etc.)
        handlers: dict = {
            "json": {
                "class": "logging.StreamHandler",
                "stream": sys.stdout,
                "formatter": "json",
            }
        }
        formatters: dict = {
            "json": {
                "()": "pythonjsonlogger.jsonlogger.JsonFormatter",
                "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
            }
        }
    else:
        # Human-readable coloured logs for local dev
        handlers = {
            "console": {
                "class": "logging.StreamHandler",
                "stream": sys.stdout,
                "formatter": "dev",
            }
        }
        formatters = {
            "dev": {
                "format": "\033[36m%(asctime)s\033[0m \033[1m%(levelname)-8s\033[0m \033[35m%(name)s\033[0m %(message)s",
                "datefmt": "%H:%M:%S",
            }
        }

    logging.config.dictConfig({
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": formatters,
        "handlers": handlers,
        "root": {"handlers": list(handlers.keys()), "level": level},
        "loggers": {
            "uvicorn": {"handlers": list(handlers.keys()), "level": "INFO", "propagate": False},
            "uvicorn.access": {"handlers": list(handlers.keys()), "level": "INFO", "propagate": False},
            "sqlalchemy.engine": {"level": "WARNING", "propagate": True},
            "aiomqtt": {"level": "INFO", "propagate": True},
        },
    })
