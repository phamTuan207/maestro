"""Wrapper: the launch supervisor (design rev2 mechanisms as kept
by rev3 revision 5).

Flow: admit + claim in the ledger, register the request, take the
spawn claim (fencing nonce, no-replace), spawn the pinned shim
blocked on a pipe only this supervisor can release, capture the
child tuple pre-exec, recheck the workdir HEAD + dirty digest
against the registered request, release, wait, verify and publish
the products, write the terminal from the main loop after waitpid.

The supervisor also owns the H7b breaker: release verification for
an occupancy record (the /proc fd scan for the lock file's inode
plus the holder-death check), whose positive result is what the
ledger's release() requires.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

from . import resolver
from .ledger import Conflict
from .registry import (
    REQUEST_NAME,
    STARTED_NAME,
    TERMINAL_NAME,
    canonical,
    write_json_atomic,
)

SHIM_PATH = str(Path(__file__).resolve().parents[1] / "bin" / "run-shim")
SPAWN_CLAIM_NAME = "spawn-claim.json"
TOMBSTONE_NAME = "tombstone.json"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def git_head_digest(workdir: str) -> tuple[str, str]:
    """(HEAD, sha256 of the porcelain status) for a git workdir."""
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=workdir,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=workdir,
        capture_output=True, text=True, check=True,
    ).stdout
    return head, hashlib.sha256(status.encode()).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_release(resource_path: Path, holder_tuple: dict) -> bool:
    """The H7b breaker: True only when NO live process holds an fd
    on the lock file AND the recorded holder process is dead.
    This is a wrapper-side local operation; the ledger records
    the transition it authorizes."""
    try:
        inode = resource_path.stat().st_ino
    except FileNotFoundError:
        return False
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except (PermissionError, FileNotFoundError):
            continue
        for fd in fds:
            try:
                if os.stat(fd).st_ino == inode:
                    return False  # a live process still holds the fd
            except (PermissionError, FileNotFoundError):
                continue
    alive = resolver.tuple_alive(holder_tuple)
    return alive is False


class StartAborted(Exception):
    pass


class RunHandle:
    def __init__(self, supervisor, proc, generation, nonce):
        self._supervisor = supervisor
        self.proc = proc
        self.generation = generation
        self.nonce = nonce
        self.terminal = None

    def wait(self) -> dict:
        if self.terminal is None:
            self.terminal = self._supervisor._finish(self)
        return self.terminal


class Supervisor:
    def __init__(self, registry, ledger, *, head_provider=git_head_digest,
                 pre_record_hook=None):
        self.registry = registry
        self.ledger = ledger
        self.head_provider = head_provider
        self.pre_record_hook = pre_record_hook

    # -- registration phase (may run in an earlier process) ---------

    def register_run(self, run_id, command, workdir, products, owner,
                     *, actor):
        """Register BEFORE spawn: ledger admission + claim and the
        request file with the workdir state pinned for the
        pre-release recheck. Returns (generation, nonce)."""
        head, digest = self.head_provider(workdir)
        payload = {
            "kind": "codex",
            "command": list(command),
            "workdir": workdir,
            "owner": owner,
            "products": [p["path"] for p in products],
            "head": head,
            "dirty_digest": digest,
        }
        self.ledger.admit(run_id, "run", payload, actor=actor, now=_now())
        generation = self.ledger.claim(run_id, actor, actor=actor, now=_now())
        nonce = uuid.uuid4().hex
        request = {
            "id": run_id,
            "kind": "codex",
            "command": list(command),
            "workdir": workdir,
            "owner": owner,
            "products": products,
            "head": head,
            "dirty_digest": digest,
            "claim_generation": generation,
            "nonce": nonce,
            "created_at": _now(),
        }
        status, _ = self.registry.register(run_id, request)
        if status == "conflict":
            raise Conflict(f"registration conflict for {run_id}")
        return generation, nonce

    # -- launch phase -------------------------------------------------

    def start(self, run_id, *, actor) -> RunHandle:
        request = self.registry.read_request(run_id)
        if request is None:
            raise Conflict(f"run {run_id} is not registered")
        run_dir = self.registry.run_dir(run_id)
        generation = request["claim_generation"]
        nonce = request["nonce"]
        # Spawn claim: no-replace link of the claim record. A second
        # supervisor with a different nonce is refused.
        claim = {
            "run_id": run_id, "nonce": nonce, "generation": generation,
            "supervisor": self._self_tuple(), "claimed_at": _now(),
        }
        claim_path = run_dir / SPAWN_CLAIM_NAME
        staged = write_json_atomic(run_dir, ".spawn-claim.stage", claim)
        try:
            os.link(staged, claim_path)
        except FileExistsError:
            existing = json.loads(claim_path.read_text())
            if existing.get("nonce") != nonce:
                raise Conflict(f"run {run_id} already claimed by another"
                               " supervisor (spawn claim held)")
        finally:
            staged.unlink(missing_ok=True)
        # Blocked shim on a pipe only this supervisor can release.
        read_fd, write_fd = os.pipe()
        proc = subprocess.Popen(
            [SHIM_PATH, "--run-id", run_id, "--release-fd", str(read_fd),
             "--", *request["command"]],
            pass_fds=(read_fd,), start_new_session=True,
            cwd=request["workdir"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(read_fd)
        handle = RunHandle(self, proc, generation, nonce)
        handle._write_fd = write_fd
        handle._request = request
        handle._actor = actor
        if self.pre_record_hook is not None:
            self.pre_record_hook(handle)
        # Capture the child tuple pre-exec (the shim IS the child;
        # exec preserves pid and start ticks).
        child = resolver.proc_tuple(proc.pid)
        if child is None:
            os.close(write_fd)
            proc.wait()
            raise StartAborted(f"shim for {run_id} vanished before start")
        started = {
            "run_id": run_id, "nonce": nonce, "generation": generation,
            "supervisor": self._self_tuple(),
            "child": {"boot_id": child[0], "pid": child[1],
                      "start_ticks": child[2]},
            "started_at": _now(),
        }
        self.registry.write_started(run_id, started)
        # Recheck the workdir immediately before release.
        head, digest = self.head_provider(request["workdir"])
        if head != request["head"] or digest != request["dirty_digest"]:
            os.close(write_fd)  # EOF: the shim exits, never execs
            proc.wait()
            terminal = {
                "id": run_id, "ended_at": _now(),
                "exit_code": resolver.SHIM_EXIT_NO_RELEASE,
                "outcome": "start_aborted",
                "reason": "workdir changed between registration and release",
                "products": [],
            }
            self.registry.write_terminal(run_id, terminal)
            self.ledger.record_run_outcome(run_id, "start_aborted",
                                           actor=actor, now=_now())
            handle.terminal = terminal
            return handle
        os.write(write_fd, b"R")
        os.close(write_fd)
        return handle

    def _self_tuple(self):
        tup = resolver.proc_tuple(os.getpid())
        return {"boot_id": tup[0], "pid": tup[1], "start_ticks": tup[2]}

    # -- finish phase ---------------------------------------------------

    def _finish(self, handle: RunHandle) -> dict:
        request = handle._request
        run_id = request["id"]
        returncode = handle.proc.wait()
        terminal = {"id": run_id, "ended_at": _now(), "products": []}
        if returncode < 0:
            terminal["signal"] = -returncode
        else:
            terminal["exit_code"] = returncode
        products = request["products"]
        staged = []
        for product in products:
            staging = Path(product["staging"])
            if staging.exists():
                staged.append({"path": product["path"],
                               "sha256": sha256_file(staging)})
        if staged:
            try:
                self.ledger.publish_intent(run_id, handle.generation,
                                           staged, actor=handle._actor,
                                           now=_now())
            except Conflict:
                pass  # recorded below per product as suppressed
        outcomes = []
        for product in products:
            outcomes.append(
                self._publish_one(handle, product)
            )
        terminal["products"] = outcomes
        bad = [o for o in outcomes if o["status"] not in ("ok",)]
        if returncode == 0 and not bad:
            outcome = "published"
        elif returncode == 0:
            outcome = "publish_failed"
        else:
            outcome = "failed"
        terminal["outcome"] = outcome
        self.registry.write_terminal(run_id, terminal)
        try:
            self.ledger.submit(run_id, handle.generation,
                               f"terminal:{run_id}", actor=handle._actor,
                               now=_now())
        except Conflict:
            pass
        self.ledger.record_run_outcome(run_id, outcome,
                                       actor=handle._actor, now=_now())
        return terminal

    def _publish_one(self, handle: RunHandle, product: dict) -> dict:
        """Supervisor-side publish steps for one product: verify,
        no-replace rename from staging, generation-CAS record.
        Clearance of an occupied path is the evaluator's (C2); here
        an occupied path is publish_blocked, recorded and reported,
        never overwritten."""
        run_id = handle._request["id"]
        staging = Path(product["staging"])
        promised = Path(product["path"])
        result = {"path": product["path"]}
        if not staging.exists():
            result["status"] = "missing"
            return result
        if staging.stat().st_size == 0 and not product.get("zero_byte_ok"):
            result["status"] = "zero_byte"
            return result
        digest = sha256_file(staging)
        result["sha256"] = digest
        if os.stat(staging).st_dev != os.stat(promised.parent).st_dev:
            result["status"] = "cross_filesystem"
            return result
        try:
            os.link(staging, promised)
        except FileExistsError:
            self.ledger.record_run_outcome(run_id, "publish_blocked",
                                           actor=handle._actor, now=_now())
            result["status"] = "blocked"
            return result
        staging.unlink()
        state = self.ledger.publish_record(run_id, handle.generation,
                                           product["path"], digest,
                                           actor=handle._actor, now=_now())
        result["status"] = "ok" if state == "published" else "suppressed"
        return result
