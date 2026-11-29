# ADR 0010: Nav relay — NMEA 2000 in (Kvaser, listen-only), NMEA 0183 over UDP out

- **Status:** Accepted (2026-11-10), with the proposed rulings R1–R4
- **Date:** 2026-11-10
- **Deciders:** Austin Emerson
- **Shape:** standard, with a Safety section (spec §7, §11). The node is attached to a vessel's
  NMEA 2000 bus (a safety-critical medium it does not own, §11 rung 8), and it sends data to a
  device the site owns (rung 3).

## Context

The operator asked (2026-11-10) for this: *a Kvaser Leaf Lite v2 on a USB port, pulling data
off an NMEA 2000 bus; send position, speed, course over ground and heading to a device for
its gpsd; pick the destination from the network scan.*

Operator rulings (2026-11-10):

- **The node pushes.** The node sends NMEA 0183 sentences over UDP to the device. The device's
  gpsd reads them as a UDP source (`gpsd udp://0.0.0.0:2947`). Port 2947 is the *device's*
  port. Nothing on the node listens for this feature.
- **The adapter is driven by the mainline `kvaser_usb` SocketCAN driver, built with DKMS.**

What the node has to work with, measured 2026-11-10 on the dev node (Pi 5, kernel
`6.18.50+rpt-rpi-2712`):

- **The kernel has no Kvaser driver.** `CONFIG_CAN_KVASER_USB is not set`. SocketCAN itself is
  there (`can`, `can-raw`, `can-dev`, `vcan` are modules; `gs_usb` and `peak_usb` ship). The
  RevPi image's kernel is unchecked. The driver therefore has to come from DKMS: the mainline
  source pinned to the running kernel's version, rebuilt on every kernel update.
- **`gpsd` 3.25, `python3-can` 4.5.0 and `can-utils` 2023.03 are in trixie.** The node needs
  none of them at runtime: Python's own `socket` speaks `AF_CAN`, and gpsd runs on the
  destination. `can-utils` is for the doctor and for recording the replay corpus.
- **An unprivileged process may open a `CAN_RAW` socket.** The daemon stays `User=` the checkout
  owner with `NoNewPrivileges=yes`. Configuring the link (bitrate, listen-only, up) needs root,
  so that is an ops unit's job, like the firewall.
- **The four PGNs we need are all single-frame PDU2.** None needs fast-packet reassembly (table
  in D2). PGN 129029 (GNSS Position Data) would add fix quality and altitude, but it is
  fast-packet. It is deferred.
- **The tick is 5 s, and delivery on the bus is synchronous.** A nav feed wants about 1 Hz out
  of a 10 Hz bus. Spec §6 ("transport tiering"): *if you could reconstruct the traffic from it,
  it's data plane*. Per-sentence output is data plane. Only the latest-value status belongs on
  the bus.
- **The firewall needs no change.** `inet commissioning_node` has no output chain, and the
  feature opens no listening port.

## Decision

### D1 — A new bridge module, `nav-relay`, is the only thing that touches the NMEA 2000 bus

`modules/nav_relay/` (spec §4 layout) is the bridge between the vessel's NMEA 2000 bus and an
NMEA 0183 consumer on the site LAN. It has two seams in its `interface/` (rule 16): `NavSource`
(SocketCAN in; adapter `core/socketcan_source.py`) and `SentenceSink` (UDP out; adapter
`core/udp_sink.py`). It is one module rather than two because the 1 Hz data path must not cross
the bus (§6). It is the sole reader of the CAN link and the sole sender of nav sentences
(rung 9).

### D2 — What crosses from the NMEA 2000 bus (the allowlist, §6)

**Inbound, and nothing else:** the adapter sets kernel `CAN_RAW_FILTER`s for exactly these PGNs.
Every other frame is dropped in the kernel and never decoded (§8.8).

| PGN | Name | Fields used | Nominal rate |
|-----|------|-------------|--------------|
| 129025 | Position, Rapid Update | lat, lon (int32, 1e-7°) | 10 Hz |
| 129026 | COG & SOG, Rapid Update | COG reference (true/magnetic), COG (1e-4 rad), SOG (1e-2 m/s) | 4 Hz |
| 127250 | Vessel Heading | heading, deviation, variation (1e-4 rad), reference | 10 Hz |
| 126992 | System Time | date (days since 1970), time (1e-4 s) for the RMC time fields | 1 Hz |

A field holding the standard's "not available" sentinel (`0x7FFF…`/`0xFFFF…`) is missing, never
a value. The PGN is taken from the 29-bit ID (`(id >> 8) & 0x3FFFF`; all four are PDU2), and the
source address from its low byte.

> **Amended by A3 (2026-11-10):** guard 1 is now "listen-only if the adapter offers it". An
> adapter without it is run in normal mode and ACKs frames; guards 2 and 3 still hold.

**Outbound to the NMEA 2000 bus: nothing, ever.** Rung 8 makes transmitting on a
safety-critical medium its own ADR, with a hardware kill. Three independent guards hold this:

