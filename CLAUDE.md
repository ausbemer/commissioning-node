# commissioning-node — Workspace Context

> Stage 0 modular monolith following the Additive-Contract meta-architecture.
> Binding spec: `META-ARCHITECTURE.md`, **v0.4.0** (recorded in ADR-0001). Never
> edit it, and keep its version line; domain facts live here.

## Domain

commissioning-node runs on a Revolution Pi (Debian 13, Python 3.13). It is a Tailscale network
gateway that is dropped onto a site network for a commissioning and testing timeline, then
pulled off and reused somewhere else. While it is on site it gives remote access over the
tailnet, configures the site's Axis cameras through VAPIX, and relays their streams through a
MediaMTX server. Every deployment is a new network, so Tailscale configuration must be
adjustable by an operator but automatic where possible. A local dashboard is the config and
ops surface.

Trust boundary (ADR-0001): the tailnet, with a local admin-credential fallback for when
the tailnet is unavailable. Both doors exist (ADR-0003): the dashboard serves the local door
(loopback) and the tailnet door on 8080, and the TLS admin fallback on 8443.

## Architecture stage

**Stage 0** — one repo, one deployable, one owner. All spec disciplines are live
(additive contracts, bus-only communication, schema_version on the wire, capability
registry); all polyrepo ceremony is deferred. Graduation to Stage 1 happens when a
spec §10 trigger fires — see WORKFLOW.md → "Graduation".

Stack: Python 3.13 / Pydantic v2 (spec baseline is 3.11+; this node runs 3.13.5). Bus
delivery is synchronous and in-process; the eventual broker is undecided.

## Layout

| Path | Role |
|------|------|
| `interfaces/` | The shared contract package (future `commissioning-node-interfaces` repo). Additive-only; version `0.10.0`. All cross-module types live here and nowhere else. |
| `bus/` | In-process dispatcher. Same pub/sub API a real broker adapter will expose. |
| `modules/` | One directory per module, each with the spec §4 layout (interface/ core/ features/). |
| `main.py` | Composition root: composes modules onto the bus, owns the tick loop, the node card, capability aggregation and `invoke()`. Imports everything; imported by nothing. |
| `config_registry/` | Bus-coupled infra (§4), the one §6 bypass of the bus (ADR-0004): declared `ConfigField`s, values under the daemon's state directory (`site/` wiped at teardown, `node/` kept), secrets as 0600 files only their owner can locate. Wired by `main.py`; no module imports it. |
| `freshness/` | Neutral package (§4): the one staleness-window authority for renewed levels, `clamp(3 × period_s, min, max)`, with a lower named floor (`RAPID_MIN_S`) for the NMEA 2000 feed. Used by stream-relay, the dashboard and nav-relay. |
| `tools/check_additivity.py` | Contract shape check (§3/§8.1): strict superset, nested shapes typed or declared in `schemas/blind_spots.txt`. Run `check` in CI, `snapshot` at release. |
| `tools/check_boundaries.py` | Ontology check (§4/§8.1): every top-level package has a tier and keeps that tier's import rules. A new neutral or bus-coupled package is declared in its config sets. |
| `tests/` | Smoke test (bus round-trip), additivity test, boundary test (with planted violations), plus per-module unit tests. Keep all green. |
| `ci.sh` | The whole gate, the same locally and in CI. |
| `tools/ledgers/`, `tests/replay/` | Evidence for behaviour/safety constants and the replay corpus (§8.11/§8.12) — this node acts on the world. |
| `docs/quirks.md` | Vendor quirk registry for tailscaled, MediaMTX, Axis VAPIX, nmap, GitHub, the host's Docker, the RevPi image's firewalld and the Kvaser driver (§7). |
| `ops/` | Ops tier (ADR-0002, ADR-0003): `install.sh` (one-command bring-up after the git clone, ADR-0002 A2: idempotent, `--dry-run`; also the Python runtime, the fallback TLS key pair, the Tailscale operator, the admin-password prompt, and a closing doctor run), `doctor.sh` (read-only), `set-admin-password.sh` (+ `admin_cred.py`, the scrypt credential writer), `tailscale-operator.sh` (renews tailscaled's operator as root, installed as a root-owned copy; ADR-0002 A4), `update.sh` + `update_helper.py` (the root updater: fetches into root's release checkout `/opt/commissioning-node-release`, verifies, installs, runs the doctor, rolls back; root-owned copies, started by a `.path` on the daemon's request; ADR-0009), `pins.sh` (Tailscale 1.102.5, MediaMTX v1.21.1, nmap 7.95+dfsg-3, can-utils 2023.03-1+b2, the `kvaser_usb` driver sources at v6.18.50 by sha256), `paths.sh` (host paths, incl. the config registry's state directory, + the daemon user, recorded at first install, and the running-commit record, ADR-0009), MediaMTX config + its check, the scoped nftables firewall (MediaMTX ports and dashboard 8080; forwarding from the tailnet, and from the site LAN only into it; its unit also enables IPv4 forwarding for the subnet router once the table loads), the three entries it makes in the RevPi image's firewalld (the fallback's 8443 open, `tailscale0` trusted, ADR-0002 A1; the `site-to-tailnet` forward policy, A3), and the systemd units.; and the NMEA 2000 adapter (ADR-0010): `dkms/kvaser_usb/` (the installer builds the driver), the udev rule naming it `n2k0`, and `commissioning-node-can@.service` (250 kbit/s, listen-only, or the link stays down). Never imported. |

