"""nav-relay's config: the field it declares, and the seam it reads it through (ADR-0004).

The send rate is node-scoped. It is matched to the operator's receiving system, which travels
with the operator from site to site, so teardown keeps it (ADR-0010 A8). A wrong value can
only be another rate inside the bounds.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from interfaces import ConfigField

from . import MODULE

#: The default send rate and its bounds, Hz. PROVISIONAL (§8.11, `tools/ledgers/nav-relay/`).
#: 10 Hz is the input rate of position and heading (129025, 127250); faster only repeats them.
DEFAULT_SEND_RATE_HZ = 5
MIN_SEND_RATE_HZ, MAX_SEND_RATE_HZ = 1, 10

SEND_RATE_HZ = ConfigField(
    module=MODULE, name="send_rate_hz", kind="int", scope="node", default=DEFAULT_SEND_RATE_HZ,
    minimum=MIN_SEND_RATE_HZ, maximum=MAX_SEND_RATE_HZ,
    label="Nav send rate (Hz)",
    help="How many times a second nav data goes to each destination (1 to 10). Position and "
         "heading arrive about 10 times a second; course and speed about 4.",
    may_disturb="Changes how often every current nav destination receives data, from the next "
                "send. Check the receiving device can take the new rate.")

#: Every field this module declares (ADR-0004 §4).
CONFIG_FIELDS = [SEND_RATE_HZ]


@runtime_checkable
class ConfigView(Protocol):
    """Read access to this module's own fields."""

    def get(self, name: str) -> object: ...


def send_period_s(config: ConfigView | None) -> float:
    """THE send period, seconds: from the configured rate, or the default when there is no
    registry, or the value can't be read or is out of bounds (fails toward the default)."""
    hz: object = DEFAULT_SEND_RATE_HZ
    if config is not None:
        try:
            hz = config.get(SEND_RATE_HZ.name)
        except Exception:  # noqa: BLE001 — a config fault never stops the feed
            hz = DEFAULT_SEND_RATE_HZ
    if isinstance(hz, bool) or not isinstance(hz, int) or not MIN_SEND_RATE_HZ <= hz <= MAX_SEND_RATE_HZ:
        hz = DEFAULT_SEND_RATE_HZ
    return 1.0 / hz
