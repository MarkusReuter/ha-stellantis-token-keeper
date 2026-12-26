"""Retry timing shared by the login worker and the watchdog."""
from __future__ import annotations

import json
import logging
import math
import os
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


def retry_delay(status: int | None, header: str | None, default: int) -> int:
    if status in (429, 503) and header:
        try:
            delay = int(header) if header and header.isdecimal() else math.ceil(
                parsedate_to_datetime(header or "").timestamp() - time.time())
            if 0 < delay <= 2**31 - 1:
                return delay
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    if status and status >= 500:
        return 3600
    return default


class Cooldown:
    """Persist only a UTC deadline and count. Measure elapsed time monotonically."""

    def __init__(self, directory: str):
        self.path = Path(directory) / "reauth.json"
        self.failures = 0
        self.until = 0.0
        self.deadline = 0.0
        try:
            data = json.loads(self.path.read_text())
            until = float(data["until"])
            failures = int(data["failures"])
            if not math.isfinite(until) or not 0 <= until < 253402300799 or failures < 0:
                raise ValueError
            self.until = until
            self.failures = failures
            self.deadline = time.monotonic() + max(0, until - time.time())
        except FileNotFoundError:
            pass
        except (OSError, KeyError, ValueError, TypeError, OverflowError):
            _LOGGER.warning("Cannot restore re-authentication timer")

    @property
    def remaining(self) -> float:
        return max(0, self.deadline - time.monotonic())

    def record(self, delay: int) -> None:
        self.failures = self.failures + 1 if delay else 0
        self.until = time.time() + delay if delay else 0
        self.deadline = time.monotonic() + delay if delay else 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"until": self.until, "failures": self.failures}))
            os.replace(tmp, self.path)
        except OSError:
            _LOGGER.warning("Cannot save re-authentication timer; using memory only")