1. **The controller is listen-only.** The link unit sets `listen-only on` and refuses to bring
   the link up if the driver doesn't accept that mode (D6). In listen-only mode the adapter
   doesn't even send ACK bits.
2. **No write path in code.** `NavSource` has no send method, the adapter never calls `send` on
   the CAN socket, and a test checks both.
3. **The doctor checks** that the link is listen-only.

**Source selection** (§4 "selected inputs are facts too"): several devices may send the same PGN.
Per PGN, the fresh source with the lowest source address wins. The status lists every source
seen, and the dashboard warns when a PGN has more than one (ruling R3). The rule lives in one
place, `interface/`.

### D3 — What goes out (the data plane)

> **Superseded in part by Amendment A1 (2026-11-10):** the sentences are now GGA, VTG and HDT.
> **Reshaped by Amendment A4 (2026-11-10):** GGA, HCHDT, VTG and ZDA, in the receiver's format.
> **Respelled by Amendment A10 (2026-11-11):** talker `II` on every sentence, angles `ddd.d`, SOG to 0.01 kn.
> **Rate:** 5 Hz since A5, set on `/config` since A8.

Every `OUTPUT_PERIOD_S` (1.0 s, provisional; 0.2 s since A5), a core sender thread sends one UDP datagram per
destination. The datagram holds:

- **`$GPRMC`**: time and date from PGN 126992 (empty if no fresh system time), status `A`,
  lat/lon, SOG in knots, COG in degrees true. If COG is magnetic and a fresh variation is known,
  it is corrected to true. Otherwise the COG field is empty.
- **`$HEHDT`**: true heading, when the heading is true, or magnetic with a fresh variation.
- **`$HCHDG`**: magnetic heading with deviation and variation, when only magnetic heading is
  known.

Sentences are at most 82 characters, with checksums, ending in CRLF. The sender runs on
wall-clock deadlines (§8.8), never on the tick. Encoding and decoding are the vendor wire
formats, so they live in `core/` (rule 16). The *policy* lives in `interface/`, so the feature
and the sender share one definition: which fields are fresh enough to send, and what to send
when they aren't.

**Fails toward "no fix" (rule 10, rung 11):** each field is a renewed level, judged on the
node's monotonic receive clock.

- Stale position → `$GPRMC` with status `V` and empty position, speed and course fields. That is
  an explicit "no fix", never the last position repeated.
- Stale COG/SOG → those fields are empty.
- Stale heading → no heading sentence.
- Link down or no adapter → the same `V` sentence. The destination's gpsd sees "no fix" rather
  than silence it might take for a slow link.

The staleness window comes from the `freshness` authority, using each PGN's nominal period
(ruling R2).

### D4 — The destination is a host from the last scan

> **Widened by Amendment A2 (2026-11-10):** a current tailnet peer may be a destination too.

- **Selection:** in the overview's host table, each scanned host gets "Send nav data here".
  This is a dashboard `Action` behind `authorize()`, may-disturb with a slide to confirm (D7),
  and it asks for the UDP port (default **2947**). It sends `nav/destination` through `invoke()`
  with `requires=nav-relay:sender`. A matching "Stop" sends `nav/destination` with no address.
- **The relay checks the address itself (rung 13).** `nav-relay` subscribes to `site/hosts` and
  refuses any address that:
  - is not a host in the last completed scan;
  - is one of the node's own addresses;
  - is in tailnet space (100.64.0.0/10);
  - is outside the scanned networks.

  So a dashboard request can't point the sender at an arbitrary address (same principle as
  ADR-0007's "no targets"). It records the host's MAC from the scan with the destination.
- **At most `MAX_DESTINATIONS` (4, provisional) at once.** The node never broadcasts and never
  multicasts.
- **Lifetime (ruling R1):** held in memory only. A restart or teardown clears it, and the
  operator picks again after a restart. *(Replaced by A7: kept in site state, resumed after a
  restart once the same device checks again.)*

### D5 — Contract 0.10.0 (additive)

- `nav/destination`: `NavDestination` (command, via `main.invoke()`): `request_id`,
  `requested_by`, `door`, `operation` (`"send"` or `"stop"`; open vocabulary, an unknown one is
  refused), `address: str | None` (for stop, None stops every destination), `port: int = 2947`.
- `nav/destination-result`: `NavDestinationResult`: `request_id`, `ok`, `message`,
  `requested_by`, `door`, `operation`, `finished_at`.
- `nav/status`: `NavStatus`, once per tick, declares `period_s`:
  - `link` (`"up"`, `"down"`, `"no-adapter"`, `"not-listen-only"`; open vocabulary);
  - `fix: NavFix | None`;
  - `sources: list[NavSource]` (PGN, source address, age);
  - `destinations: list[NavDestinationState]` (address, port, MAC, sent, last error);
  - `origin`.

  `NavFix` (`Shape`) holds `lat`, `lon`, `sog_kn`, `cog_true_deg`, `heading_true_deg`,
  `heading_mag_deg`, each with an age in seconds, all optional. This is bounded latest-value
  state (§6), not a per-sample stream.
