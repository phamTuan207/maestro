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
  logged on every read/parse failure and once per disappearance
  episode for a missing file, both mains print a startup
  warning when the configured file is broken, and incidents
  resolve to undeliverable until it is fixed - never a silent
  degrade. A deleted or corrupt file also CLEARS the in-memory
  map (fix M5, round 4): serving the stale map would defeat
  revocation-by-deletion and leave the former author with ACK
  power indefinitely.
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
import re
import threading
from pathlib import Path

log = logging.getLogger("gate-signal.registration")

# Registration file keys are "<repo_id>:<pr>" (round-5 minor:
# keys were never validated - a typo'd key loaded cleanly,
# matched nothing at lookup, and failed silently).
_KEY_RE = re.compile(r"^\d+:\d+$")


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
    if author is None and chat is not None:
        # Fix M6 (round 4): a chat with no author is deliverable
        # (the send stage needs only target_chat) but can never
        # be ACKed (record_ack requires the author), so the
        # incident would escalate forever despite delivery. The
        # pair is unregistered, not half-registered.
        log.warning("%s has a target_chat but no author;"
                    " treating the entry as unregistered", where)
        chat = None
    return author, chat


def _clean_lookup_result(found, where):
    """Normalize a RegistrationSource.lookup result (fix M4,
    round 4). The interface promises an (author, target_chat)
    pair, but resolve() used to return the raw result unguarded:
    a None raised TypeError at the caller's unpack, a bare
    string unpacked into single characters, a dict with an int
    author or a list chat stored coerced or raised at insert.
    Anything malformed is logged and treated as unregistered."""
    if found is None:
        return None, None
    if isinstance(found, dict):
        try:
            return clean_entry(found, where)
        except ValueError as exc:
            log.error("%s; treating the PR as unregistered", exc)
            return None, None
    if isinstance(found, (tuple, list)) and len(found) == 2:
        author, chat = found
        for name, value in (("author", author),
                            ("target_chat", chat)):
            if value is not None and not isinstance(value, str):
                log.error("%s %s is not a string: %r; treating"
                          " the PR as unregistered",
                          where, name, value)
                return None, None
        if author is not None and not author.strip():
            author = None
        if chat is not None and not chat.strip():
            chat = None
        if author is None:
            chat = None  # fix M6: no author, no deliverable chat
        return author, chat
    log.error("%s is not an (author, target_chat) pair: %r;"
              " treating the PR as unregistered", where, found)
    return None, None


def resolve(registration, repo_id, pr):
    """Resolve (author, target_chat) through any registration
    shape: a RegistrationSource, a callable, or a plain mapping.
    Unknown stays (None, None). A malformed raw result is logged
    and treated as unregistered (fix M3) - it never raises into
    ingest, tick or ACK intake. Used at incident creation AND at
    delivery time (fix M4 re-resolution). Fix M4 (round 4): the
    lookup path is guarded and validated exactly like the
    mapping/callable path - a raising lookup or a malformed
    result resolves to unregistered, never raises."""
    if registration is None:
        return None, None
    if hasattr(registration, "lookup"):
        try:
            found = registration.lookup(repo_id, pr)
        except Exception:
            log.exception("registration lookup failed for %s:%s;"
                          " treating the PR as unregistered",
                          repo_id, pr)
            return None, None
        return _clean_lookup_result(
            found, "registration for %s:%s" % (repo_id, pr))
    # Round-5 M-A: the bare-callable and plain-mapping branches
    # were the one unguarded path left - a raising callable (or
    # a .get on a non-mapping) propagated straight into ingest,
    # and a callable returning an (author, chat) PAIR was run
    # through clean_entry and silently unregistered. Both
    # branches are guarded now and route through
    # _clean_lookup_result like the lookup path.
    if callable(registration):
        try:
            found = registration(repo_id, pr)
        except Exception:
            log.exception("registration callable failed for"
                          " %s:%s; treating the PR as"
                          " unregistered", repo_id, pr)
            return None, None
        return _clean_lookup_result(
            found, "registration for %s:%s" % (repo_id, pr))
    try:
        found = registration.get((repo_id, pr))
    except Exception:
        log.exception("registration mapping failed for %s:%s;"
                      " treating the PR as unregistered",
                      repo_id, pr)
        return None, None
    if not found:
        return None, None
    return _clean_lookup_result(
        found, "registration for %s:%s" % (repo_id, pr))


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
        try:
            if callable(self.source):
                found = self.source(repo_id, pr)
            else:
                found = self.source.get((repo_id, pr))
        except Exception:
            # Fix M4 (round 4): the callable/.get call itself
            # used to sit outside the guard, so a raising source
            # raised straight out of ingest.
            log.exception("registration source failed for %s:%s;"
                          " treating the PR as unregistered",
                          repo_id, pr)
            return None, None
        # Round-5 M-A: route through _clean_lookup_result like
        # resolve() - a callable returning an (author, chat)
        # pair was silently unregistered by clean_entry.
        return _clean_lookup_result(
            found, "registration for %s:%s" % (repo_id, pr))


