"""The config registry as the dashboard sees it (ADR-0004 §3).

`ConfigSurface` is the seam: the composition root hands core an object satisfying it (the
registry's operator surface), and the dashboard never imports the registry. Every write
through it is an `Action` behind `authorize()`; the surface itself checks values, never
callers.

A secret's state carries no value (None) and reads only as set/unset (§8.9).
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from interfaces import ConfigField

#: Where the config actions answer: POST CONFIG_ACTIONS/<module>/<name>[/clear].
CONFIG_ACTIONS = "/actions/config"


@runtime_checkable
class ConfigFieldState(Protocol):
    field: ConfigField
    #: The current value (the default when unset). Always None for a secret.
    value: object
    is_set: bool


@runtime_checkable
class ConfigWriteResult(Protocol):
    ok: bool
    #: For people; never contains a secret.
    message: str


@runtime_checkable
class ConfigSurface(Protocol):
    def fields(self) -> list[ConfigField]: ...

    def state(self, key: str) -> ConfigFieldState: ...

    def set(self, key: str, text: str, who: str) -> ConfigWriteResult: ...

    def clear(self, key: str, who: str) -> ConfigWriteResult: ...


def config_key(field: ConfigField) -> str:
    return f"{field.module}.{field.name}"


def set_path(field: ConfigField) -> str:
    return f"{CONFIG_ACTIONS}/{field.module}/{field.name}"


def clear_path(field: ConfigField) -> str:
    return f"{set_path(field)}/clear"


def config_rows(surface: ConfigSurface) -> list[dict]:
    """Every field and its state, as plain data for a View's snapshot. Secrets carry no value."""
    rows = []
    for field in surface.fields():
        state = surface.state(config_key(field))
        rows.append({"field": field.model_dump(), "key": config_key(field),
                     "value": None if field.secret else state.value, "is_set": state.is_set,
                     "set_path": set_path(field), "clear_path": clear_path(field)})
    return rows


@runtime_checkable
class Invoker(Protocol):
    """Publishes a command for an active invoker, refusing in-band when nobody can act on it
    (§5). `requires` is "module:feature". Satisfied by `main.invoke`; injected by main.py."""

    def __call__(self, topic: str, payload: dict, requires: str) -> tuple[bool, str]: ...


#: Restart the commissioning-node service (service-restart): its POST path and warning.
RESTART_PATH = "/actions/node/restart"
RESTART_WARNING = ("Restarts the commissioning-node service: the dashboard is away for about "
                   "10 s and runs the code checked out now. tailscaled, MediaMTX and the "
                   "streams keep running.")

#: The capability a tailnet apply needs (§5): advertised only once the writer is enabled.
TAILNET_WRITER = "tailnet-gateway:tailnet-writer"

#: Tailnet operations (ADR-0005): operation -> (POST path, may-disturb warning). The warnings
#: are what the confirm checkbox says and what the action manifest will publish (§5).
TAILNET_OPERATIONS = {
    "join": ("/actions/tailnet/join",
             "Joins the site tailnet with the saved auth key and advertises the saved routes. "
             "The key is kept for rejoining, so it must be reusable and ephemeral."),
    "rename": ("/actions/tailnet/rename",
               "Changes this node's tailnet name; links using the old name stop working."),
    "routes": ("/actions/tailnet/routes",
               "Changes the site networks this node offers the tailnet; tailnet users lose "
               "access to any network it stops advertising."),
    "routes-off": ("/actions/tailnet/routes-off",
                   "Stops offering the site networks to the tailnet; tailnet users lose access "
                   "to them. The saved routes are kept."),
    "leave": ("/actions/tailnet/leave",
              "Disconnects this node from the tailnet. Tailnet sessions to it end; recovery is "
              "the LAN fallback on :8443."),
}

#: The capability an update check needs (§5, ADR-0009), and its POST path. Checking only reads
#: GitHub, so it disturbs nothing and needs no confirm.
NODE_UPDATE_CHECKER = "node-updater:update-check"
UPDATE_CHECK_PATH = "/actions/node/update-check"
#: The capability a confirmed update needs (§5, ADR-0009 D3): off until main enables it.
NODE_UPDATER_APPLY = "node-updater:update-apply"
#: Node operations (ADR-0009 D5), as `TAILNET_OPERATIONS`: operation -> (POST path, warning).
NODE_OPERATIONS = {
    "update": ("/actions/node/update",
               "Installs it as root from the release checkout and restarts the daemon (the "
               "dashboard drops for a few seconds), MediaMTX (camera streams drop) and, if a "
               "pin changes, tailscaled (the tailnet drops). Rolls back if the doctor fails."),
}

#: The capability a site scan needs (§5, ADR-0007).
SITE_SCANNER = "site-survey:scanner"

#: Site operations (ADR-0007 D6): operation -> (POST path, may-disturb warning), as
#: `TAILNET_OPERATIONS`. The warning names the probed ports (site-survey's `PORTS`): a change
#: there changes what the operator confirms, so it changes here too.
SITE_OPERATIONS = {
    "scan": ("/actions/site/scan",
             "Probes every address on the site network (ports 80, 443, 554). Some site "
             "security tools report scans; check with site IT first."),
}

#: The capability sending nav data needs (§5, ADR-0010).
NAV_SENDER = "nav-relay:sender"

#: Nav relay operations (ADR-0010 D7): operation -> (POST path, may-disturb warning or None).
#: Send carries the operator's pick (address, port); nav-relay re-checks it against the scan.
#: Stop needs no confirm: it only stops what the node itself sends.
NAV_OPERATIONS = {
    "send": ("/actions/nav/send",
             "Sends this vessel's position, speed, course and heading to the chosen host as "
             "NMEA 0183 over UDP. When the bus gives no true heading, the magnetic heading is sent "
             "as true (HDT), off by the local variation. "
             "It goes out at the nav send rate set on /config (5 a second by default). "
             "To a site host it goes unencrypted, and anyone on the site LAN can read it; to a tailnet peer it stays inside the tailnet. "
             "It resumes after a restart once the same device is seen again, until you stop it. "
             "Check the device expects it before you send."),
    "stop": ("/actions/nav/stop", None),
}