- Capability `nav-relay:sender`. Status publishing is the `status` feature.

### D6 — Ops

- **Driver:** `ops/dkms/kvaser_usb/` packages the mainline `drivers/net/can/usb/kvaser_usb/`
  source (GPL-2.0), taken from the tag matching the running kernel series and pinned in
  `pins.sh`. `install.sh` installs `dkms` and the kernel headers (`linux-headers-rpi-2712` here;
  the RevPi row is found on the RevPi), then registers and builds the module. DKMS rebuilds it
  on every kernel update. The doctor checks that `modinfo kvaser_usb` matches `uname -r`. On a
  kernel that already ships the driver, the installer skips DKMS.
- **Link name:** a udev rule names any netdev on the `kvaser_usb` driver `n2k0`. A second CAN
  adapter is never mistaken for the vessel bus.
- **Link unit:** `commissioning-node-can@n2k0.service` (root, oneshot, `BindsTo=` the device, so
  it runs on hot-plug). It sets `bitrate 250000 listen-only on restart-ms 100`, brings the link
  up, then reads `ip -d -j link show n2k0`. If it isn't `LISTEN-ONLY`, it brings the link down
  and fails.
- **Pins:** `can-utils` (doctor, `candump` for the corpus). No gpsd on the node.
- **Firewall:** unchanged (no listener; there is no output chain). Rule 15 is untouched.

### D7 — Sending to a site device is a may-disturb action

The warning on "Send nav data here" (rung 4):

> *Sends this vessel's position, speed, course and heading to `<address>:<port>` as unencrypted
> NMEA 0183 over UDP, once a second (five times since A5). Anyone on the site LAN can read it. Check the device
> expects it before you send.*

The overview gets a **Nav feed** panel showing:

- the link state and its listen-only confirmation;
- the fix with each field's age;
- the sources (with the multi-source warning);
- each destination with sentences sent and last error, and its Stop control.

### D8 — CLAUDE.md rule 13 gains a second, outbound exception

Rule 13 keeps every *surface* and *stream* off the site LAN. This feature serves nothing. It
sends to one operator-confirmed scanned host, outbound only, and nothing on the node listens.
The rule is amended to name it, so the exception is a recorded deal (§6), not a precedent.

## Safety (spec §11)

1. **Rung 1 and rung 8 (read-only, no TX on a safety-critical medium):** D2's three guards. TX
   on the NMEA 2000 bus would need its own ADR, a safety review and an independent hardware kill.
2. **Rung 3 (first write to an unowned device is confirmed):** nothing is sent until an operator
   picks a host and confirms. Nothing is sent on start, after a restart (R1), on a scan, or on a
   timer. *(A7: after a restart, only to a destination an operator confirmed before it, once
   the same device checks again.)*
3. **Rung 4:** D7's warning travels with the action.
4. **Rung 9 (one writer):** one sender thread, owned by `nav-relay`. A changed destination list
   is handed over through one interface object, as with site-survey's `ScanSlot`.
5. **Rungs 11 and 13:** freshness is judged by the sender itself over its own receive clock, and
   it fails to an explicit "no fix" (D3). The relay re-checks every destination against the scan
   (D4), whatever the dashboard checked.
6. **Bounded:**
   - at most `MAX_DESTINATIONS`;
   - one datagram per destination per `OUTPUT_PERIOD_S`;
   - latest-value state keyed by (PGN, source), capped at `MAX_SOURCES` (16) pairs;
   - socket receive buffer bounded.

   All are provisional, measured, and ledgered in `tools/ledgers/nav-relay/` (§8.11).
7. **Site data:** the position is never written to disk or logged. It appears only behind the
   doors and on the wire to the confirmed destination.
8. **Replay corpus (§8.12):** a `candump -l` log from the real bus goes in
   `tests/replay/nav-relay/`. Decoder and encoder tests run against it. The expected sentences
   are cross-checked once by feeding them to a real gpsd 3.25 (`gpsd -N udp://…`, `gpspipe -w`).

## Rulings (2026-11-10: the operator took every proposal)

- **R1 — Destination lifetime.** *Proposed:* memory only. After a restart the operator picks
  again. The alternative: persist it under the registry's `site/` and resume after a restart only
  if the neighbour table still shows the recorded MAC at that address. That is more convenient,
  but the node would then start sending without anyone present. *(Replaced by A7, 2026-11-10.)*
- **R2 — Staleness window for nav fields.** `freshness.stale_after(0.1)` is clamped to its
  5 s floor. A vessel at 10 kn moves about 25 m in 5 s. *Proposed:* add one named bound to the
  authority, `RAPID_MIN_S = 1.0`, used through `stale_after(period_s, floor=RAPID_MIN_S)`, so
  there is still one formula. The alternative is to accept 5 s.
- **R3 — Several sources for one PGN.** *Proposed:* lowest fresh source address wins, and the
  dashboard warns. *(Heading refined by A6: a source that gives a true heading wins first.)* An operator override (picking a source) comes later if a site needs it.
