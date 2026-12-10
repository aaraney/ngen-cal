from __future__ import annotations

import logging
import logging.config

import typing_extensions as typing

log = logging.getLogger("ngen.cal")


def configure_logging(level: logging._Level = logging.INFO) -> None:
    logging.config.dictConfig(logging_config)
    log.setLevel(level)


logging_config: typing.Final = {
    "version": 1,
    "disable_existing_loggers": False,
    "incremental": False,
    "formatters": {
        "short": {
            "format": "[%(levelname)s|%(name)s|%(asctime)s]: %(message)s",
            "datefmt": "%Y-%m-%dT%H:%M:%S%z",
        },
        "verbose": {
            "format": "[%(levelname)s|%(name)s|%(asctime)s|%(module)s.%(funcName)s:%(lineno)d]: %(message)s",
            "datefmt": "%Y-%m-%dT%H:%M:%S%z",
        },
    },
    "handlers": {
        "stdout": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "short",
        },
        "stderr": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
            "formatter": "verbose",
            "level": "WARNING",
        },
    },
    "loggers": {
        "root": {
            "handlers": ["stdout", "stderr"],
            "level": "INFO",
            "propagate": False,
        }
    },
}
