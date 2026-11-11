"""sender — decides which hosts get nav data (ADR-0010 D4, A2). The core thread does the sending.

Nothing is sent until an operator asks (rung 3): a `nav/destination` "send" names a host and a
port, and this feature adds it to the `DestinationTable` only if `destination_problem` passes
against the last completed site scan, or, for a tailnet address, the current peer table
(A2: fresh by its declared `period_s`, so a stale table admits no one). That check runs here
whatever the dashboard checked (rung 13). A "stop" removes one host, or every host.

Every request gets a `NavDestinationResult`, a refusal included (rung 7). The last scan is
kept only as long as the next one replaces it, and only to check addresses. It is never
re-published.

Kept across restarts (ADR-0010 A7, replacing R1): every confirmed Send and every Stop saves the
table through `DestinationRecord`. After a restart the recorded destinations wait, sending
nothing, until `resume_problem` passes for each: the same tailnet peer at the address in a fresh
peer table, or the same MAC at the address in a scan. Only Stop forgets one. Teardown wipes the
record with the rest of the site.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from pydantic import ValidationError

from freshness import is_fresh
from interfaces import (NAV_DESTINATION, NAV_DESTINATION_RESULT, SITE_HOSTS, TAILNET_PEERS,
                        NavDestination, NavDestinationResult, SiteHosts, TailnetPeers,
                        __version__ as CONTRACT_VERSION)

from ..interface import (MODULE, Destination, DestinationRecord, DestinationTable,
                         RecordedDestination, destination_problem, resume_problem, tailnet_peer)

log = logging.getLogger(MODULE)

SEND, STOP = "send", "stop"


class DestinationFeature:
    name = "sender"
    subscriptions = [NAV_DESTINATION, SITE_HOSTS, TAILNET_PEERS]

    def __init__(self, table: DestinationTable, now: Callable[[], float] = time.time,
                 clock: Callable[[], float] = time.monotonic,
                 record: DestinationRecord | None = None) -> None:
        self._table, self._now, self._clock, self._record = table, now, clock, record
        self._hosts: SiteHosts | None = None
        self._peers: TailnetPeers | None = None
        self._peers_at: float | None = None
        #: Recorded before the restart, not yet re-checked: nothing goes to these (A7).
        self._waiting: list[RecordedDestination] = record.load() if record else []
        if self._waiting:
            log.info("waiting to resume nav data to %s (each sends once it checks again)",
                     ", ".join(f"{r.address}:{r.port}" for r in self._waiting))

    def _fresh_peers(self) -> TailnetPeers | None:
        if self._peers is None or not is_fresh(self._peers_at, self._peers.period_s, self._clock()):
            return None
        return self._peers

    def handle(self, topic: str, payload: dict) -> list[tuple[str, dict]]:
        try:
            if topic == SITE_HOSTS:
                self._hosts = SiteHosts.model_validate(payload)
                self._resume()
            elif topic == TAILNET_PEERS:
                self._peers, self._peers_at = TailnetPeers.model_validate(payload), self._clock()
                self._resume()
            elif topic == NAV_DESTINATION:
                return [self._request(NavDestination.model_validate(payload))]
        except ValidationError as exc:
            log.warning("ignoring malformed %s: %s", topic, exc.errors(include_url=False))
        return []

    def _request(self, cmd: NavDestination) -> tuple[str, dict]:
        if cmd.operation == SEND:
            peers = self._fresh_peers()
            problem = destination_problem(cmd.address, cmd.port, self._hosts, peers)
            if problem:
                return self._result(cmd, False, f"not sending: {problem}")
            peer = tailnet_peer(cmd.address, peers)
            host = None if peer else next(h for h in self._hosts.hosts if h.address == cmd.address)
            # A new pick replaces a recorded one for the same host and port.
            self._waiting = [r for r in self._waiting if (r.address, r.port) != (cmd.address, cmd.port)]
            refused = self._table.add(Destination(address=cmd.address, port=cmd.port,
                                                  mac=host.mac if host else None, peer=peer,
                                                  requested_by=cmd.requested_by, since=self._now()))
            if refused:
                return self._result(cmd, False, f"not sending: {refused}")
            via = f" (tailnet peer {peer})" if peer else ""
            log.info("sending nav data to %s:%d%s, asked by %s (%s)", cmd.address, cmd.port, via,
                     cmd.requested_by, cmd.door)
            return self._result(cmd, True, f"sending nav data to {cmd.address}:{cmd.port}{via}"
                                + self._save())
        if cmd.operation == STOP:
            n = self._table.remove(cmd.address)
            kept = [r for r in self._waiting if cmd.address is not None and r.address != cmd.address]
            n += len(self._waiting) - len(kept)
            self._waiting = kept
            note = self._save()
            who = cmd.address or "every host"
            log.info("stopped nav data to %s (%d), asked by %s (%s)", who, n, cmd.requested_by, cmd.door)
            if n == 0:
                return self._result(cmd, True, f"was not sending to {who}{note}")
            return self._result(cmd, True, f"stopped sending to {who}{note}")
        return self._result(cmd, False, f"unknown operation {cmd.operation!r}")

    def _resume(self) -> None:
        """Start each recorded destination whose device checks again (A7). One that doesn't
        keeps waiting: the next scan or peer table may show it."""
        if not self._waiting:
            return
        peers, still = self._fresh_peers(), []
        for rec in self._waiting:
            problem = resume_problem(rec, self._hosts, peers)
            if problem is None:
                problem = self._table.add(Destination(address=rec.address, port=rec.port,
                                                      mac=rec.mac, peer=rec.peer,
                                                      requested_by=rec.requested_by,
                                                      since=self._now()))
                if problem is None:
                    log.info("resumed nav data to %s:%d (%s), as %s picked before the restart",
                             rec.address, rec.port, rec.peer or rec.mac, rec.requested_by)
                    continue
            still.append(rec)
        self._waiting = still

    def _save(self) -> str:
        """Record the table and what still waits. A failure keeps sending, says so, and logs it."""
        if self._record is None:
            return ""
        try:
            self._record.save(self._table.recorded() + self._waiting)
        except OSError as exc:
            log.warning("could not record nav destinations (%s); a restart will not resume them",
                        exc.strerror or exc)
            return " (not recorded: a restart will not resume it)"
        return ""

    def _result(self, cmd: NavDestination, ok: bool, message: str) -> tuple[str, dict]:
        return (NAV_DESTINATION_RESULT, NavDestinationResult.stamped(
            CONTRACT_VERSION, request_id=cmd.request_id, ok=ok, message=message,
            requested_by=cmd.requested_by, door=cmd.door, operation=cmd.operation,
            finished_at=self._now()).model_dump())