**§4 tiers in this repo:** contract `interfaces/` · bus `bus/` · modules `modules/` ·
neutral packages `freshness/` · bus-coupled infra `config_registry/` · ops tier `ops/` · composition root `main.py`.

## Topics (contract v0.10.0)

Not on the wire: `ConfigField` (0.3.0) is a config declaration, shared by the module that
declares a field and the surface that edits it (ADR-0004).

| Topic | Payload | Producer → consumers |
|-------|---------|----------------------|
| `system/tick` | `Tick` (declares `period_s`) | `main.py` → tailnet-gateway, stream-relay, site-survey, nav-relay |
| `system/card` | `NodeCard` (nested `ModuleInfo`) | `main.py` → dashboard |
| `camera/register` | `CameraRegistration` (command) | operator surface via `main.invoke()` → camera-config |
| `camera/announced` | `CameraAnnouncement` | camera-config → stream-relay, dashboard |
| `stream/announced` | `StreamAnnouncement` (nested `StreamEndpoint`) | stream-relay → dashboard |
| `tailnet/status` | `TailnetStatus` (0.7.0: `dns_name`) | tailnet-gateway → stream-relay, site-survey, dashboard |
| `tailnet/peers` | `TailnetPeers` (nested `TailnetPeer`, 0.6.0: `endpoint`), declares `period_s` | tailnet-gateway → dashboard (caller identity, ADR-0003; the nav Send picker), nav-relay (checks a tailnet destination, ADR-0010 A2) |
| `tailnet/apply` | `TailnetApply` (command; no values, no secret) | dashboard via `main.invoke()` → tailnet-gateway writer (ADR-0005) |
| `tailnet/apply-result` | `TailnetApplyResult` | tailnet-gateway → dashboard |
| `site/scan` | `SiteScan` (command; no targets) | dashboard via `main.invoke()` → site-survey (ADR-0007) |
| `site/hosts` | `SiteHosts` (nested `SiteHost`), a snapshot per completed scan | site-survey → dashboard, nav-relay (checks a destination, ADR-0010) (camera-config planned, ADR-0007 step 5) |
| `site/scan-result` | `SiteScanResult` | site-survey → dashboard |
| `camera/identified` | `CameraIdentification` (not a registration) | camera-config → dashboard; **planned** (ADR-0007 step 5): no producer yet |
| `node/update-status` | `NodeUpdateStatus` (nested `NodeVersion`), declares `period_s` (0.8.0) | node-updater → dashboard (ADR-0009) |
| `node/update-check` | `NodeUpdateCheck` (command; no values, 0.8.0) | dashboard via `main.invoke()` → node-updater (ADR-0009) |
| `node/update` | `NodeUpdate` (command; the expected commit only, 0.9.0) | dashboard via `main.invoke()` → node-updater, which leaves root a request (ADR-0009 D3) |
| `node/update-result` | `NodeUpdateResult` (nested `NodeVersion`, 0.9.0) | node-updater (its refusals, and the root updater's record) → dashboard |
| `nav/destination` | `NavDestination` (command: send to / stop a scanned host) | dashboard via `main.invoke()` → nav-relay (ADR-0010) |
| `nav/destination-result` | `NavDestinationResult` | nav-relay → dashboard |
| `nav/status` | `NavStatus` (nested `NavFix`, `NavFeedSource`, `NavDestinationState`), declares `period_s` | nav-relay → dashboard |

## Modules

| Module | Responsibility | Inward interface version |
|--------|----------------|--------------------------|
| `tailnet-gateway` (`modules/tailnet_gateway/`) | Bridge to tailscaled: reports tailnet status and the peer table; detects the site networks and proposes them as routes for operator confirmation (ADR-0005 A3). Sole writer of Tailscale state. Declares its config fields (hostname, tags, auth key; ADR-0004); joins, renames, sets advertised routes (default: the detected site networks) and leaves the site tailnet on a confirmed request, and rejoins a recorded join on its own (ADR-0005; on by default, `CN_TAILNET_WRITER=0` switches it off); stops advertising routes on request (`routes-off`). Reports each peer's direct endpoint for the site map (ADR-0007) and the node's MagicDNS name (ADR-0008). | 0.8.0 |
| `camera-config` (`modules/camera_config/`) | Bridge to Axis VAPIX: knows the site's cameras; will probe and (operator-confirmed) configure them. Sole writer to cameras. | 0.1.0 |
| `stream-relay` (`modules/stream_relay/`) | Bridge to MediaMTX: plans one relay path per camera and announces tailnet-only endpoints. Sole writer of MediaMTX config. | 0.1.0 |
| `site-survey` (`modules/site_survey/`) | Bridge to nmap and the neighbour table: scans the site networks once per operator request (gentle, unprivileged, ports 80/443/554) and publishes every host that answered, with MAC, maker, hostname and open ports (ADR-0007). Never writes to a device; hosts are never persisted. | 0.1.0 |
| `node-updater` (`modules/node_updater/`) | Bridge to GitHub: read-only, unauthenticated (`git ls-remote` over HTTPS, the public API). Reads what the node runs from the root-written `running.json`, checks the node's update channel (`releases` or `dev`, node-scoped config) on a schedule and on the operator's Check now, and offers only the newest commit whose CI passed, and only if newer (ADR-0009). On a confirmed Update it leaves the root updater a request with one expected commit and no code, and publishes root's record of the outcome; off unless `CN_NODE_UPDATE=1` (ADR-0009 D3). | 0.2.0 |
| `nav-relay` (`modules/nav_relay/`) | Bridge from a vessel's NMEA 2000 bus (Kvaser Leaf Lite v2, SocketCAN `n2k0`, listen-only if the adapter offers it, else normal mode, ADR-0010 A3; never sends a frame) to NMEA 0183 over UDP (ADR-0010). Reads four PGNs (position, COG/SOG, heading, time), sends `$IIGGA` + `$IIHDT` (true, else the magnetic heading labelled true, ADR-0010 A11) + `$IIVTG` + `$IIZDA` (the capture's spelling, A10) at the operator's rate (node-scoped `send_rate_hz`, 1–10 Hz, default 5; ADR-0010 A4, A5, A8) to each host an operator picked from the last site scan or the current tailnet peers (up to 4; ADR-0010 A2), kept across restarts and resumed once the same device checks again (site state, ADR-0010 A7). A stale position is sent as "no fix" (GGA quality 0). | 0.4.0 |
| `dashboard` (`modules/dashboard/`) | Operator config + ops surface: HTTP view of node card, tailnet, cameras, streams and wire versions behind three doors (local, tailnet, TLS admin fallback); every write passes its one `authorize()` (ADR-0003); edits the config registry at `/config` and applies the tailnet config from the overview (ADR-0004, ADR-0005); restarts its own service from `/config` (ADR-0003 amendment); first-party scripts only (ADR-0006); opens the overview on the site map and runs the operator's Scan (ADR-0007); redirects the node's MagicDNS name to its tailnet IP (ADR-0008); shows what runs and any update on the overview, with Check now and the Update slider (ADR-0009); shows the nav feed and sends nav data to a host the operator picks from the scan or the tailnet peers (ADR-0010, A2). | 0.15.0 |

