"""NMEA 0183 wire format — the sentences sent to a destination (ADR-0010 D3, A4, A10, A11, A12). Pure.

A vendor wire format, so it lives in core (rule 16). What is fresh enough to send is decided
by `interface.current_fix`. This only spells out the result, in the shape of the operator's
known-good feed (ADR-0010 A4: the string builders of their `collab2.py` mothership script), in
the spelling of the receiver's capture (A10: talker `II`, angles `ddd.d`, speed in knots to 0.01):

- `$IIGGA` always: quality 2 with the position and the feed's fixed satellite, HDOP and
  altitude fields, or quality 0 with all of those empty when the position isn't fresh (an
  explicit "no fix", never the last position).
- `$IIHDT` when a heading is known: the true heading (true, or magnetic + a fresh variation),
  else the magnetic heading with deviation applied, labelled T anyway (A11, the operator's
  ruling: off by the local variation; replaces A9's HDG).
- `$IIVTG` always: course true, course magnetic when a variation is known (A12), and speed, mode D; each empty when stale (mode N when both are).
- `$IIZDA` when the UTC time is fresh: time, date, zone 00,00.

Sent in that order. Each sentence is at most 82 characters including CRLF, with its checksum.
"""
from __future__ import annotations

import time

from interfaces import NavFix

MAX_LEN = 82

#: Talker ID on every sentence, as in the operator's reference capture (A10), which replaced
#: `collab2.py`'s GP/HC.
TALKER = "II"

#: GGA's satellites, HDOP, altitude and geoid separation. Not among the PGNs read (D2), so
#: these are fixed placeholders copied from the operator's known-good feed (A4), sent only with
#: a fresh position. They are not measurements.
GGA_QUALITY = "2"
GGA_PLACEHOLDERS = "28,0.61,-24.72,M,-33.13,M"


def checksum(body: str) -> str:
    c = 0
    for ch in body.encode("ascii"):
        c ^= ch
    return f"{c:02X}"


def _sentence(body: str) -> str:
    s = f"${body}*{checksum(body)}\r\n"
    if len(s) > MAX_LEN:
        raise ValueError(f"NMEA 0183 sentence over {MAX_LEN} characters: {s!r}")
    return s


def _dm(v: float, width: int) -> str:
    """Degrees and minutes to 1e-4 minute, rounded once, so 59.99999' carries into the
    degree instead of printing as 60.0000."""
    ticks = round(abs(v) * 600000)            # 1e-4 minute per tick
    d, rest = divmod(ticks, 600000)
    return f"{d:0{width}d}{rest // 10000:02d}.{rest % 10000:04d}"


def _lat(v: float) -> tuple[str, str]:
    return _dm(v, 2), "N" if v >= 0 else "S"


def _lon(v: float) -> tuple[str, str]:
    return _dm(v, 3), "E" if v >= 0 else "W"


def _angle(v: float | None) -> str:
    """A bearing to 0.1°, in [0, 360), three digits before the point (A10): 95 is 095.0, and
    359.96 rounds to 000.0, never 360.0."""
    return "" if v is None else f"{round(v, 1) % 360.0:05.1f}"


def _num(v: float | None, places: int = 1) -> str:
    return "" if v is None else f"{v:.{places}f}"


def _tenths(utc: float) -> tuple[time.struct_time, int]:
    """UTC rounded once to 0.1 s (so .3 never prints as .2), as whole-second time + tenths."""
    secs, tenth = divmod(round(utc * 10), 10)
    return time.gmtime(secs), tenth


def _hhmmss(utc: float | None) -> str:
    if utc is None:
        return ""
    t, tenth = _tenths(utc)
    return time.strftime("%H%M%S", t) + f".{tenth}"


def gga(fix: NavFix) -> str:
    if fix.lat is None or fix.lon is None:
        return _sentence(f"{TALKER}GGA,{_hhmmss(fix.utc)},,,,,0,,,,,,,,")
    lat, ns = _lat(fix.lat)
    lon, ew = _lon(fix.lon)
    return _sentence(f"{TALKER}GGA,{_hhmmss(fix.utc)},{lat},{ns},{lon},{ew},"
                     f"{GGA_QUALITY},{GGA_PLACEHOLDERS},,")


def hdt_heading(fix: NavFix) -> float | None:
    """The heading HDT carries: the true heading, else the magnetic one (A11). A magnetic value
    here is NOT true: it is off by the local variation, which the bus didn't give. The operator
    ruled that the receiver gets it as HDT anyway. `NavFix` still keeps the two apart."""
    return fix.heading_true_deg if fix.heading_true_deg is not None else fix.heading_mag_deg


def hdt(fix: NavFix) -> str | None:
    heading = hdt_heading(fix)
    if heading is None:
        return None
    return _sentence(f"{TALKER}HDT,{_angle(heading)},T")


def vtg(fix: NavFix) -> str:
    """Course true, course magnetic, and speed in knots and km/h, both to 0.01 (A10). The
    magnetic course is the true course minus the fresh variation (east positive) the heading
    source gave (A12), else empty. Mode N with every field empty when neither is fresh."""
    if fix.sog_kn is None and fix.cog_true_deg is None:
        return _sentence(f"{TALKER}VTG,,T,,M,,N,,K,N")
    kmh = None if fix.sog_kn is None else fix.sog_kn * 1.852
    cog_mag = (None if fix.cog_true_deg is None or fix.variation_deg is None
               else (fix.cog_true_deg - fix.variation_deg) % 360.0)
    return _sentence(f"{TALKER}VTG,{_angle(fix.cog_true_deg)},T,{_angle(cog_mag)},M,{_num(fix.sog_kn, 2)},N,"
                     f"{_num(kmh, 2)},K,D")


def zda(fix: NavFix) -> str | None:
    if fix.utc is None:
        return None
    t, _ = _tenths(fix.utc)
    return _sentence(f"{TALKER}ZDA,{_hhmmss(fix.utc)},{time.strftime('%d,%m,%Y', t)},00,00")


def datagram(fix: NavFix) -> bytes:
    """Everything for one send: GGA, HDT if any heading is known (A11), VTG, ZDA if the time is."""
    parts = [gga(fix), hdt(fix), vtg(fix), zda(fix)]
    return "".join(p for p in parts if p).encode("ascii")
