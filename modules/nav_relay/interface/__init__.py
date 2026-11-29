"""nav-relay inward interface — the contract between this module's core and features.

The ONLY package features may import from this module (spec §4).
"""
from .feature import Feature
from .nav import (ALLOWLIST, DEFAULT_PORT, INTERFACE, LINK_DOWN, LINK_NO_ADAPTER,
                  LINK_NOT_LISTEN_ONLY, LINK_UP, MAX_DESTINATIONS, MAX_SOURCES, NOMINAL_PERIOD_S,
                  OUTPUT_PERIOD_S, PGN_COG_SOG_RAPID, PGN_POSITION_RAPID, PGN_SYSTEM_TIME,
                  PGN_VESSEL_HEADING, Destination, DestinationRecord, DestinationTable, LinkReport,
                  NavSource, NavState, Reading, RecordedDestination, SentenceSink, current_fix,
                  destination_problem, resume_problem, tailnet_peer)

#: Module identity (kebab-case) for capability flags and logging. Lives here, not in core.
MODULE = "nav-relay"
#: Release version — bumps with features/implementation (§4 dual versioning).
VERSION = "0.13.0"
#: Inward contract version — bumps only when this interface/ package changes.
__version__ = "0.4.0"

from .config import (CONFIG_FIELDS, DEFAULT_SEND_RATE_HZ, MAX_SEND_RATE_HZ,  # noqa: E402
                     MIN_SEND_RATE_HZ, SEND_RATE_HZ, ConfigView, send_period_s)

__all__ = ["MODULE", "VERSION", "__version__", "Feature", "ALLOWLIST", "DEFAULT_PORT",
           "INTERFACE", "LINK_DOWN", "LINK_NO_ADAPTER", "LINK_NOT_LISTEN_ONLY", "LINK_UP",
           "MAX_DESTINATIONS", "MAX_SOURCES", "NOMINAL_PERIOD_S", "OUTPUT_PERIOD_S",
           "PGN_COG_SOG_RAPID", "PGN_POSITION_RAPID", "PGN_SYSTEM_TIME", "PGN_VESSEL_HEADING",
           "Destination", "DestinationRecord", "DestinationTable", "LinkReport", "NavSource",
           "NavState", "Reading", "RecordedDestination", "SentenceSink", "current_fix",
           "destination_problem", "resume_problem", "tailnet_peer", "CONFIG_FIELDS",
           "SEND_RATE_HZ", "DEFAULT_SEND_RATE_HZ", "MIN_SEND_RATE_HZ", "MAX_SEND_RATE_HZ",
           "ConfigView", "send_period_s"]