Kebab-case is the module's name (logs, capability flags, tables); snake_case is its package
directory and import path.

## Rules for agents working here

1. Contracts only grow (spec §3): add optional fields, never rename/remove/retype.
   Run `python tools/check_additivity.py check` before committing contract changes.
2. Cross-module types go in `interfaces/` only. Module-internal types go in that
   module's `interface/`. Modules never import each other's internals.
3. Everything published on the bus is a dict carrying `schema_version`.
4. Cores are I/O only. Business logic lives in features implementing the module's
   `Feature` protocol.
5. Semantics never mutate (spec §8.6). New meaning → new field + deprecate the old.
6. Work on `dev`; `master` receives promotions.
7. Before claiming a cross-module capability exists, check the capability registry.
8. Nested shapes are models (subclass `Shape`), never bare dicts (spec §3). An untyped
   field that must stay is declared in `schemas/blind_spots.txt` with its reason.
9. New top-level package? Decide its §4 tier first and declare it in
   `tools/check_boundaries.py`. Neutral and bus-coupled packages sit at the top level, named
   for what they do; the ops tier lives in `ops/` and nothing imports it (§10). A derived
   fact several modules need gets ONE canonical authority (a neutral package), never a
   second implementation (§4).
10. Grants of liveness or authority are renewed levels, not one-shot edges (§5). Enrichment
    from a droppable feed names its safe default and fails toward it.
