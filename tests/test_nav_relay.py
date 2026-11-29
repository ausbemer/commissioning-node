"""nav-relay (ADR-0010): the NMEA 2000 decoder, the NMEA 0183 encoder, the freshness and source
policy, the destination rule, and the whole path over the real bus with a fake CAN source and
UDP sink.

The frames are built here from the standard's field layouts. There is no recording from a real
vessel yet (the replay corpus is step 1 of ADR-0010's implementation, on the node). No real
position is recorded here.
"""
from __future__ import annotations

import ast
import calendar
import inspect
import math
import struct
import subprocess

import pytest

import interfaces
import main
from bus import Bus
import modules.nav_relay.interface as nav_relay_if
from modules.nav_relay.core import n2k, nmea0183, socketcan_source
from modules.nav_relay.core.socketcan_source import SocketCanSource, listen_only
from modules.nav_relay.core.workers import Reader, Sender
from modules.nav_relay.interface import (ALLOWLIST, LINK_UP, MAX_DESTINATIONS, LinkReport,
                                         NavSource, Reading, current_fix, destination_problem)
from modules.tailnet_gateway.interface import OverlaySnapshot

NET = "10.20.30.0/24"
SELF = "10.20.30.2"
PLOTTER = "10.20.30.50"


# -- frames, built from the standard's layouts --------------------------------------------------

def can_id(pgn: int, source: int, priority: int = 2) -> int:
    return (priority << 26) | (pgn << 8) | source


def position(lat: float, lon: float) -> bytes:
    return struct.pack("<ii", round(lat * 1e7), round(lon * 1e7))


def cog_sog(cog_deg: float, sog_ms: float, magnetic: bool = False) -> bytes:
    return struct.pack("<BBHHH", 7, 0xFC | (1 if magnetic else 0),
                       round(math.radians(cog_deg) * 1e4), round(sog_ms * 100), 0xFFFF)


def vessel_heading(heading_deg: float, magnetic: bool = False, deviation_deg: float | None = None,
                   variation_deg: float | None = None) -> bytes:
    dev = 0x7FFF if deviation_deg is None else round(math.radians(deviation_deg) * 1e4)
    var = 0x7FFF if variation_deg is None else round(math.radians(variation_deg) * 1e4)
    return struct.pack("<BHhhB", 3, round(math.radians(heading_deg) * 1e4), dev, var,
                       0xFC | (1 if magnetic else 0))


