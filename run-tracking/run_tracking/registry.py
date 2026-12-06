"""Run registry: one directory per run id, and the file protocol
inside it (request.json, started.json, terminal.json).

Slice 1 of the build plan. The ledger (slice 2) is the admission
authority; this module is the run's evidence layer: mkdir is the
registrar election for the directory, request.json is written with
the atomic temp + fsync + rename + dir-fsync protocol, and
terminal.json is created no-replace so a second, differing terminal
attempt becomes a conflict record instead of an overwrite.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from . import FORMAT_VERSION

REQUEST_NAME = "request.json"
STARTED_NAME = "started.json"
TERMINAL_NAME = "terminal.json"
TERMINAL_CONFLICT_NAME = "terminal-conflict.json"

_TERMINAL_REQUIRED = ("id", "ended_at")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json_atomic(directory: Path, name: str, obj) -> Path:
    """Write obj as JSON to directory/name atomically: temp file in
    the same directory, fsync, rename, directory fsync. A crash
    leaves either the old file or the new one, never a partial."""
    target = directory / name
    data = (json.dumps(obj, indent=1, sort_keys=True) + "\n").encode()
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    _fsync_dir(directory)
    return target


def _link_no_replace(src: Path, dst: Path) -> bool:
    """Hard-link src to dst without replacing. True if linked,
    False if dst already exists."""
    try:
        os.link(src, dst)
        return True
    except FileExistsError:
        return False


class RunRegistry:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def run_dir(self, run_id: str) -> Path:
        return self.root / run_id

    def register(self, run_id: str, request: dict) -> tuple[str, Path]:
        """Record request.json for run_id, electing the registrar by
        a no-replace hard link: the first request linked into place
        is THE request, and no later attempt can overwrite it.

        Returns (status, run_dir) with status one of:
        - "created": this call's request was linked into place
          (whether or not this call created the directory; a
          directory left behind by a registrar that died before
          linking is completed by the retry, since no request was
          ever durably recorded for the id).
        - "exists_same": a request identical to this one is on file.
        - "conflict": a DIFFERENT request is on file; the original
          is untouched (design H1, file layer).
        - "incomplete": a request.json exists but is unparseable;
          nothing is written and the evidence is preserved.
        """
        if request.get("id") != run_id:
            raise ValueError("request id must equal run_id")
        request = dict(request, format_version=FORMAT_VERSION)
        self.root.mkdir(parents=True, exist_ok=True)
        run_dir = self.run_dir(run_id)
        run_dir.mkdir(exist_ok=True)
        data = (json.dumps(request, indent=1, sort_keys=True) + "\n").encode()
        fd, tmp = tempfile.mkstemp(dir=run_dir, prefix=".request.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if _link_no_replace(Path(tmp), run_dir / REQUEST_NAME):
                _fsync_dir(run_dir)
                return "created", run_dir
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        try:
            existing = json.loads((run_dir / REQUEST_NAME).read_text())
        except (ValueError, UnicodeDecodeError):
            return "incomplete", run_dir
        if canonical(existing) == canonical(request):
            return "exists_same", run_dir
        return "conflict", run_dir

    def read_request(self, run_id: str) -> dict | None:
        path = self.run_dir(run_id) / REQUEST_NAME
        if not path.exists():
            return None
        return json.loads(path.read_text())

    def write_started(self, run_id: str, started: dict) -> Path:
        return write_json_atomic(self.run_dir(run_id), STARTED_NAME, started)

    def write_terminal(self, run_id: str, terminal: dict) -> str:
        """Create terminal.json no-replace. Returns "written",
        "already_same" (an identical terminal already exists), or
        "conflict" (a differing terminal exists; the attempted
        content is preserved in terminal-conflict.json and the
        original terminal is untouched)."""
        run_dir = self.run_dir(run_id)
        data = (json.dumps(terminal, indent=1, sort_keys=True) + "\n").encode()
        fd, tmp = tempfile.mkstemp(dir=run_dir, prefix=".terminal.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            tmp_path = Path(tmp)
            if _link_no_replace(tmp_path, run_dir / TERMINAL_NAME):
                _fsync_dir(run_dir)
                return "written"
            existing = json.loads((run_dir / TERMINAL_NAME).read_text())
            if canonical(existing) == canonical(terminal):
                return "already_same"
            _link_no_replace(tmp_path, run_dir / TERMINAL_CONFLICT_NAME)
            _fsync_dir(run_dir)
            return "conflict"
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    def read_terminal(self, run_id: str) -> tuple[str, object]:
        """Returns ("absent", None), ("ok", terminal dict), or
        ("torn", raw bytes). A torn or field-missing terminal is
        NEVER read as success (design H3)."""
        path = self.run_dir(run_id) / TERMINAL_NAME
        if not path.exists():
            return "absent", None
        raw = path.read_bytes()
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return "torn", raw
        if not isinstance(obj, dict) or any(
            field not in obj for field in _TERMINAL_REQUIRED
        ):
            return "torn", raw
        return "ok", obj
