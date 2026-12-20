"""Structured events shared by the dispatcher and service adapters."""
import logging


def emit(logger, event, *, level=logging.INFO, **fields):
    logger.log(level, event, extra={"event_fields": {"event": event, **fields}})
