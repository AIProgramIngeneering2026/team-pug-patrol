import json
import logging
import sys
from datetime import datetime, timezone


class EventFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            **getattr(record, "event_fields", {"event": "unstructured_log"}),
        })


def configure_logging():
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(EventFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
