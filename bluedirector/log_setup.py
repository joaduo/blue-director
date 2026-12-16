"""Uvicorn log config for the package's own logger.

Modules log to ``logging.getLogger(__name__)`` — under
``bluedirector.*``. Uvicorn's default config only wires handlers for
its own loggers, so without this the package's INFO records would
fall through to ``logging.lastResort`` (stderr, WARNING only). Every
``uvicorn.run`` entry point passes this config so package output
keeps the same stream + format as uvicorn's own lines.
"""

import copy

import uvicorn.config


def service_log_config() -> dict:
    """uvicorn's default ``LOGGING_CONFIG`` plus a ``bluedirector``
    logger on the ``default`` handler — children (``bluedirector.*``)
    propagate to it."""
    cfg = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    cfg["loggers"]["bluedirector"] = {
        "handlers": ["default"],
        "level": "INFO",
        "propagate": False,
    }
    return cfg
