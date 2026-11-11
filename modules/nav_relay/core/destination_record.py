"""The operator's confirmed destinations on disk (ADR-0010 A7). I/O only.

One small JSON file in the site-scoped state directory, so teardown wipes it with the rest of
the site. The `sender` feature saves the table after every confirmed Send and every Stop, and
loads it once at start. A missing, unreadable or malformed file means "nothing recorded", so
nothing resumes (fails toward not sending). Same shape as tailnet-gateway's join record.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from ..interface import MAX_DESTINATIONS, MODULE, RecordedDestination

log = logging.getLogger(MODULE)

FILE = "nav-relay.destinations.json"
MAX_BYTES = 8192
_LIST = TypeAdapter(list[RecordedDestination])


class DestinationFileRecord:
    def __init__(self, directory: str | os.PathLike) -> None:
        self._path = Path(directory) / FILE
        # A power cut mid-write leaves `.nav-relay.destinations.json.*`; only those are ours.
        try:
            for leftover in self._path.parent.glob(f".{FILE}.*"):
                if leftover.is_file() and not leftover.is_symlink():
                    leftover.unlink()
        except OSError:
            pass

    def load(self) -> list[RecordedDestination]:
        try:
            with open(self._path, "rb") as f:
                raw = f.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return []
        except OSError as exc:
            log.warning("destination record unreadable (%s); resuming nothing", exc.strerror)
            return []
        try:
            if len(raw) > MAX_BYTES:
                raise ValueError("too large")
            return _LIST.validate_python(json.loads(raw))[:MAX_DESTINATIONS]
        except (ValueError, ValidationError):
            log.warning("destination record %s is malformed; resuming nothing", self._path)
            return []

    def save(self, destinations: list[RecordedDestination]) -> None:
        if not destinations:
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass
            return
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=f".{FILE}.")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(_LIST.dump_json(destinations))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