- **R4 — Sentence set and port.** *Proposed:* RMC + HDT (HDG when only magnetic), UDP port
  2947 by default and editable per destination. Confirm the destination's gpsd version (HDG
  needs a recent gpsd) and that it is started with a `udp://` source.

## Options considered

- **gpsd on the node, with its built-in `nmea2000://` driver.** Rejected: ruled pull, not push
  (2026-11-10), and the gpsd NMEA 2000 driver is marked experimental. It would also open a site
  LAN listener.
- **Kvaser linuxcan / CANlib.** Rejected by ruling: not SocketCAN, and it comes with a
  proprietary SDK.
- **A `gs_usb` adapter instead.** No driver work at all; kept as the fallback if the DKMS build
  proves fragile on the RevPi kernel.
- **Two modules (CAN bridge + 0183 sender) joined by a `nav/fix` topic.** Rejected: the
  per-second fix would ride the bus as a data-plane stream (§6), and core threads can't publish
  off the tick. Revisit if a second consumer of the raw fix appears (then: §6 transport tiering
  ADR).
- **`python-can`.** Not needed: stdlib `socket` covers `AF_CAN`/`CAN_RAW` and the filters.
  That is one less dependency to pin.
- **PGN 129029 for fix quality and altitude.** Deferred: fast-packet reassembly is more code,
  and the operator asked for position, speed, course and heading only.

## Consequences

- The node gains a kernel module it builds itself. A kernel update that DKMS can't build for
  leaves the link `no-adapter`, and the doctor says why.
- A new module, three topics, and contract 0.10.0. The dashboard gains a panel and a per-host
  action.
- The vessel's position crosses the untrusted site LAN in cleartext to one confirmed host. This
  is accepted and warned about (D7, D8).
- Every silent behaviour of `kvaser_usb`, the adapter and the destination's gpsd that we measure
  goes in `docs/quirks.md`.

## Implementation

1. **Ops + measurement (on the node, with the adapter):**
   - the DKMS package, udev rule, link unit and doctor checks;
   - verify the Leaf Lite v2 enumerates (`kvaser_usb`, product id) and accepts listen-only
     (quirk entry either way);
   - record `candump -l` from the vessel bus, measure each PGN's real rate and the source count
     (ledger, corpus).
2. **Contract 0.10.0 and `nav-relay`:**
   - the seams, SocketCAN source, PGN decoders, 0183 encoder, UDP sink and sender thread;
   - the `sender` and `status` features;
   - tests on the corpus plus `vcan0`;
   - boundary and additivity checks green.
3. **Dashboard:** the Nav feed panel and the per-host "Send nav data here" / "Stop" actions.
4. **Rehearsal:**
   - `vcan0` replay → UDP → gpsd on a laptop (`gpsd -N -n udp://0.0.0.0:2947`, `gpspipe -w`);
   - then the real bus to the real device;
   - unplug the adapter mid-run and confirm `V` within the window.
