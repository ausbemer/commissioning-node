# nav-relay — Module Context

> Module of the commissioning-node monolith
> following the spec §4 structure standard.

## Role in the ecosystem

Bridge between a vessel's NMEA 2000 bus and an NMEA 0183 reader on the site LAN (ADR-0010). It is the only module that touches the CAN link and the only one that sends nav data.

- **Reading:** a core reader thread reads `n2k0` (a Kvaser Leaf Lite v2 on the mainline `kvaser_usb` driver), only while the link is up (listen-only if the adapter offers it, normal mode otherwise; ADR-0010 A3). Kernel filters pass exactly four PGNs (129025 position, 129026 COG/SOG, 127250 heading, 126992 time), and the reader keeps the latest reading per (PGN, source).
- **Sending:** a core sender thread runs every `send_period_s` (the operator's node-scoped `send_rate_hz` on `/config`, 1–10 Hz, default 5, read every send; ADR-0010 A8) and sends one UDP datagram (`$IIGGA`, `$IIHDT` with the true heading, else the magnetic one labelled true, off by the variation (ADR-0010 A11; `NavFix` keeps them apart), `$IIVTG` (magnetic course too when a variation is known, A12), `$IIZDA` when the bus time is fresh; the receiver's format, ADR-0010 A4, in the capture's spelling, A10: talker `II`, angles `ddd.d`, SOG to 0.01 kn) to each destination an operator picked from the last site scan or the tailnet peers.
- **When data is stale:** a field older than its freshness window is not sent. Position falls back to GGA quality 0 with empty position fields; a stale course and speed to VTG mode `N`; a stale heading sends no HDT.
- **Never transmits on the NMEA 2000 bus** (spec §11 rung 8): the seam has no send. The link is listen-only when the adapter offers it; in normal mode the controller ACKs frames but nothing sends one (ADR-0010 A3).
- **Kept across restarts (ADR-0010 A7):** every confirmed Send and every Stop saves the destinations to `nav-relay.destinations.json` in the site state directory (teardown wipes it). After a restart each one waits, sending nothing, until it checks again: the same tailnet peer (node name) at its address in a fresh peer table, or the same MAC at its address in a scan. Only Stop forgets one.

## Interfaces

Distinguish the two directions explicitly. **Outward** topics cross service boundaries and
their payloads conform to the ecosystem contract (`commissioning-node-interfaces`). **Inward**
topics/types are local to this module and defined by its own `interface/`.

- **Consumes — outward (from the bus):** `nav/destination` (`NavDestination`, command, via `main.invoke()`), `site/hosts` (`SiteHosts`, the last scan, to check a destination against), `tailnet/peers` (`TailnetPeers`, to check a tailnet destination against while fresh, ADR-0010 A2), `system/tick` (`Tick`, the status cadence)
- **Consumes — inward (core → features):** `NavState` (latest readings and link report, written by core's reader), `DestinationTable` (sends recorded by core's sender)
- **Config (ADR-0004, bypasses the bus):** `nav-relay.send_rate_hz` through its `ConfigView`, wired by `main.py` (ADR-0010 A8).
- **Produces — outward (to the bus):** `nav/destination-result` (`NavDestinationResult`, every request), `nav/status` (`NavStatus`, every tick) — conforms to the ecosystem contract (`interfaces/` v0.10.0). The sentences themselves never ride the bus (§6: data plane).
- **Produces — inward (features → core):** destinations into the `DestinationTable`
- **Versions (spec §4 dual versioning):** release `VERSION` 0.13.0; inward
  contract `__version__` 0.4.0. Both live in `interface/__init__.py`; see
  `interface/README.md`.

## Features

| Feature | Status | Built on interface | Notes |
|---------|--------|--------------------|-------|
| `sender` | enabled | 0.3.0 | Adds a destination only if `destination_problem` passes against the last `SiteHosts`, or for a tailnet address the fresh `TailnetPeers` (A2), up to `MAX_DESTINATIONS`; stops one or all. A `NavDestinationResult` for every request. Saves the table through `DestinationRecord` and resumes recorded destinations once `resume_problem` passes (A7). |
| `status` | enabled | 0.1.0 | On each tick: link, `current_fix` (exactly what the sender would send now), sources with the selected one marked, destinations with sent counts and last error. |

Core: `n2k.py` (NMEA 2000 decode, kernel filters), `nmea0183.py` (sentences), `socketcan_source.py` (the `NavSource` adapter), `udp_sink.py` (the `SentenceSink` adapter), `destination_record.py` (the `DestinationRecord` adapter, A7), `workers.py` (reader and sender threads; started only by `build(spawn=…)`, which main's serve passes).

## Rules for agents working here

1. Core is I/O only; all logic in `features/`, behind the `Feature` protocol. The shared
   policy (`current_fix`, `destination_problem`) is in `interface/`, so the sender thread and
   the features run one definition.
2. Features never import each other or the core's internals — only `interface/`.
3. Need new fields? Bump interface MINOR **on dev first**, then branch (spec §4).
4. **Nothing is ever transmitted on the NMEA 2000 bus.** No send method on `NavSource`, no
   `send` call in the adapter (a test checks both); listen-only when offered (ADR-0010 A3). TX needs its own ADR,
   a safety review and an independent hardware kill (§11 rung 8).
5. **The crossing allowlist is the audited boundary (§6).** A new PGN changes `ALLOWLIST`,
   the kernel filters and ADR-0010 D2. A fast-packet PGN (e.g. 129029) needs reassembly and
   an amendment.
6. A new sentence, a faster rate or another destination kind changes what the operator
   confirms, so it changes `NAV_OPERATIONS`' warning and needs an ADR-0010 amendment.
7. Freshness goes through the `freshness` authority (`RAPID_MIN_S` floor), never a local window.