def system_time(unix: float) -> bytes:
    return struct.pack("<BBHI", 1, 0xF0, int(unix // 86400), round((unix % 86400) * 1e4))


class FakeSource:
    """A link that is up, with frames queued by the test."""

    def __init__(self, report: LinkReport = LinkReport(LINK_UP)) -> None:
        self.report, self.frames, self.closed = report, [], 0

    def check_link(self) -> LinkReport:
        return self.report

    def receive(self, timeout_s: float):
        return self.frames.pop(0) if self.frames else None

    def close(self) -> None:
        self.closed += 1


class FakeSink:
    def __init__(self) -> None:
        self.sent: list[tuple[str, int, bytes]] = []
        self.fail: OSError | None = None

    def send(self, address: str, port: int, payload: bytes) -> None:
        if self.fail:
            raise self.fail
        self.sent.append((address, port, payload))


class FakeOverlay:
    def __init__(self, snapshot: OverlaySnapshot) -> None:
        self.snapshot = snapshot

    def read(self) -> OverlaySnapshot:
        return self.snapshot


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


# -- the decoder --------------------------------------------------------------------------------

def test_pgn_and_source_come_from_the_29_bit_id() -> None:
    for pgn in ALLOWLIST:
        assert n2k.pgn_of(can_id(pgn, 35, priority=3)) == pgn
        assert n2k.source_of(can_id(pgn, 35)) == 35
    # A PDU1 PGN carries a destination in its low byte; it isn't part of the PGN.
    assert n2k.pgn_of(can_id(59904, 0) | 0x2100) == 59904


def test_kernel_filters_match_exactly_the_allowlist() -> None:
    raw = n2k.kernel_filters()
    pairs = [struct.unpack_from("=II", raw, i) for i in range(0, len(raw), 8)]
    assert len(pairs) == len(ALLOWLIST)
    for (fid, mask), pgn in zip(pairs, ALLOWLIST):
        assert fid == (pgn << 8) | n2k.CAN_EFF_FLAG
        assert mask & n2k.CAN_RTR_FLAG and mask & n2k.CAN_EFF_FLAG
        assert mask & 0xFF == 0                        # any source
        assert (can_id(pgn, 99) | n2k.CAN_EFF_FLAG) & mask == fid


def test_parse_frame_keeps_only_extended_data_frames() -> None:
    def raw(cid: int, data: bytes = b"\x00" * 8) -> bytes:
        return n2k.FRAME.pack(cid, len(data), data)
    cid = can_id(129025, 1)
    assert n2k.parse_frame(raw(cid | n2k.CAN_EFF_FLAG)) == (cid, b"\x00" * 8)
    assert n2k.parse_frame(raw(0x123)) is None                                    # standard id
    assert n2k.parse_frame(raw(cid | n2k.CAN_EFF_FLAG | n2k.CAN_RTR_FLAG)) is None
    assert n2k.parse_frame(raw(cid | n2k.CAN_EFF_FLAG | n2k.CAN_ERR_FLAG)) is None
    assert n2k.parse_frame(b"\x00" * 4) is None


def test_decode_each_allowlisted_pgn() -> None:
    p = n2k.decode(129025, position(48.1173, -11.5166667))
    assert p["lat"] == pytest.approx(48.1173) and p["lon"] == pytest.approx(-11.5166667)
    c = n2k.decode(129026, cog_sog(84.4, 11.52))
    assert c["reference"] == "true" and math.degrees(c["cog"]) == pytest.approx(84.4, abs=0.01)
    assert c["sog"] == pytest.approx(11.52)
    h = n2k.decode(127250, vessel_heading(270.0, magnetic=True, deviation_deg=-1.5, variation_deg=3.1))
    assert h["reference"] == "magnetic"
    assert math.degrees(h["heading"]) == pytest.approx(270.0, abs=0.01)
    assert math.degrees(h["deviation"]) == pytest.approx(-1.5, abs=0.01)
    assert math.degrees(h["variation"]) == pytest.approx(3.1, abs=0.01)
    t = n2k.decode(126992, system_time(1762790400.5))
    assert t["utc"] == pytest.approx(1762790400.5)


def test_not_available_decodes_to_none_never_a_value() -> None:
    p = n2k.decode(129025, struct.pack("<ii", 0x7FFFFFFF, 0x7FFFFFFF))
    assert p == {"lat": None, "lon": None}
    c = n2k.decode(129026, struct.pack("<BBHHH", 0, 0xFF, 0xFFFF, 0xFFFF, 0xFFFF))
    assert c == {"reference": None, "cog": None, "sog": None}
    h = n2k.decode(127250, struct.pack("<BHhhB", 0, 0xFFFF, 0x7FFF, 0x7FFF, 0xFF))
    assert h == {"heading": None, "deviation": None, "variation": None, "reference": None}
    assert n2k.decode(126992, struct.pack("<BBHI", 0, 0, 0xFFFF, 0xFFFFFFFF)) == {"utc": None}
    # Out of range is not a value either.
    assert n2k.decode(129025, struct.pack("<ii", 95 * 10**7, 0))["lat"] is None


def test_decode_refuses_short_frames_and_other_pgns() -> None:
    assert n2k.decode(129025, b"\x00" * 7) is None
    assert n2k.decode(130306, b"\x00" * 8) is None


# -- the encoder --------------------------------------------------------------------------------

def test_checksum_matches_the_textbook_rmc() -> None:
    assert nmea0183.checksum("GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W") == "6A"


def test_gga_with_a_fix() -> None:
    fix = interfaces.NavFix(lat=48.1173, lon=-11.5166667,
                            utc=calendar.timegm((1994, 3, 23, 12, 35, 19)) + 0.25)
    s = nmea0183.gga(fix)
    body = "IIGGA,123519.2,4807.0380,N,01131.0000,W,2,28,0.61,-24.72,M,-33.13,M,,"
    assert s == f"${body}*{nmea0183.checksum(body)}\r\n"
    assert len(s) <= nmea0183.MAX_LEN


def test_gga_without_a_fix_is_quality_0_with_nothing_in_it() -> None:
    s = nmea0183.gga(interfaces.NavFix(sog_kn=3.0, cog_true_deg=10.0))
    assert s.startswith("$IIGGA,,,,,,0,,,,,,,,*")


def test_time_rounds_to_tenths_once() -> None:
    utc = calendar.timegm((2026, 11, 10, 19, 0, 0)) + 0.3      # 0.3 is 0.29999… in binary
    assert nmea0183.gga(interfaces.NavFix(utc=utc)).startswith("$IIGGA,190000.3,")
    late = calendar.timegm((2026, 12, 31, 23, 59, 59)) + 0.96   # carries into the new year
    assert nmea0183.zda(interfaces.NavFix(utc=late)).startswith("$IIZDA,000000.0,01,01,2027,00,00*")


def test_vtg() -> None:
    body = "IIVTG,084.4,T,,M,22.40,N,41.48,K,D"
    s = nmea0183.vtg(interfaces.NavFix(sog_kn=22.4, cog_true_deg=84.4))
    assert s == f"${body}*{nmea0183.checksum(body)}\r\n"
    assert nmea0183.vtg(interfaces.NavFix(sog_kn=1.0)).startswith("$IIVTG,,T,,M,1.00,N,1.85,K,D*")
    assert nmea0183.vtg(interfaces.NavFix()).startswith("$IIVTG,,T,,M,,N,,K,N*")



def test_vtg_fills_the_magnetic_course_from_a_known_variation() -> None:
    """ADR-0010 A12: as in the capture, 039.3 T with 14.0 E variation is 025.3 M."""
    s = nmea0183.vtg(interfaces.NavFix(cog_true_deg=39.3, sog_kn=0.02, variation_deg=14.0))
    assert s == "$IIVTG,039.3,T,025.3,M,0.02,N,0.04,K,D*3A\r\n"          # the capture, byte for byte
    s = nmea0183.vtg(interfaces.NavFix(cog_true_deg=259.4, sog_kn=0.1, variation_deg=-14.8))
    assert s.startswith("$IIVTG,259.4,T,274.2,M,")                        # west variation
    assert nmea0183.vtg(interfaces.NavFix(cog_true_deg=5.0, variation_deg=10.0)).startswith("$IIVTG,005.0,T,355.0,M,")
    assert nmea0183.vtg(interfaces.NavFix(cog_true_deg=5.0)).startswith("$IIVTG,005.0,T,,M,")  # none known
    assert nmea0183.vtg(interfaces.NavFix(sog_kn=1.0, variation_deg=3.0)).startswith("$IIVTG,,T,,M,1.00,N,")
    # End to end: a magnetic compass with its own variation fills it; the COG/SOG PGN's course is true.
    rad = math.radians
    mag = reading(127250, {"heading": rad(100), "deviation": None, "variation": rad(-14.8),
                           "reference": "magnetic"}, at=100.0)
    cs = reading(129026, {"reference": "true", "cog": rad(259.4), "sog": 0.1 / 1.943844}, at=100.0)
    fix, _ = current_fix([mag, cs], 100.2)
    assert "$IIVTG,259.4,T,274.2,M,0.10,N," in nmea0183.datagram(fix).decode()

def test_rounding_never_prints_60_minutes_or_360_degrees() -> None:
    s = nmea0183.gga(interfaces.NavFix(lat=1.99999999, lon=-179.999999999))
    assert ",0200.0000,N,18000.0000,W," in s
    assert nmea0183.vtg(interfaces.NavFix(cog_true_deg=359.96)).startswith("$IIVTG,000.0,T,")
    assert nmea0183.hdt(interfaces.NavFix(heading_true_deg=359.97)).startswith("$IIHDT,000.0,T*")


def test_gga_hdt_vtg_zda_in_that_order() -> None:
    assert nmea0183.hdt(interfaces.NavFix(heading_true_deg=274.07)).startswith("$IIHDT,274.1,T*")
    assert nmea0183.hdt(interfaces.NavFix(heading_mag_deg=12.0)).startswith("$IIHDT,012.0,T*")  # A11
    assert nmea0183.hdt(interfaces.NavFix()) is None
    full = nmea0183.datagram(interfaces.NavFix(lat=1.0, lon=2.0, sog_kn=3.0, cog_true_deg=4.0,
                                               heading_true_deg=5.0, heading_mag_deg=6.0,
                                               variation_deg=-1.0, utc=0.0)).decode()
    assert [line[1:6] for line in full.split("\r\n") if line] == ["IIGGA", "IIHDT", "IIVTG", "IIZDA"]
    assert nmea0183.zda(interfaces.NavFix()) is None
    bare = nmea0183.datagram(interfaces.NavFix()).decode()
    assert [line[1:6] for line in bare.split("\r\n") if line] == ["IIGGA", "IIVTG"]



def test_the_receivers_capture_byte_for_byte() -> None:
    """Lines from the operator's reference capture (A10) come out the same, checksum included."""
    assert nmea0183.hdt(interfaces.NavFix(heading_true_deg=95.0)) == "$IIHDT,095.0,T*2E\r\n"
    assert nmea0183.hdt(interfaces.NavFix(heading_true_deg=94.9)) == "$IIHDT,094.9,T*26\r\n"
    assert nmea0183.zda(interfaces.NavFix(utc=calendar.timegm((2025, 7, 1, 16, 49, 43)))) \
        == f"$IIZDA,164943.0,01,07,2025,00,00*{nmea0183.checksum('IIZDA,164943.0,01,07,2025,00,00')}\r\n"
    vtg = nmea0183.vtg(interfaces.NavFix(cog_true_deg=39.3, sog_kn=0.02))
    assert vtg.startswith("$IIVTG,039.3,T,,M,0.02,N,0.04,K,D*")     # magnetic course not known


# -- the policy: freshness and source selection --------------------------------------------------

def reading(pgn: int, values: dict, at: float, source: int = 10) -> Reading:
    return Reading(pgn=pgn, source=source, values=values, received_at=at)


def test_a_fix_lapses_one_second_after_the_last_frame() -> None:
    r = [reading(129025, {"lat": 1.0, "lon": 2.0}, at=100.0)]
    assert current_fix(r, 100.9)[0].lat == 1.0
    assert current_fix(r, 101.1)[0].lat is None          # RAPID_MIN_S floor (R2)
    assert current_fix(r, 99.0)[0].lat is None           # a reading from the future is not fresh


def test_the_lowest_fresh_source_wins() -> None:
    r = [reading(129025, {"lat": 1.0, "lon": 1.0}, at=100.0, source=40),
         reading(129025, {"lat": 2.0, "lon": 2.0}, at=100.0, source=7),
         reading(129025, {"lat": 3.0, "lon": 3.0}, at=90.0, source=3)]   # lower, but stale
    fix, sources = current_fix(r, 100.5)
    assert fix.lat == 2.0
    assert {(s.source, s.selected) for s in sources} == {(3, False), (7, True), (40, False)}


def test_a_true_heading_wins_over_a_lower_magnetic_only_source() -> None:
    """The boat bus (2026-11-10): source 2 is magnetic with no variation, 16 and 90 are true."""
    rad = math.radians
    mag_only = reading(127250, {"heading": rad(100), "deviation": None, "variation": None,
                                "reference": "magnetic"}, at=100.0, source=2)
    true16 = reading(127250, {"heading": rad(95), "reference": "true"}, at=100.0, source=16)
    true90 = reading(127250, {"heading": rad(96), "reference": "true"}, at=100.0, source=90)
    fix, sources = current_fix([true90, mag_only, true16], 100.2)
    assert fix.heading_true_deg == pytest.approx(95.0) and fix.heading_mag_deg is None
    assert {(s.source, s.selected) for s in sources} == {(2, False), (16, True), (90, False)}
    assert "$IIHDT,095.0,T*" in nmea0183.datagram(fix).decode()
    # A stale true source doesn't count: back to the lowest fresh one, magnetic only, sent as HDT (A11).
    stale16 = reading(127250, {"heading": rad(95), "reference": "true"}, at=90.0, source=16)
    fix, _ = current_fix([mag_only, stale16], 100.2)
    assert fix.heading_true_deg is None and fix.heading_mag_deg == pytest.approx(100.0)
    text = nmea0183.datagram(fix).decode()
    assert "$IIHDT,100.0,T*" in text and "HDG" not in text        # magnetic labelled true (A11)


def test_a_magnetic_only_heading_is_sent_as_hdt() -> None:
    """ADR-0010 A11 (the operator's ruling, replaces A9's HDG): with no true heading, the magnetic
    heading (deviation applied) goes out as HDT. A true heading still wins, and NavFix keeps them apart."""
    assert nmea0183.hdt(interfaces.NavFix(heading_mag_deg=359.97)) \
        == f"$IIHDT,000.0,T*{nmea0183.checksum('IIHDT,000.0,T')}\r\n"
    assert nmea0183.hdt(interfaces.NavFix(heading_true_deg=5.0, heading_mag_deg=6.0)).startswith("$IIHDT,005.0,T*")
    assert nmea0183.hdt(interfaces.NavFix()) is None
    assert not hasattr(nmea0183, "hdg")                                # never HDG any more
    rad = math.radians
    mag = reading(127250, {"heading": rad(100), "deviation": rad(-2), "variation": None,
                           "reference": "magnetic"}, at=100.0, source=2)
    fix, _ = current_fix([mag], 100.2)
    assert fix.heading_true_deg is None and fix.heading_mag_deg == pytest.approx(98.0)
    lines = [ln for ln in nmea0183.datagram(fix).decode().split("\r\n") if ln]
    assert [ln[1:6] for ln in lines] == ["IIGGA", "IIHDT", "IIVTG"]
    assert lines[1].startswith("$IIHDT,098.0,T*")
    # With its own variation the same compass gives a real true heading, and that is what's sent.
    mag.values["variation"] = rad(3)
    fix, _ = current_fix([mag], 100.2)
    assert "$IIHDT,101.0,T*" in nmea0183.datagram(fix).decode()
    # A stale heading still sends no heading at all (fail-safe unchanged).
    fix, _ = current_fix([mag], 200.0)
    assert "HDT" not in nmea0183.datagram(fix).decode()


def test_magnetic_becomes_true_only_with_a_fresh_variation() -> None:
    rad = math.radians
    mag = reading(127250, {"heading": rad(100), "deviation": rad(2), "variation": rad(-5),
                           "reference": "magnetic"}, at=100.0)
    fix, _ = current_fix([mag, reading(129026, {"reference": "magnetic", "cog": rad(90), "sog": 5.0}, 100.0)], 100.2)
    assert fix.heading_mag_deg == pytest.approx(102.0)
    assert fix.heading_true_deg == pytest.approx(97.0)
    assert fix.cog_true_deg == pytest.approx(85.0)
    assert fix.sog_kn == pytest.approx(9.72, abs=0.01)
    no_var = reading(127250, {"heading": rad(100), "deviation": None, "variation": None,
                              "reference": "magnetic"}, at=100.0)
    fix, _ = current_fix([no_var, reading(129026, {"reference": "magnetic", "cog": rad(90), "sog": 5.0}, 100.0)], 100.2)
    assert fix.heading_true_deg is None and fix.heading_mag_deg == pytest.approx(100.0)
    assert fix.cog_true_deg is None and fix.sog_kn is not None


# -- the destination rule ---------------------------------------------------------------------

def hosts(*addresses: str) -> interfaces.SiteHosts:
    return interfaces.SiteHosts.stamped(
        interfaces.__version__, scanned_at=1.0, networks=[NET], self_addresses=[SELF],
        hosts=[interfaces.SiteHost(address=a, mac="02:00:00:00:00:50") for a in addresses],
        origin="site-survey/scanner")


@pytest.mark.parametrize("address, port, why", [
    (PLOTTER, 2947, None),
    (None, 2947, "no address"),
    ("plotter.lan", 2947, "not an IPv4"),
    (PLOTTER, 0, "out of range"),
    ("100.101.102.103", 2947, "tailnet"),
    ("224.0.0.1", 2947, "single host"),
    ("255.255.255.255", 2947, "single host"),
    (SELF, 2947, "this node"),
    ("10.20.31.5", 2947, "not on a scanned network"),
    ("10.20.30.255", 2947, "broadcast"),
    ("10.20.30.77", 2947, "did not answer"),
])
def test_destination_problem(address, port, why) -> None:
    problem = destination_problem(address, port, hosts(PLOTTER, "10.20.30.255"))
    assert (problem is None) if why is None else (why in problem)


def test_no_scan_means_no_destination() -> None:
    assert "scan" in destination_problem(PLOTTER, 2947, None)


# -- rung 8: nothing is ever sent on the NMEA 2000 bus ---------------------------------------------

def test_the_can_seam_and_adapter_have_no_way_to_send() -> None:
    assert not any(hasattr(NavSource, m) for m in ("send", "write", "transmit"))
    assert not any(hasattr(SocketCanSource, m) for m in ("send", "write", "transmit"))
    tree = ast.parse(inspect.getsource(socketcan_source))
    calls = {n.func.attr for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not calls & {"send", "sendto", "sendmsg", "sendall", "write"}


def test_listen_only_is_read_from_ip_details() -> None:
    def link(modes):
        return ('[{"ifname":"n2k0","linkinfo":{"info_kind":"can","info_data":{"ctrlmode":%s,'
                '"state":"ERROR-ACTIVE"}}}]' % modes)
    assert listen_only(link('["LISTEN-ONLY"]')) is True
    assert listen_only(link('["3-SAMPLES"]')) is False
    assert listen_only('[{"ifname":"eth0","linkinfo":{"info_kind":"veth"}}]') is None
    assert listen_only("not json") is None


def test_a_link_in_normal_mode_is_read(tmp_path, monkeypatch) -> None:
    # ADR-0010 A3: an adapter without listen-only is read in normal mode.
    (tmp_path / "n2k0").mkdir()
    (tmp_path / "n2k0" / "operstate").write_text("up\n")
    out = '[{"ifname":"n2k0","linkinfo":{"info_kind":"can","info_data":{"ctrlmode":[]}}}]'
    monkeypatch.setattr("subprocess.run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    assert SocketCanSource("n2k0", sysfs=str(tmp_path))._inspect().state == "up"


def test_the_adapter_reports_a_missing_adapter(tmp_path) -> None:
    report = SocketCanSource("n2k0", sysfs=str(tmp_path)).check_link()
    assert report.state == "no-adapter" and "kvaser_usb" in report.detail


# -- the whole path, over the real bus ------------------------------------------------------------

def make():
    clock, source, sink = Clock(), FakeSource(), FakeSink()
    overlay = FakeOverlay(OverlaySnapshot(hostname="cn-01", connected=True, addresses=["100.64.0.7"]))
    node = main.compose(Bus(), overlay_source=overlay, clock=clock, dashboard_port=0,
                        nav_source=source, nav_sink=sink)
    reader, sender = node.nav
    return node, clock, source, sink, reader, sender


def record(bus: Bus, topic: str) -> list[dict]:
    seen: list[dict] = []
    bus.subscribe(topic, lambda _t, p: seen.append(p))
    return seen


def ask(node, operation: str, address: str | None = PLOTTER, port: int = 2947) -> tuple[bool, str]:
    cmd = interfaces.NavDestination.stamped(interfaces.__version__, request_id="r1", requested_by="alice",
                                            door="tailnet", operation=operation, address=address, port=port)
    return main.invoke(node, interfaces.NAV_DESTINATION, cmd.model_dump(), "nav-relay:sender")


def feed(reader: Reader, source: FakeSource, frames: list[tuple[int, bytes]]) -> None:
    source.frames.extend(frames)
    for _ in range(len(frames) + 1):
        reader.step()


def test_nothing_is_sent_until_an_operator_picks_a_scanned_host() -> None:
    node, clock, source, sink, reader, sender = make()
    results = record(node.bus, interfaces.NAV_DESTINATION_RESULT)
    feed(reader, source, [(can_id(129025, 10), position(1.5, 2.5))])
    sender.step()
    assert sink.sent == []                                        # rung 3: nobody picked

    ask(node, "send")
    assert results[-1]["ok"] is False and "scan" in results[-1]["message"]
    node.bus.publish(interfaces.SITE_HOSTS, hosts(PLOTTER).model_dump())
    ask(node, "send", address="10.20.30.99")
    assert results[-1]["ok"] is False and "did not answer" in results[-1]["message"]
    ask(node, "send")
    assert results[-1]["ok"] is True
    sender.step()
    (address, port, payload), = sink.sent
    assert (address, port) == (PLOTTER, 2947)
    assert payload.decode().startswith("$IIGGA,,0130.0000,N,00230.0000,E,2,28,0.61,")


def test_a_stale_position_is_sent_as_no_fix() -> None:
    node, clock, source, sink, reader, sender = make()
    node.bus.publish(interfaces.SITE_HOSTS, hosts(PLOTTER).model_dump())
    ask(node, "send")
    feed(reader, source, [(can_id(129025, 10), position(1.5, 2.5)),
                          (can_id(127250, 10), vessel_heading(45.0))])
    clock.t += 1.5
    sender.step()
    text = sink.sent[-1][2].decode()
    assert text.startswith("$IIGGA,,,,,,0,") and "$IIVTG,,T,,M,,N,,K,N*" in text and "HDT" not in text


def peers(*entries: tuple[str, str], period_s: float = 10.0) -> interfaces.TailnetPeers:
    return interfaces.TailnetPeers.stamped(
        interfaces.__version__, observed_at=1.0, period_s=period_s,
        peers=[interfaces.TailnetPeer(node_name=name, addresses=[addr, "fd7a:115c:a1e0::1"])
               for name, addr in entries])


TABLET = "100.101.102.103"


@pytest.mark.parametrize("address, table, why", [
    (TABLET, None, "no fresh tailnet peer table"),
    (TABLET, peers(("tablet", TABLET)), None),
    ("100.101.102.104", peers(("tablet", TABLET)), "not a current tailnet peer"),
    (TABLET, peers(("tablet", TABLET), ("impostor", TABLET)), "not a current tailnet peer"),
])
def test_a_tailnet_destination_must_be_one_current_peer(address, table, why) -> None:
    problem = destination_problem(address, 2947, None, table)
    assert problem is None if why is None else why in problem


def test_sending_to_a_tailnet_peer_needs_no_scan() -> None:
    node, clock, source, sink, reader, sender = make()
    results = record(node.bus, interfaces.NAV_DESTINATION_RESULT)
    node.bus.publish(interfaces.TAILNET_PEERS, peers(("tablet.tail1234.ts.net", TABLET)).model_dump())
    ask(node, "send", address=TABLET)
    assert results[-1]["ok"] is True and "tablet.tail1234.ts.net" in results[-1]["message"]
    feed(reader, source, [(can_id(129025, 10), position(1.5, 2.5))])
    sender.step()
    (address, port, payload), = sink.sent
    assert (address, port) == (TABLET, 2947) and payload.decode().startswith("$IIGGA,")
    statuses = record(node.bus, interfaces.NAV_STATUS)
    main.tick(node)
    dest, = interfaces.NavStatus.model_validate(statuses[-1]).destinations
    assert dest.address == TABLET and dest.mac is None


def test_a_stale_peer_table_admits_no_tailnet_destination() -> None:
    node, clock, source, sink, reader, sender = make()
    results = record(node.bus, interfaces.NAV_DESTINATION_RESULT)
    node.bus.publish(interfaces.TAILNET_PEERS, peers(("tablet", TABLET), period_s=2.0).model_dump())
    clock.t += 60.0
    ask(node, "send", address=TABLET)
    assert results[-1]["ok"] is False and "no fresh tailnet peer table" in results[-1]["message"]


def test_stop_and_the_destination_limit() -> None:
    node, clock, source, sink, reader, sender = make()
    results = record(node.bus, interfaces.NAV_DESTINATION_RESULT)
    many = [f"10.20.30.{50 + i}" for i in range(MAX_DESTINATIONS + 1)]
    node.bus.publish(interfaces.SITE_HOSTS, hosts(*many).model_dump())
    for a in many:
        ask(node, "send", address=a)
    assert results[-1]["ok"] is False and "stop one first" in results[-1]["message"]
    ask(node, "send", address=many[0])
    assert "already sending" in results[-1]["message"]
    ask(node, "stop", address=many[0])
    sender.step()
    assert len(sink.sent) == MAX_DESTINATIONS - 1 and many[0] not in {a for a, _, _ in sink.sent}
    ask(node, "stop", address=None)
    sink.sent.clear()
    sender.step()
    assert sink.sent == []


def test_status_reports_link_fix_sources_and_send_errors() -> None:
    node, clock, source, sink, reader, sender = make()
    statuses = record(node.bus, interfaces.NAV_STATUS)
    node.bus.publish(interfaces.SITE_HOSTS, hosts(PLOTTER).model_dump())
    ask(node, "send")
    feed(reader, source, [(can_id(129025, 10), position(1.5, 2.5)),
                          (can_id(129025, 20), position(9.0, 9.0))])
    sink.fail = OSError(113, "No route to host")
    sender.step()
    main.tick(node)
    status = interfaces.NavStatus.model_validate(statuses[-1])
    assert status.link == "up" and status.fix.lat == 1.5
    assert [(s.source, s.selected) for s in status.sources] == [(10, True), (20, False)]
    dest, = status.destinations
    assert dest.sent == 0 and dest.last_error == "No route to host" and dest.mac == "02:00:00:00:00:50"
    assert status.period_s == main.TICK_PERIOD_S


def test_a_link_that_is_not_listen_only_is_never_read() -> None:
    node, clock, source, sink, reader, sender = make()
    source.report = LinkReport("not-listen-only", "n2k0 is not listen-only")
    source.frames.append((can_id(129025, 10), position(1.5, 2.5)))
    reader.step()
    assert source.frames and reader._state.readings() == []


def test_the_dashboard_shows_the_feed_and_offers_scanned_hosts() -> None:
    node, clock, source, sink, reader, sender = make()
    node.bus.publish(interfaces.SITE_HOSTS, hosts(PLOTTER).model_dump())
    feed(reader, source, [(can_id(129025, 10), position(1.5, 2.5))])
    main.tick(node)
    from modules.dashboard.features.overview_page import OverviewPage
    snap = node.dashboard._state.snapshot()
    html = OverviewPage().render({**snap, "viewer": {"csrf": "t"}})
    assert "Nav feed" in html and "1.50000°N" in html
    assert f'<option value="{PLOTTER}">' in html and f'<option value="{SELF}"' not in html
    assert 'action="/actions/nav/send"' in html and "data-hold" in html


def test_the_send_picker_offers_tailnet_peers_without_a_scan() -> None:
    from modules.dashboard.features.overview_page import OverviewPage
    node, clock, source, sink, reader, sender = make()
    main.tick(node)
    snap = node.dashboard._state.snapshot()
    view = {**snap, "viewer": {"csrf": "t"}, "tailnet_hosts": {TABLET: {"node_name": "tablet.ts.net"}}}
    html = OverviewPage().render(view)
    assert '<optgroup label="Tailnet peers">' in html and "Site hosts" not in html
    assert f'<option value="{TABLET}">{TABLET} · tablet.ts.net</option>' in html
    node.bus.publish(interfaces.SITE_HOSTS, hosts(PLOTTER).model_dump())
    html = OverviewPage().render({**node.dashboard._state.snapshot(), "viewer": {"csrf": "t"},
                                  "tailnet_hosts": {TABLET: {"node_name": "<b>x</b>"}}})
    assert html.index("Site hosts (last scan)") < html.index("Tailnet peers")
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html
    html = OverviewPage().render({**snap, "viewer": {"csrf": "t"}})
    assert "Nothing to send to yet" in html


# -- the destination record (ADR-0010 A7) ---------------------------------------------------------

def boot(root):
    """A node with a site state directory, as at power-up: same root, fresh process."""
    clock, source, sink = Clock(), FakeSource(), FakeSink()
    overlay = FakeOverlay(OverlaySnapshot(hostname="cn-01", connected=True, addresses=["100.64.0.7"]))
    node = main.compose(Bus(), overlay_source=overlay, clock=clock, dashboard_port=0,
                        config_root=str(root), nav_source=source, nav_sink=sink)
    reader, sender = node.nav
    return node, clock, sink, sender


def test_a_tailnet_destination_resumes_after_a_restart_once_the_same_peer_shows(tmp_path) -> None:
    node, _, _, _ = boot(tmp_path)
    node.bus.publish(interfaces.TAILNET_PEERS, peers(("tablet", TABLET)).model_dump())
    assert ask(node, "send", address=TABLET)[0]
    assert (tmp_path / "site" / "nav-relay.destinations.json").is_file()

    node, _, sink, sender = boot(tmp_path)                       # power cycle
    sender.step()
    assert sink.sent == []                                       # nothing until it checks again
    node.bus.publish(interfaces.TAILNET_PEERS, peers(("someone-else", TABLET)).model_dump())
    sender.step()
    assert sink.sent == []                                       # same address, different device
    node.bus.publish(interfaces.TAILNET_PEERS, peers(("tablet", TABLET)).model_dump())
    sender.step()
    (address, port, _), = sink.sent
    assert (address, port) == (TABLET, 2947)


def test_a_site_destination_resumes_only_with_the_same_mac_in_a_scan(tmp_path) -> None:
    node, _, _, _ = boot(tmp_path)
    node.bus.publish(interfaces.SITE_HOSTS, hosts(PLOTTER).model_dump())
    assert ask(node, "send")[0]

    node, _, sink, sender = boot(tmp_path)
    other = hosts(PLOTTER)
    other.hosts[0].mac = "02:00:00:00:00:99"
    node.bus.publish(interfaces.SITE_HOSTS, other.model_dump())
    sender.step()
    assert sink.sent == []
    node.bus.publish(interfaces.SITE_HOSTS, hosts(PLOTTER).model_dump())
    sender.step()
    assert [s[:2] for s in sink.sent] == [(PLOTTER, 2947)]


def test_stop_forgets_even_a_destination_still_waiting(tmp_path) -> None:
    node, _, _, _ = boot(tmp_path)
    node.bus.publish(interfaces.TAILNET_PEERS, peers(("tablet", TABLET)).model_dump())
    ask(node, "send", address=TABLET)
    node, _, sink, sender = boot(tmp_path)
    assert ask(node, "stop", address=None)[0]                    # stop all, before it resumed
    assert not (tmp_path / "site" / "nav-relay.destinations.json").exists()
    node, _, sink, sender = boot(tmp_path)
    node.bus.publish(interfaces.TAILNET_PEERS, peers(("tablet", TABLET)).model_dump())
    sender.step()
    assert sink.sent == []


def test_a_malformed_record_resumes_nothing(tmp_path) -> None:
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "nav-relay.destinations.json").write_text("{not json")
    node, _, sink, sender = boot(tmp_path)
    node.bus.publish(interfaces.TAILNET_PEERS, peers(("tablet", TABLET)).model_dump())
    sender.step()
    assert sink.sent == []


# -- the send rate (ADR-0010 A8) -------------------------------------------------------------------

class FakeConfig:
    def __init__(self, value: object) -> None:
        self.value = value

    def get(self, name: str) -> object:
        assert name == "send_rate_hz"
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


@pytest.mark.parametrize("value, period", [
    (5, 0.2), (1, 1.0), (10, 0.1),
    (0, 0.2), (11, 0.2), (True, 0.2), ("5", 0.2), (None, 0.2), (KeyError("gone"), 0.2),
])
def test_the_send_period_comes_from_the_rate_and_fails_toward_the_default(value, period) -> None:
    assert nav_relay_if.send_period_s(FakeConfig(value)) == pytest.approx(period)


def test_no_registry_means_the_default_rate() -> None:
    assert nav_relay_if.send_period_s(None) == pytest.approx(1 / nav_relay_if.DEFAULT_SEND_RATE_HZ)


def test_the_operator_sets_the_rate_and_the_sender_follows_without_a_restart(tmp_path) -> None:
    node, _, _, sender = boot(tmp_path)
    assert sender.period_s() == pytest.approx(0.2)
    surface = node.config.operator_surface()
    assert surface.set("nav-relay.send_rate_hz", "10", "alice").ok
    assert sender.period_s() == pytest.approx(0.1)
    assert not surface.set("nav-relay.send_rate_hz", "50", "alice").ok      # out of bounds
    assert sender.period_s() == pytest.approx(0.1)
    node, _, _, sender = boot(tmp_path)                                      # node-scoped: kept
    assert sender.period_s() == pytest.approx(0.1)