5. **Docs:**
   - CLAUDE.md (module and topic tables, rule 13 per D8, layout's `ops/` row);
   - `docs/quirks.md`;
   - TODO.md.

### Progress

- **2026-11-10, steps 2, 3 and 5 done, and the ops half of step 1** (`dev`, commit `c9ae52a`;
  installed on the node 2026-11-10: driver loading, doctor clean but for the absent adapter):
  - contract 0.10.0;
  - `freshness.RAPID_MIN_S`;
  - the `nav-relay` module (35 tests on frames built from the standard's layouts, and the
    sentences cross-checked with pynmea2);
  - dashboard 0.14.0: the Nav feed panel, Send (a slider carrying a host picker and a port,
    whose edits hold the refresh for up to 60 s) and Stop;
  - ops: the DKMS package, udev rule, link unit, can-utils pin and doctor section.

  The pinned `kvaser_usb` sources were built by hand against 6.18.50+rpt-rpi-2712 (quirks
  Q-013).
- **One change from D7:** the warning sits as a note above the Send slider, not only in the
  no-script confirm, so it shows with script too (rung 4).
- **Still to do:**
  - step 1 on the node with the adapter: `sudo ops/install.sh`, plug in, doctor;
  - check listen-only is accepted (quirks, "Unverified assumptions");
  - record `candump`, and fill the ledger;
  - step 4 (rehearsal to a real gpsd).

## Amendments

### A1 — GGA, VTG and HDT only (operator, 2026-11-10)

> **Reshaped by A4 (2026-11-10):** ZDA is added back, HDT's talker is `HC`, GGA fills its
> placeholder fields with quality `2`, and VTG's mode is `D`.

The operator wants the node to send `$GPGGA`, `$GPVTG` and `$HEHDT`, and nothing else. This
replaces D3's sentence list and ruling R4. `$GPRMC` and `$HCHDG` are no longer sent.

- **`$GPGGA`** (always): UTC time from PGN 126992 (empty if not fresh), lat/lon, quality `1`.
  Satellites, HDOP and altitude are not among the D2 PGNs, so those fields are empty.
- **`$GPVTG`** (always): COG true, SOG in knots and km/h, mode `A`. The magnetic course is
  empty.
- **`$HEHDT`** (when a true heading is known): unchanged. A magnetic heading still becomes true
  with a fresh variation. A magnetic-only heading is no longer sent at all.

**Fail-safe, restated:** stale position → GGA quality `0` with empty position fields (the
explicit "no fix"; it replaces RMC `V`). Stale COG and SOG → VTG with empty fields and mode
`N`. Stale heading, or magnetic only → no HDT. The datagram is still sent every second.

**Cost:** GGA has no date, so gpsd at the destination takes the date from its own clock.
That is unverified (quirks, "Unverified assumptions"), and the rehearsal checks it with
`gpspipe -w`. The D7 warning ("position, speed, course and heading … once a second") still
describes what is sent, so it is unchanged. nav-relay release 0.2.0, with no contract change.

### A2 — A tailnet peer may be a destination (operator, 2026-11-10)

The device the operator wants to send to is on the tailnet. D4 refused tailnet space, so it
couldn't be picked. The operator asked for tailnet addresses in the Send drop-down.

- **Source of the list:** the `tailnet/peers` table tailnet-gateway already publishes from
  tailscaled. That table is not a scan result. It is the overlay's own list of every peer, kept
  current and declaring its `period_s`. Nothing is probed. An nmap sweep of 100.64.0.0/10 would
  find no more than the table and would send probes into the tailnet, so it was not built.
  site-survey and the site map are unchanged.
- **The check (rung 13):** nav-relay subscribes to `tailnet/peers`. A tailnet address passes
  `destination_problem` only if a peer table, still fresh by the `freshness` authority, has
  exactly one peer holding it. If the table is stale or missing, no tailnet address passes (rule
  10). If two peers claim the address, it fails. A site address is checked as in D4.
- **The picker:** the dashboard shows two groups, "Site hosts (last scan)" and "Tailnet peers"
  (fresh peers' IPv4 addresses with their node names, from its `PeerDirectory`). It no longer
  needs a scan when peers are listed. A tailnet destination shows its peer name where a site
  destination shows its MAC.
- **Warning (D7):** reworded so it covers both: unencrypted and readable on the site LAN to a
  site host, inside the tailnet to a peer. It is still may-disturb and still confirmed.
- **Rule 13:** a tailnet destination is inside the trust boundary (ADR-0001), so it is no
  exception. D8's exception still covers only site hosts.
- **Unchanged:** at most `MAX_DESTINATIONS` in total, memory only (R1), one datagram per
  destination per second, nothing sent without a confirmed pick.
- **Cost:** the tailnet ACL must allow this node → peer on the UDP port. If it doesn't, the
  datagram is dropped silently and the panel still counts it as sent (quirks).
- **Versions:** no contract change. Only `NavDestination`'s docstring names the wider check.
  nav-relay release 0.3.0 (inward 0.2.0: `destination_problem(peers=)`, `tailnet_peer`).
  Dashboard 0.15.0 (`PeerDirectory.tailnet_hosts()`).

### A3 — Normal mode when the adapter has no listen-only (operator, 2026-11-10)

The node's Leaf Light v2 (firmware 4.23.589) doesn't offer listen-only through `kvaser_usb`
(quirks Q-015), so D2's guard 1 kept `n2k0` down and nav data never flowed. The operator
ruled: run it without listen-only. Their evidence: they have used this adapter on live
NMEA 2000 buses hundreds of times with no issues.

- **The link unit** asks for listen-only first. If the driver refuses, it brings the link up at
  250 kbit/s in normal mode and says so in its journal. An adapter that offers listen-only
  still gets it.
- **What normal mode means:** the controller ACKs every frame it receives, and sends error
  frames (and can go error-passive, then bus-off) when it sees errors, like any node on the bus.
  It sends no data frame: guard 2 (no send in code, tested) is unchanged. NMEA 2000 is fixed at
  250 kbit/s, so a wrong bitrate, the usual way a listener disturbs a bus, can't come from
  configuration.
- **nav-relay** reads an up link in either mode (rung 13 still checks it is up and is CAN).
  It logs the mode when it changes. `"not-listen-only"` is no longer produced (open vocabulary,
  kept in the contract).
- **The doctor** WARNs on normal mode instead of FAILing (guard 3 becomes a visible check).
- **The dashboard** chip for `"up"` reads "Listening". The mode isn't on the bus; putting it
  there is an additive contract field, not done here.
- **Not changed:** TX of data frames still needs its own ADR, safety review and hardware kill
  (rung 8).
- **Versions:** no contract change. nav-relay release 0.4.0. Dashboard text only.

### A4 — The receiver's sentence format (operator, 2026-11-10)

> **Respelled by A10 (2026-11-11):** the talker is `II`, angles are `ddd.d` and SOG is to 0.01 kn,
> as in the operator's reference capture. A4's sentences, fields and fail-safe are unchanged.

The operator pointed to the string builders in their `collab2.py` "mothership" script, the feed
their receiving system already accepts, as the format to send. The script is a simulator. It
reads one fix from the Kvaser, then dead-reckons from keyboard input and adds position noise,
over serial at 5 Hz. Its sentence shapes are adopted. Its simulation and its bugs are not.

Sent each second, in this order:

- **`$GPGGA`**: time `hhmmss.s`, lat/lon, quality `2`, then the script's fixed satellites (28),
  HDOP (0.61), altitude (-24.72 M) and geoid separation (-33.13 M). Those four come from no PGN
  read (D2). They are placeholders (`nmea0183.GGA_PLACEHOLDERS`), not measurements, and are
  sent only with a fresh position.
- **`$HCHDT`** (was `$HEHDT`): same rule. True heading, or magnetic + a fresh variation.
- **`$GPVTG`**: COG true, SOG in knots (0.1) and km/h (0.01), mode `D`.
- **`$GPZDA`** (back from A1): time, day, month, year, zone `00,00`, when PGN 126992 is fresh.
  This also gives the destination its date, which GGA can't.

**Not copied from the script:** hard-coded `N`/`W` and a `0` prefixed to the longitude (wrong
from 100°); ZDA zone minutes `01`; bare-LF line ends; position noise; whole-degree and
whole-knot rounding (we keep 0.1, the same field shape). Checksums stay uppercase hex, line ends
stay CRLF, and the rate stays 1 Hz (`OUTPUT_PERIOD_S`; 5 Hz since A5).

**Fail-safe, unchanged:** a stale position → GGA quality `0` with every field after it empty
(no placeholders). Stale COG and SOG → VTG mode `N`. No true heading → no HDT. No fresh time →
no ZDA, and GGA's time is empty.

**Cost:** quality `2` and the placeholder HDOP claim more than the node knows. A receiver that
weights by HDOP or treats quality 2 as DGPS-corrected is told so by a constant. That matches
the feed the receiver was built against. PGN 129029 (deferred, see Alternatives) would replace
the constants with real values. Release 0.5.0, with no contract change.

### A5 — Five sends a second (operator, 2026-11-10)

The operator wants a faster feed: 5 Hz, the rate of the `collab2.py` feed the receiver was
built against (A4). `OUTPUT_PERIOD_S` goes from 1.0 to 0.2 s. It is still provisional, and
the ledger's confirmation is now the receiver's need.

- **Inputs keep up:** position (129025) and heading (127250) arrive at about 10 Hz. COG/SOG
  (129026) arrives at about 4 Hz, so roughly one VTG in five repeats a value. System time (126992)
  arrives at 1 Hz, but `current_fix` advances it by the local clock since it arrived, so every
  send carries its own time.
- **Unchanged:** the staleness windows (they judge inputs, not the send rate), the fail-safe,
  the sentences (A4), `MAX_DESTINATIONS`, and the sender's wall-clock deadlines.
- **Load:** about 230 bytes per datagram, so at most about 4.6 kB/s to four destinations.
- **Warning (D7):** now says "five times a second". It is still may-disturb and still confirmed.
- **Versions:** no contract change. nav-relay release 0.6.0, dashboard 0.15.2 (warning text).

### A6 — A true heading wins the heading pick (operator, 2026-11-10)

> **Extended by A9 (2026-11-11):** a magnetic-only heading is now sent as `$HCHDG`, never as HDT.
> **Reversed in part by A11 (2026-11-11):** a magnetic-only heading is sent as HDT after all.

On the boat bus four sources send PGN 127250. The lowest, address 2, sends magnetic heading
with no variation. R3 picked it, so no true heading could be made and no HDT was sent.
Sources 16 and 90 send true heading. The operator needs heading in the feed.

- **The rule:** for the heading only, the fresh source with the lowest address *that gives a
  true heading* wins. That means reference true, or magnetic with its own variation. If no
  fresh source does, R3 applies unchanged: the lowest fresh source wins, and a magnetic-only
  heading still sends no HDT.
- **Not done:** sending a magnetic heading as HDT. That would be off by the variation, and it
  would break rule 5. Also not done: borrowing variation from PGN 127258 or from another
  source. That is a possible later fallback for a bus with only a magnetic compass.
- **Unchanged:** R3 for every other PGN, the staleness windows, and the dashboard's
  several-sources warning. The panel's "selected" mark follows the new pick.
- **Versions:** no contract change. nav-relay release 0.7.0.

### A7 — Destinations survive a restart (operator, 2026-11-10; replaces R1)

The operator wants the node to resume sending to the last confirmed destination when it powers
up on a bus, until they stop it. R1 kept destinations in memory only, and named this as the
alternative. Its cost is that the node starts sending with nobody present. The operator accepts
that cost. The check below keeps the send pointed at the device that was confirmed.

- **The record:** every confirmed Send and every Stop saves the destination table (address,
  port, who picked it, and its identity: the MAC from the scan, or the tailnet peer's node
  name) to `nav-relay.destinations.json` in the registry's `site/` directory, through the
  `DestinationRecord` seam. Writes are atomic and the file is capped. A missing, unreadable or
  malformed file means nothing resumes (rule 10). Teardown wipes `site/`, so a node moved to
  a new site sends to nobody until someone picks again.
- **Resuming (rung 3 restated):** after a restart each recorded destination waits and is sent
  nothing. It resumes once `resume_problem` passes: everything a new pick must pass
  (`destination_problem`), plus the same device. For a tailnet peer, the same node name holds the
  address in a fresh peer table, which comes within seconds of boot. For a site host, the same
  MAC is at the address in a scan. Site-survey scans only when an operator asks (ADR-0007), so
  a site destination resumes on the first scan after boot, not on its own. A different device at
  the address keeps it waiting. Nothing new is sent to it.
- **Forgetting:** only Stop, one host or all of them, including any still waiting, and teardown.
  A new Send to the same host and port replaces its record.
- **Warning (D7):** the Send warning adds "It resumes after a restart once the same device is
  seen again, until you stop it." It is still may-disturb and still confirmed.
- **Not changed:** the bus is never written; a datagram still goes out each period whether or
  not the bus has data (GGA quality 0 without a fix); `MAX_DESTINATIONS`.
- **Not shown yet:** a destination still waiting doesn't appear in `nav/status`, because that
  needs an additive contract field. The journal logs both the wait and the resume.
- **Versions:** no contract change. nav-relay release 0.8.0, inward 0.3.0
  (`RecordedDestination`, `DestinationRecord`, `resume_problem`, `Destination.peer`,
  `DestinationTable.recorded()`). Dashboard 0.15.3 (warning text).

### A8 — The send rate is set on the dashboard (operator, 2026-11-10)

The operator wants to set the send rate from the dashboard, without a code change.

- **The field (ADR-0004):** nav-relay declares `nav-relay.send_rate_hz`, an int from 1 to 10,
  default 5 (A5). It is edited on `/config` like every other field, through `authorize()`.
  The bounds come from the inputs: position and heading arrive at about 10 Hz, so a faster send
  only repeats them. Below 1 Hz, a stale feed would look live for too long.
- **Scope: node.** The rate is matched to the operator's receiving system, which moves with the
  operator from site to site, so teardown keeps it. A value carried over can only be another
  rate inside the bounds.
- **Applying it:** the sender asks `send_period_s` before each send, so a change takes effect
  from the next send, with no restart. A value that can't be read, or is out of bounds, falls
  back to the default (rule 10).
- **Warning (rung 4):** editing the field is may-disturb, because it changes what every current
  destination receives. The Send warning now names the rate on `/config`. `/config` gives int
  fields their min and max in the browser.
- **Unchanged:** the staleness windows (they judge inputs), the sentences, the fail-safe, and
  `MAX_DESTINATIONS`.
- **Versions:** no contract change (`ConfigField` already had `int` with bounds). nav-relay
  release 0.9.0, inward 0.4.0 (`CONFIG_FIELDS`, `SEND_RATE_HZ`, `send_period_s`, `ConfigView`).
  Dashboard 0.15.4.

### A9 — A magnetic-only heading is sent as HDG (operator, 2026-11-11)

> **Superseded by A11 (2026-11-11):** the magnetic-only heading goes out as `$IIHDT`; HDG is no
> longer sent.

The operator wants the heading in the feed even when the bus gives only a magnetic heading with
no variation. A6 left that case sending no heading at all.

- **The sentence:** when no fresh source gives a true heading (A6's pick), and the picked source
  gives a magnetic one, `$HCHDG` is sent in HDT's place: the magnetic heading with the bus's
  deviation already applied, then the deviation and variation fields empty
  (`$HCHDG,98.0,,,,*hh`). HDT and HDG are never both sent; a true heading still wins and sends
  HDT only.
- **Why HDG, not HDT:** HDT means true. A magnetic value in it would be off by the variation and
  would break rule 5, as A6 said. HDG says magnetic, and its empty variation says none is known,
  so the receiver can apply its own. HDM was the other option; HDG was preferred (not
  deprecated in NMEA 0183 v4).
- **Still not done:** borrowing variation from PGN 127258 or another source (A6).
- **Cost:** the receiver was built against `collab2.py`, which sends HDT only (A4). Whether it
  reads HDG is unverified (quirks, "Unverified assumptions"). A receiver that ignores HDG is
  no worse off than before.
- **Warning (D7):** names the heading as "true, or magnetic when the bus gives no variation".
  It is still may-disturb and still confirmed.
- **Unchanged:** A6's pick, the staleness windows, the fail-safe (a stale heading sends neither),
  the rate, `MAX_DESTINATIONS`.
- **Versions:** no contract change (`NavFix.heading_mag_deg` already carries it). nav-relay
  release 0.10.0, inward unchanged (0.4.0). Dashboard 0.15.5 (warning and Nav feed text).

### A10 — The capture's spelling (operator, 2026-11-11)

The operator supplied a reference capture of NMEA 0183 (talker `II`, e.g. `$IIHDT,095.0,T*2E`,
`$IIVTG,039.3,T,025.3,M,0.02,N,0.04,K,D*3A`) and asked that the feed match its format. Checked
first by feeding a true heading of 95.0° through the reader and sender with the test suite's
fakes. The values and checksums were right; the spelling differed.

- **Talker:** `II` on every sentence: `$IIGGA`, `$IIHDT` (or `$IIHDG`, A9), `$IIVTG`, `$IIZDA`.
  Was `GP` and `HC` (A4, from `collab2.py`). `nmea0183.TALKER`.
- **Angles:** heading and course to 0.1° with three digits before the point: `095.0`, `005.0`,
  and `000.0` for 359.96 (never `360.0`, unchanged). In HDT, HDG and VTG.
- **Speed:** VTG's knots to 0.01 (`0.02`), was 0.1. km/h stays 0.01.
- **Unchanged:** the sentences and their order, every field's meaning (rule 5: only the spelling
  of the same value changes), the fail-safe (stale fields still go out empty; the capture shows
  empty VTG speed fields too), GGA's minutes (4 decimals; the capture mixes 4 and 5), GGA's
  placeholders (A4), ZDA's `hhmmss.s` time and `00,00` zone, CRLF, uppercase checksums, the rate.
- **Not copied from the capture:** VTG's magnetic course (`025.3,M`). The node knows it only
  with a fresh variation; it stays empty. *(Filled since A12, when a variation is known.)* The capture's other sentences (GLL, GSA, GSV, DTM,
  VHW, ROT, MWV, MTW, XDR, MWD, GRS, PMAROUT) are not sent. D2 reads none of their PGNs.
- **Cost:** a parser that matches on `$GP`/`$HC` (rather than the sentence type) stops seeing
  the feed. gpsd matches on the sentence type, but that is unverified with `II` on the device
  (quirks, "Unverified assumptions"). A parser that splits on commas and calls `float()` reads
  the same values as before.
- **Not done:** the true-heading fake was a one-off check, not a mode. Nothing injects data
  into the feed.
- **Versions:** no contract change. nav-relay release 0.11.0, inward unchanged (0.4.0).

### A11 — A magnetic-only heading is sent as HDT (operator, 2026-11-11; supersedes A9)

The operator wants a true heading in the feed on every bus. HDT is the sentence the receiver
reads (A4, A10); whether it reads A9's HDG is unverified. Asked where a faked true heading
should go (the test suite, a live test mode, or the live feed), the operator chose the live
feed: a magnetic heading is sent as HDT when no true one is known.

- **The sentence:** HDT carries the true heading when one is known (A6's pick: true, or
  magnetic + its own fresh variation). Otherwise it carries the magnetic heading with the bus's
  deviation applied, labelled `T` (`nmea0183.hdt_heading`). HDG is no longer sent.
- **What it costs:** that HDT is off by the local magnetic variation, which can be several
  degrees, more at high latitudes. A6 and A9 refused this for that reason. The operator accepts
  it. A receiver using it for anything that needs a true bearing gets the error with no sign.
- **Rule 5 still holds inside the node:** `NavFix.heading_true_deg` still means true and is
  None in this case; the substitution happens only in the outgoing NMEA 0183 sentence (a vendor
  format, core). Nothing on the bus changes meaning.
- **Made visible:** the dashboard's Nav feed shows "Magnetic sent as true" with a warn chip, and
  the Send warning (D7) says the magnetic heading is sent as true, off by the local variation.
  It is still may-disturb and still confirmed.
- **Not done:** borrowing variation from PGN 127258 (D2 doesn't read it) to correct the value
  first. That would turn this case into a real true heading, and is the natural next step.
- **Unchanged:** A6's pick (a true source still wins), the staleness windows (a stale heading
  sends no HDT), the rest of the sentences, A10's spelling, the rate, `MAX_DESTINATIONS`.
- **Versions:** no contract change. nav-relay release 0.12.0, inward unchanged (0.4.0).
  Dashboard 0.15.6 (warning and Nav feed text).

### A12 — VTG carries the magnetic course (operator, 2026-11-11)

The operator's reference capture (A10) fills VTG's magnetic course (`$IIVTG,039.3,T,025.3,M,…`,
true minus a 14.0° E variation). The node left it empty.

- **The field:** VTG's magnetic course is the true course minus `NavFix.variation_deg` (east
  positive), to 0.1° in `ddd.d`, wrapping into [0, 360). It is filled only when both are fresh.
  The variation is the one the picked heading source gives (A6), the same one that turns a
  magnetic heading or course true. Otherwise the field stays empty, as before.
- **Not done:** a variation from PGN 127258 (A11's next step would fill this field too).
- **Unchanged:** the true course, the speeds, the mode, the fail-safe, A10's spelling, A11.
- **Versions:** no contract change. nav-relay release 0.13.0, inward unchanged (0.4.0).
