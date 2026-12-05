"""Registration source for the gate-signal relay (draft section 3).

Coordinator ruling 2026-12-06 (B2): split ownership. The receiver
owns this registration-source interface - incident creation asks it
for (author, target_chat) - and the fleet-local implementation is
bridge-side: momo's bridge supplies it from local config under her
G1.3 hardening (immutable target + conversation UUID binding). The
fleet roster therefore stays out of this generic code: this module
defines the interface, a null implementation, and generic adapters
(a mapping, a callable, and a local JSON file whose contents are
supplied locally and never committed).

An unknown author stays None: the incident is recorded but
undeliverable, never silently dropped (the engine skips sending
for it and keeps escalating internally).
"""

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("gate-signal.registration")


class RegistrationSource:
    """Interface: lookup(repo_id, pr) -> (author, target_chat).

    Either value may be None when the PR is not registered."""

    def lookup(self, repo_id, pr):
        raise NotImplementedError


class NullRegistrationSource(RegistrationSource):
    """Default when no local registration is configured: every PR
    is unregistered, so every incident is recorded but
    undeliverable."""

    def lookup(self, repo_id, pr):
        return None, None


class MappingRegistrationSource(RegistrationSource):
    """Adapter over a mapping {(repo_id, pr): {"author": ..,
    "target_chat": ..}} or a callable (repo_id, pr) -> dict/None."""

    def __init__(self, source):
        self.source = source

    def lookup(self, repo_id, pr):
        if callable(self.source):
            found = self.source(repo_id, pr)
        else:
            found = self.source.get((repo_id, pr))
        if not found:
            return None, None
        return found.get("author"), found.get("target_chat")


class JsonFileRegistrationSource(RegistrationSource):
    """Registration map from a local JSON file (never in git):
    {"<repo_id>:<pr>": {"author": ..., "target_chat": ...}}.
    Re-read when the file's mtime changes, so the bridge can update
    registrations without restarting the relay."""

    def __init__(self, path):
        self.path = Path(path)
        self._mtime = None
        self._map = {}

    def _load(self):
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return
        if mtime == self._mtime:
            return
        self._mtime = mtime
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.error("cannot read registration file %s", self.path)
            return
        if isinstance(data, dict):
            self._map = data
        else:
            log.error("registration file %s is not a JSON object",
                      self.path)

    def lookup(self, repo_id, pr):
        self._load()
        found = self._map.get("%s:%s" % (repo_id, pr))
        if not found:
            return None, None
        return found.get("author"), found.get("target_chat")


def default_registration():
    """The production registration source: the local JSON file
    named by GATE_SIGNAL_REGISTRATION_FILE when set, else the null
    implementation (loudly - incidents will be recorded but
    undeliverable)."""
    path = os.environ.get("GATE_SIGNAL_REGISTRATION_FILE")
    if path:
        return JsonFileRegistrationSource(path)
    log.warning("no GATE_SIGNAL_REGISTRATION_FILE configured; using"
                " the null registration source - incidents will be"
                " recorded but undeliverable")
    return NullRegistrationSource()
