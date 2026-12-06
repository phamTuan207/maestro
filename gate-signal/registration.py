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

Error semantics (coordinator ruling 2026-12-06, fix round 3):
- A misconfigured registration file fails LOUD: an error is
  logged on every load failure (including a missing file), both
  mains print a startup warning when the configured file is
  broken, and incidents resolve to undeliverable until it is
  fixed - never a silent degrade.
- One malformed entry loses only that PR's registration: entries
  are validated (an object with string-or-None author and
  target_chat) and a bad one is logged and dropped at load or
  lookup time; it never raises out of ingest and never loses the
  red itself - the incident is recorded, undeliverable.
- Registration re-resolves at delivery time (engine tick and ACK
  intake), so a late-appearing registration heals open incidents
  and a reassignment revokes the former author's ACK power. See
  receiver._registration / engine re-resolution.
- A blank (empty or whitespace-only) author or target_chat is
  None: an empty-string chat target is undeliverable (fix M5).
"""

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("gate-signal.registration")


def clean_entry(found, where="registration"):
    """Validate one registration entry and return its
    (author, target_chat) pair, with blank strings normalized to
    None (fix M5). Raises ValueError on a malformed entry (not an
    object, or a non-string author/target_chat); callers log and
    skip that entry only (ruling 2026-12-06)."""
    if not isinstance(found, dict):
        raise ValueError("%s entry is not an object: %r"
                         % (where, found))
    author = found.get("author")
    chat = found.get("target_chat")
    for name, value in (("author", author), ("target_chat", chat)):
        if value is not None and not isinstance(value, str):
            raise ValueError("%s %s is not a string: %r"
                             % (where, name, value))
    if author is not None and not author.strip():
        author = None
    if chat is not None and not chat.strip():
        chat = None
    return author, chat


def resolve(registration, repo_id, pr):
    """Resolve (author, target_chat) through any registration
    shape: a RegistrationSource, a callable, or a plain mapping.
    Unknown stays (None, None). A malformed raw result is logged
    and treated as unregistered (fix M3) - it never raises into
    ingest, tick or ACK intake. Used at incident creation AND at
    delivery time (fix M4 re-resolution)."""
    if registration is None:
        return None, None
    if hasattr(registration, "lookup"):
        return registration.lookup(repo_id, pr)
    if callable(registration):
        found = registration(repo_id, pr)
    else:
        found = registration.get((repo_id, pr))
    if not found:
        return None, None
    try:
        return clean_entry(
            found, "registration for %s:%s" % (repo_id, pr))
    except ValueError as exc:
        log.error("%s; treating the PR as unregistered", exc)
        return None, None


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
        try:
            return clean_entry(
                found, "registration for %s:%s" % (repo_id, pr))
        except ValueError as exc:
            log.error("%s; treating the PR as unregistered", exc)
            return None, None


class JsonFileRegistrationSource(RegistrationSource):
    """Registration map from a local JSON file (never in git):
    {"<repo_id>:<pr>": {"author": ..., "target_chat": ...}}.
    Re-read when the file's mtime changes, so the bridge can update
    registrations without restarting the relay. Entries are
    validated at load; a malformed one is logged and dropped, the
    rest of the map still applies (ruling 2026-12-06)."""

    def __init__(self, path):
        self.path = Path(path)
        self._mtime = None
        self._map = {}
        self._stat_failed = False

    def startup_problem(self):
        """One-shot check for the mains (ruling 2026-12-06): a
        problem string when the configured file is missing,
        unreadable, invalid JSON or not an object, else None. The
        mains print it loudly at startup; lookups keep failing
        loud (and undeliverable) until the file is fixed."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return ("registration file %s is missing or unreadable"
                    % self.path)
        try:
            data = json.loads(raw)
        except ValueError:
            return ("registration file %s is not valid JSON"
                    % self.path)
        if not isinstance(data, dict):
            return ("registration file %s is not a JSON object"
                    % self.path)
        return None

    def _load(self):
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            # Fix M2 (round 3): a missing file used to return
            # silently, so a misconfigured path degraded every
            # incident to undeliverable with no signal anywhere.
            if not self._stat_failed:
                self._stat_failed = True
                log.error(
                    "registration file %s is missing or unreadable;"
                    " registrations resolve to undeliverable until"
                    " it appears", self.path)
            return
        self._stat_failed = False
        if mtime == self._mtime:
            return
        self._mtime = mtime
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.error("cannot read registration file %s", self.path)
            return
        if not isinstance(data, dict):
            log.error("registration file %s is not a JSON object",
                      self.path)
            return
        cleaned = {}
        for key, entry in data.items():
            try:
                author, chat = clean_entry(
                    entry, "registration %s" % key)
            except ValueError as exc:
                # Fix M3 (round 3): one malformed entry loses only
                # its own PR's registration, never the whole map.
                log.error("dropping malformed entry in %s: %s",
                          self.path, exc)
                continue
            cleaned[key] = {"author": author, "target_chat": chat}
        self._map = cleaned

    def lookup(self, repo_id, pr):
        self._load()
        found = self._map.get("%s:%s" % (repo_id, pr))
        if not found:
            return None, None
        return found["author"], found["target_chat"]


def default_registration():
    """The production registration source: the local JSON file
    named by GATE_SIGNAL_REGISTRATION_FILE when set, else the null
    implementation (loudly - incidents will be recorded but
    undeliverable). A configured-but-broken file is logged loudly
    here and warned about by the mains (ruling 2026-12-06)."""
    path = os.environ.get("GATE_SIGNAL_REGISTRATION_FILE")
    if path:
        source = JsonFileRegistrationSource(path)
        problem = source.startup_problem()
        if problem:
            log.error("%s; incidents will be recorded but"
                      " undeliverable until it is fixed", problem)
        return source
    log.warning("no GATE_SIGNAL_REGISTRATION_FILE configured; using"
                " the null registration source - incidents will be"
                " recorded but undeliverable")
    return NullRegistrationSource()