11. Acting on the world (hardware, shared stores, other people's systems) follows the §11
    ladder, and every behaviour/safety constant is measured and ledgered (§8.11).
12. Secrets are secrets from birth (§8.9): flagged at declaration, masked, never on the bus
    or in logs.
13. **Domain-specific:** the site LAN is untrusted. Never advertise a stream or surface on a
    site-LAN address; tailnet addresses only (ADR-0001). The one exception is the TLS admin
    fallback on 8443 (ADR-0003). nav-relay's NMEA 0183 datagrams are a second, outbound-only
    exception: sent to a host an operator picked from the scan and confirmed, with nothing on
    the node listening (ADR-0010 D8). Sending them to a current tailnet peer is no exception
    (ADR-0010 A2). A name is never served on 8080; the node's MagicDNS name
    only redirects to its tailnet IP (ADR-0008). Every request is sorted into a door and every write passes
    the dashboard's single `authorize()`; a new surface or write path goes through the same
    doors, never around them.
14. **Domain-specific:** Axis cameras belong to the site — the first write to any camera is
    operator-confirmed (§11 rung 3), and its warning appears in the action manifest (§5).
15. **Domain-specific:** MediaMTX's ports and the dashboard's 8080 are reachable only from the tailnet and loopback.
    The `inet commissioning_node` nftables table enforces this, and `mediamtx.service`
    refuses to run without it. Its forward chain lets the tailnet open forwarded connections
    (the node is a subnet router, ADR-0005) and the site LAN open them only into the tailnet
    (ADR-0005, 2026-10-21), and drops the rest; forwarding is enabled only after it loads. Never `flush ruleset` and never enable Debian's
    `nftables.service` (ADR-0002). A new MediaMTX server or port also means a firewall entry.
16. Vendor calls (tailscale, VAPIX, MediaMTX, nmap, GitHub, SocketCAN/NMEA 2000, NMEA 0183) live only in their bridge module's `core/`
    adapter behind an `interface/` seam; every silent vendor behaviour you measure goes in
    `docs/quirks.md`.

## Skills to reach for

Reach for these installed skills at the matching moment (they encode the workflow, not just
capabilities):

| Moment | Skill |
|--------|-------|
| Making or recording a design decision (tech choice, feature graduation, pulling the transport-tiering lever) | `engineering:architecture` — writes the ADR into `docs/adr/` (spec §7) |
| Before merging a feature to `dev` | `engineering:code-review` — check additive-contract compliance and the forwarding-trap rule (§8.2) |
| Designing a new module's boundaries, or a graduation | `engineering:system-design` |
| Planning tests for a feature or a contract change | `engineering:testing-strategy` |
| Writing `interface/README.md`, a CLAUDE.md, or WORKFLOW.md | `engineering:documentation` |
| Deprecations piling up — is it time to schedule a MAJOR? (§8.3) | `engineering:tech-debt` |
| Standing guardrails (nightly "every pin references a real tag", drift checks) | `schedule` |
| Debugging a failure that isn't obvious | `engineering:debug` |

At Stage 1 these also apply: `engineering:deploy-checklist` (releasing via the deploy repo),
`engineering:incident-response` and `engineering:standup` (running services, multiple owners).

## Current focus

See `TODO.md`. Decisions and their reasons: `docs/adr/`.