class JsonFileRegistrationSource(RegistrationSource):
    """Registration map from a local JSON file (never in git):
    {"<repo_id>:<pr>": {"author": ..., "target_chat": ...}}.
    Re-read when the file's mtime changes, so the bridge can update
    registrations without restarting the relay. Entries are
    validated at load; a malformed one is logged and dropped, the
    rest of the map still applies (ruling 2026-12-06)."""

    def __init__(self, path):
        self.path = Path(path)
        self._stamp = None
        self._map = {}
        self._stat_failed = False
        # Round-5 minor: one source instance is shared between
        # the receiver's request threads and the poller; _load
        # mutates _map/_stamp, so lookups serialize on this
        # lock instead of racing a half-replaced map.
        self._lock = threading.Lock()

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
        except (ValueError, RecursionError):
            # Round-5 minor: a deeply nested file raises
            # RecursionError out of json.loads, which is not a
            # ValueError - it used to escape startup_problem
            # and crash the mains' startup check.
            return ("registration file %s is not valid JSON"
                    % self.path)
        if not isinstance(data, dict):
            return ("registration file %s is not a JSON object"
                    % self.path)
        bad = 0
        for key, entry in data.items():
            if not _KEY_RE.match(key):
                bad += 1  # malformed key (round-5 minor)
                continue
            try:
                author, _chat = clean_entry(
                    entry, "registration %s" % key)
            except ValueError:
                bad += 1
                continue
            if isinstance(entry, dict) \
                    and entry.get("target_chat") and author is None:
                bad += 1  # chat without an author (fix M6)
        if bad:
            # Round-4 minor: startup used to validate the file
            # but not its entries - a file of all-malformed
            # entries passed with no warning at all.
            return ("registration file %s contains %d malformed"
                    " entr%s (dropped at load; those PRs resolve"
                    " to undeliverable)"
                    % (self.path, bad, "y" if bad == 1 else "ies"))
        return None

    def _load(self):
        """Reload the file when it changed. Callers hold the
        lock (lookup does). The cache stamp is (mtime, size) -
        round-5 minor: mtime alone has one-second granularity
        on some filesystems, so a same-second rewrite of a
        different size was served stale forever; and a FAILED
        load now clears the stamp, so a same-stamp fix is
        re-read instead of the cleared map being served until
        the next write."""
        try:
            stat = self.path.stat()
            stamp = (stat.st_mtime, stat.st_size)
        except OSError:
            # Fix M2 (round 3): a missing file used to return
            # silently, so a misconfigured path degraded every
            # incident to undeliverable with no signal anywhere.
            # Fix M5 (round 4): it also CLEARS the in-memory
            # map - serving the stale map forever meant deleting
            # the file (the natural revocation) never revoked
            # anything and the former author kept ACK power.
            if not self._stat_failed:
                self._stat_failed = True
                log.error(
                    "registration file %s is missing or unreadable;"
                    " registrations resolve to undeliverable until"
                    " it appears", self.path)
            self._map = {}
            self._stamp = None
            return
        self._stat_failed = False
        if stamp == self._stamp:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            log.error("cannot read registration file %s; serving"
                      " no registrations until it is fixed",
                      self.path)
            self._map = {}
            self._stamp = None
            return
        if not isinstance(data, dict):
            log.error("registration file %s is not a JSON object;"
                      " serving no registrations until it is"
                      " fixed", self.path)
            self._map = {}
            self._stamp = None
            return
        cleaned = {}
        for key, entry in data.items():
            if not _KEY_RE.match(key):
                # Round-5 minor: keys are "<repo_id>:<pr>"; a
                # typo'd key can never match a lookup, so it is
                # dropped loudly at load instead of failing
                # silently forever.
                log.error("dropping registration entry with a"
                          " malformed key %r in %s", key, self.path)
                continue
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
        # Fix M5 (round 4): the stamp is set ONLY after a
        # successful load - the old code set it before the read,
        # so a failed read pinned the stale map until the next
        # write changed the mtime again.
        self._stamp = stamp

    def lookup(self, repo_id, pr):
        with self._lock:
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
