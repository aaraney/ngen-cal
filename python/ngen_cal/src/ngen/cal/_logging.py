from __future__ import annotations

import logging
import logging.config
import logging.handlers
import queue
import weakref

import typing_extensions as typing

log = logging.getLogger("ngen_cal")
"""
Application wide logger instance.
Import and log using this.
"""


def configure_logging(level: str | int = logging.INFO) -> None:
    # NOTE: THE LEADING '~' IS INTENTIONAL!
    # handlers are initialized in sorted order.
    # we want to initialize the queue handler last.
    # '~' is the last printable character in the ascii table.
    QUEUE_HANDLER: typing.Final = "~queue_handler"
    logging_config: typing.Final = {
        "version": 1,
        "disable_existing_loggers": False,
        "incremental": False,
        "formatters": {
            "default": {
                "format": "[%(levelname)s|%(name)s|%(asctime)s]: %(message)s",
                "datefmt": "%Y-%m-%dT%H:%M:%S%z",
            },
            "verbose": {
                "format": "[%(levelname)s|%(name)s|%(asctime)s|%(module)s.%(funcName)s:%(lineno)d]: %(message)s",
                "datefmt": "%Y-%m-%dT%H:%M:%S%z",
            },
        },
        "handlers": {
            "stderr": {
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
                "formatter": "default",
                "level": get_level(level),
            },
            "file": {
                "class": "logging.handlers.RotatingFileHandler",
                "level": "DEBUG",
                "formatter": "verbose",
                "filename": "ngen_cal.log",
                "maxBytes": (1 << 20) * 16,  # 16MiB
                "backupCount": 3,
            },
            QUEUE_HANDLER: {
                "()": BackportQueueHandler,
                "handlers": ["stderr", "file"],
                "respect_handler_level": True,
            },
        },
        "loggers": {
            "root": {
                "handlers": [QUEUE_HANDLER],
                "level": "DEBUG",  # do I need to set the root level?
                "propagate": False,
            }
        },
    }
    logging.config.dictConfig(logging_config)

    queue_handler = resolve_handler(QUEUE_HANDLER)
    queue_handler = typing.cast(BackportQueueHandler, queue_handler)
    # start background thread that handles logging.
    # the logging module's shutdown() mechanics will handle closing the thread.
    queue_handler.start()


class BackportQueueHandler(logging.handlers.QueueHandler):
    """
    QueueHandler that owns its queue and a background listener thread.
    Must call `start()` method to start background thread.
    You can call manually `stop()` the thread.
    However, prefer the logging module's shutdown logic which calls `close()`.
    """

    def __init__(
        self,
        handlers: list[str | logging.Handler],
        respect_handler_level: bool = False,
    ) -> None:
        super().__init__(queue.Queue(-1))
        # initialize first b.c. setting up the listener may fail leading to an
        # exception when trying to lookup the instance method.
        self._thread_finalizer: weakref.finalize | None = None

        self.listener = logging.handlers.QueueListener(
            self.queue,
            *[resolve_handler(h) for h in handlers],
            respect_handler_level=respect_handler_level,
        )

    def start(self) -> None:
        if self._thread_finalizer is not None and self._thread_finalizer.alive:
            # already alive
            return
        # start background thread
        self.listener.start()
        # MUST NOT reference `self`, or the handler could never be collected.
        self._thread_finalizer = weakref.finalize(self, self.listener.stop)

    def stop(self) -> None:
        if self._thread_finalizer is not None:
            # stop background thread; fine if called multiple times.
            self._thread_finalizer()

    @typing.override
    def close(self) -> None:
        self.stop()
        super().close()


def resolve_handler(handler: str | logging.Handler) -> logging.Handler:
    if isinstance(handler, str):
        if (instance := get_handler_by_name(handler)) is not None:
            return instance
        raise ValueError(f"Unable to add handler {handler!r}")
    return handler


def get_handler_by_name(name: str) -> logging.Handler | None:
    try:
        # Python 3.12+
        return logging.getHandlerByName(name)
    except AttributeError:
        return logging._handlers.get(name)


def get_level(level: int | str) -> int:
    if isinstance(level, int):
        return level
    code = logging.getLevelName(level.upper())
    if not isinstance(code, int):
        raise TypeError(f"Unknown log level: {level!r}")
    return code
