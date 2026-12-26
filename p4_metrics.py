"""Reads history, files and line authorship of one Perforce (Helix Core) project with the ``p4`` command.

Only change metadata and line counts are returned, never file contents. The connection, password handling, ``-G``
reader and path helpers are copied from codebase-profiler's ``p4_metrics.py``; everything else reads at one pinned
changelist.

Credentials. The password is only ever passed to ``p4`` in the environment (``P4PASSWD``), never on a command line,
so it is not in the process list or the log. ``p4 login -p`` turns it into a ticket without storing it. The caller's
own p4 config files are ignored, so a stray ``P4CONFIG`` / ``P4CLIENT`` cannot redirect a run. An SSL server must be
trusted with a fingerprint the user supplies; it is never accepted automatically.

Read only. Every command goes through ``_guard``: only reading commands are run. The single exception is a temporary
client workspace this process creates for a download (``lh2-profiler-<random>``); only it may be synced to, and it is
deleted with a plain ``p4 client -d`` afterwards. The user's own workspace is never used with ``-c``: its state is
read through the ``@workspace`` revision specifier.

Load. At most ``P4_PARALLEL`` (default 2) commands run against the server at the same time, across all projects of
the run. Line counts use ``p4 describe -ds`` (counts only, no diff text); added and deleted text files are printed
only when their type is text and their size is under ``P4_PRINT_MAX_BYTES``.

Paths. Depot paths stay in Perforce's escaped form (``%40`` for ``@``) whenever they are given back to ``p4``; paths in
the measured tree and in the history are unescaped. On a case-insensitive server (``caseHandling`` in ``p4 info``)
every path comparison ignores capitals, and each folder of the measured tree is spelled one way, because the server
keeps the capitals each file was added with and one folder can come back as ``Source/`` and ``source/``.

Time. Reading the history's file lists and line counts has its own limit (``P4_DETAIL_TIMEOUT``, default the history
timeout). What does not fit is left out with a warning; the project does not fail.
"""
from __future__ import annotations

import atexit
import json
import logging
import marshal
import os
import re
import shutil
import stat
import string
import subprocess
import tempfile
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import game_metrics


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


# Changelists per ``p4 describe`` call; large enough to amortise the round trip, small enough that one huge
# changelist does not stall the stream.
DESCRIBE_BATCH = 40
# Files listed per changelist. A changelist above it still counts; its file list is cut.
DESCRIBE_MAX_FILES = _env_int("P4_DESCRIBE_MAX_FILES", 20000)
P4_PRINT_LIMIT = _env_int("P4_PRINT_LIMIT", 50000)
P4_PRINT_MAX_BYTES = _env_int("P4_PRINT_MAX_BYTES", 2 * 1024 * 1024)
# Commands run against the client's server at the same time, for the whole run.
P4_PARALLEL = max(1, _env_int("P4_PARALLEL", 2))
SYNC_BATCH = 5000
# Seconds for the history's file lists and line counts together; 0 = the history timeout the caller passes.
DETAIL_TIMEOUT = max(0.0, _env_float("P4_DETAIL_TIMEOUT", 0))
CLIENT_STEM = "lh2-profiler-"
INTEGRATION_ACTIONS = {"integrate", "branch"}
# Actions that change no authored lines (a rename keeps its content).
NO_LINE_ACTIONS = {"move/add", "move/delete", "purge", "archive", "import"}
# Account types the server gives to replicas, scripts and operators: never people.
NON_PERSON_TYPES = {"service", "operator"}
REMOVED_ACTIONS = {"delete", "move/delete", "purge", "archive"}
TEXT_TYPES = {"text", "unicode", "utf8", "utf16", "xtext", "ctext", "ktext", "kxtext", "xutf8", "xutf16", "xunicode"}

# A folder that usually holds one branch of a project. Matched against the whole folder name, so "DevTools" and
# "MainMenu" are not branches; "Dev", "Dev-Alice", "Release_1.2" and "rel2" are.
BRANCH_NAME = re.compile(
    r"^(?:main|mainline|trunk|master|dev|develop|development|release|releases|rel|staging|stable|integration"
    r"|hotfix|feature)(?:[-_.][\w.-]+|\d[\d.]*)?$",
    re.I,
)

_SLOTS = threading.BoundedSemaphore(P4_PARALLEL)


class P4Error(RuntimeError):
    """A p4 command failed or was refused; the message is safe to show (no credentials, no file contents)."""


@dataclass
class P4Conn:
    """How to reach one Perforce server. ``password`` may be a password or a login ticket."""

    port: str
    user: str
    password: str = field(default="", repr=False)
    charset: str = ""  # set by ``connect`` from the server's unicode mode
    ticket: str = field(default="", repr=False)
    client_prefix: str = ""  # put in front of lh2-profiler-<random>, for servers whose triggers require a name pattern
    case_insensitive: bool = False  # set by ``connect`` from the server's case handling

    def env(self) -> dict[str, str]:
        env = {
            **os.environ,
            "P4PORT": self.port,
            "P4USER": self.user,
            "P4CONFIG": "",
            "P4ENVIRO": os.devnull,
            "P4CLIENT": "",
        }
        secret = self.ticket or self.password
        if secret:
            env["P4PASSWD"] = secret
        else:
            env.pop("P4PASSWD", None)
        if self.charset:
            env["P4CHARSET"] = self.charset
        return env

    def label(self) -> str:
        return f"{self.user}@{self.port}"


def p4_available() -> bool:
    return shutil.which("p4") is not None


# --------------------------------------------------------------------------- paths


def normalize_depot_path(path: str) -> str:
    """``//depot/proj``, ``//depot/proj/`` and ``//depot/proj/...`` all become ``//depot/proj/...``."""
    p = path.strip()
    if not p.startswith("//"):
        raise ValueError(f"not a depot path (must start with //): {path!r}")
    p = p.rstrip("/")
    if p.endswith("..."):
        p = p[:-3].rstrip("/")
    if not p[2:] or any(ch in p for ch in "@#*") or "..." in p:
        raise ValueError(f"not a depot folder: {path!r}")
    return p + "/..."


def path_prefix(depot_path: str) -> str:
    """``//depot/proj/...`` -> ``//depot/proj/`` (what every file in scope starts with)."""
    return normalize_depot_path(depot_path)[:-3]


def slug_for(depot_path: str) -> str:
    """``//depot/a/b/...`` -> ``depot/a/b``."""
    return path_prefix(depot_path)[2:].rstrip("/")


def unescape(path: str) -> str:
    """Perforce's depot syntax to the real file name: ``%40`` -> ``@`` and so on."""
    return path.replace("%40", "@").replace("%23", "#").replace("%2A", "*").replace("%2a", "*").replace("%25", "%")


def escape(path: str) -> str:
    return path.replace("%", "%25").replace("@", "%40").replace("#", "%23").replace("*", "%2A")


def is_text_type(ftype: str) -> bool:
    return ftype.split("+", 1)[0].lower() in TEXT_TYPES


_ASCII_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def fold_case(path: str) -> str:
    """Lower-cases ASCII letters only, so a folded path keeps its length and can be sliced like the original. A path
    that differs only in other letters is not matched, and is then reported as left out, never dropped silently."""
    return path.translate(_ASCII_FOLD)


def canonical_case(paths: Iterable[str]) -> dict[str, str]:
    """Each path -> the same path with every folder spelled one way: the spelling most files below that folder use
    (ties: the first in sort order). File names keep their own spelling."""
    paths = list(paths)
    votes: dict[str, Counter[str]] = {}
    for p in paths:
        parts = p.split("/")[:-1]
        for i, part in enumerate(parts):
            votes.setdefault(fold_case("/".join(parts[:i + 1])), Counter())[part] += 1
    out = {}
    for p in paths:
        parts = p.split("/")
        fixed = []
        for i in range(len(parts) - 1):
            seen = votes[fold_case("/".join(parts[:i + 1]))]
            fixed.append(min(seen, key=lambda s: (-seen[s], s)))
        out[p] = "/".join([*fixed, parts[-1]])
    return out


# --------------------------------------------------------------------------- the read-only guard

_OWN_CLIENTS: set[str] = set()
_OWN_LOCK = threading.Lock()
# Commands that only read. ``trust`` writes the local trust file, never the server.
_READING = {"info", "depots", "dirs", "streams", "changes", "describe", "files", "sizes", "annotate", "print", "users"}
_SPEC_NAME = re.compile(r"^Client:\s*(\S+)\s*$", re.M)


def _refuse(args: tuple[str, ...]) -> None:
    raise P4Error(f"refused to run `p4 {' '.join(args[:2])}`: the profiler only reads from the server")


def _guard(args: tuple[str, ...], client: str, stdin: str | None) -> None:
    """Raise unless the command only reads, or works on a temporary client of this process."""
    if not args:
        _refuse(args)
    sub, rest = args[0], args[1:]
    if client and client not in _OWN_CLIENTS:
        _refuse(args)
    if any(flag == "-f" for flag in rest) and sub not in _READING:
        _refuse(args)
    if sub in _READING:
        return
    if sub == "login" and rest == ("-p",):
        return
    if sub == "trust" and len(rest) == 2 and rest[0] == "-i":
        return
    if sub in ("stream", "depot") and rest[:1] == ("-o",) and not {"-i", "-d"} & set(rest):
        return
    if sub == "client":
        if rest == ("-i",):
            m = _SPEC_NAME.search(stdin or "")
            if m and m.group(1) in _OWN_CLIENTS:
                return
        elif len(rest) == 2 and rest[0] == "-d" and rest[1] in _OWN_CLIENTS:
            return
    if sub == "sync" and client and "-p" in rest:
        return
    _refuse(args)


# --------------------------------------------------------------------------- running p4


def _cmd(*args: str, client: str = "", xfile: str = "", marshal_out: bool = False) -> list[str]:
    return ["p4", *(["-G"] if marshal_out else []), *(["-c", client] if client else []),
            *(["-x", xfile] if xfile else []), *args]


def _scrub(conn: P4Conn, text: str) -> str:
    for secret in (conn.password, conn.ticket):
        if secret:
            text = text.replace(secret, "***")
    return text


def run_p4_text(
    conn: P4Conn, *args: str, client: str = "", timeout: int = 300, stdin: str | None = None, check: bool = True,
) -> str:
    """Run one command and return its output. An error message is built from stderr only: stdout can hold file
    contents (``annotate``, ``print``) and must never reach an exception or the log."""
    _guard(args, client, stdin)
    with _SLOTS:
        proc = subprocess.run(
            _cmd(*args, client=client), input=stdin, capture_output=True, text=True, errors="replace",
            timeout=timeout, env=conn.env(),
        )
    if proc.returncode != 0 and check:
        msg = _scrub(conn, (proc.stderr or "").strip()) or f"exit {proc.returncode}"
        raise P4Error(f"p4 {args[0] if args else ''} failed: {msg[:300]}")
    return proc.stdout


def run_p4_bytes(conn: P4Conn, *args: str, timeout: int = 120) -> bytes | None:
    """Raw stdout of a reading command, None when it failed."""
    _guard(args, "", None)
    with _SLOTS:
        try:
            proc = subprocess.run(_cmd(*args), capture_output=True, timeout=timeout, env=conn.env())
        except subprocess.TimeoutExpired:
            return None
    return proc.stdout if proc.returncode == 0 else None


def _dec(value: Any) -> Any:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def iter_marshal(
    conn: P4Conn, *args: str, client: str = "", xfile: str = "", timeout: int = 600,
    log: logging.Logger | None = None,
) -> Iterator[dict[str, str]]:
    """Run ``p4 -G …`` and yield one decoded dict per record; raise P4Error on an error record.

    Holds one of the ``P4_PARALLEL`` server slots until the iterator is exhausted or closed, so a caller must not
    start another p4 command while it is still reading this one."""
    _guard(args, client, None)
    cmd = _cmd(*args, client=client, xfile=xfile, marshal_out=True)
    with _SLOTS, tempfile.TemporaryFile("w+", errors="replace") as err_f:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_f, env=conn.env())
        deadline = time.monotonic() + timeout
        assert proc.stdout is not None
        seen = 0
        # The deadline below is only checked when a record arrives; `sync -q` and a hung connect produce none,
        # so a watchdog kills the process at the deadline regardless.
        timed_out = threading.Event()

        def _expire() -> None:
            timed_out.set()
            if proc.poll() is None:
                proc.kill()

        watchdog = threading.Timer(timeout, _expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            while True:
                try:
                    rec = marshal.load(proc.stdout)
                except EOFError:
                    break
                seen += 1
                row = {_dec(k): _dec(v) for k, v in rec.items()}
                if row.get("code") == "error":
                    # Severity 1-2 are informational ("no such file(s)"); 3+ are real failures.
                    if int(row.get("severity", "3")) >= 3:
                        raise P4Error(_scrub(conn, str(row.get("data", "p4 error")).strip())[:300])
                    continue
                yield row
                if time.monotonic() > deadline:
                    proc.kill()
                    raise subprocess.TimeoutExpired(cmd, timeout)
            proc.wait()
            if timed_out.is_set():
                raise subprocess.TimeoutExpired(cmd, timeout)
            if proc.returncode != 0 and seen == 0:
                # Nothing marshalled at all: the connection itself failed (refused, SSL, DNS…).
                err_f.seek(0)
                raise P4Error(_scrub(conn, err_f.read().strip() or f"p4 exited {proc.returncode}")[:300])
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
            proc.wait()
            if proc.returncode not in (0, None) and seen and log is not None and not timed_out.is_set():
                err_f.seek(0)
                log.warning("p4 exited %s: %s", proc.returncode, _scrub(conn, err_f.read().strip())[:300])


def run_marshal(conn: P4Conn, *args: str, **kw: Any) -> list[dict[str, str]]:
    return list(iter_marshal(conn, *args, **kw))


# --------------------------------------------------------------------------- connect


def connect(conn: P4Conn, log: logging.Logger | None = None, fingerprint: str = "") -> dict[str, str]:
    """Establish the session and return ``p4 info``. Raises P4Error with a usable message.

    * ``fingerprint`` trusts an SSL server whose fingerprint the user supplied. A fingerprint is never accepted
      automatically: that would defeat the point of ``p4 trust``.
    * With a password, ``p4 login -p`` turns it into a ticket (the password goes in on stdin), so a server at
      security level 3 works too. If there is no password set on the account the login fails harmlessly.
    """
    if not p4_available():
        raise P4Error("`p4` (the Perforce command-line client) is missing. Close the profiler and start it with run.bat, "
                      "run.sh or run.command, which set it up.")
    if conn.port.startswith("ssl") and fingerprint:
        run_p4_text(conn, "trust", "-i", fingerprint, check=False)
    try:
        info = _first(run_marshal(conn, "info", timeout=30))
    except P4Error as exc:
        if "trust" in str(exc).lower():
            raise P4Error(
                f"{conn.port} uses SSL and its fingerprint is not trusted yet. Verify it with your Perforce admin "
                "and pass it as the fingerprint."
            ) from exc
        raise
    if info.get("unicode") == "enabled" and not conn.charset:
        conn.charset = "utf8"
    conn.case_insensitive = info.get("caseHandling", "sensitive") == "insensitive"
    if conn.password:
        out = run_p4_text(conn, "login", "-p", stdin=conn.password + "\n", check=False, timeout=30)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if lines and re.fullmatch(r"[0-9A-Fa-f]{32}", lines[-1]):
            conn.ticket = lines[-1]
    # A read that needs auth proves the credentials work (``p4 info`` often does not).
    try:
        run_marshal(conn, "depots", timeout=60)
    except P4Error as exc:
        if re.search(r"password|P4PASSWD|ticket|session has expired|login", str(exc), re.I):
            raise P4Error(f"authentication failed for {conn.label()}: {exc}") from exc
        raise
    return info


def _first(rows: list[dict[str, str]]) -> dict[str, str]:
    return rows[0] if rows else {}


def list_depots(conn: P4Conn) -> list[dict[str, str]]:
    return [
        {"name": r.get("name", ""), "type": r.get("type", ""), "desc": (r.get("desc") or "").strip()}
        for r in iter_marshal(conn, "depots")
        if r.get("name")
    ]


def list_top_dirs(conn: P4Conn, depot: str) -> list[str]:
    """Immediate sub-directories of ``//depot``."""
    return sorted(r["dir"] for r in iter_marshal(conn, "dirs", f"//{depot}/*") if r.get("dir"))


def list_streams(conn: P4Conn, depot: str) -> list[dict[str, str]]:
    return [
        {"stream": r["Stream"], "parent": r.get("Parent", "none"), "type": r.get("Type", "")}
        for r in iter_marshal(conn, "streams", f"//{depot}/...")
        if r.get("Stream")
    ]


# --------------------------------------------------------------------------- scope


@dataclass
class Mapping:
    """One line of the measured view: depot files below ``depot`` appear below ``tree`` in the measured tree."""

    depot: str  # escaped, ends with "/"
    tree: str  # unescaped, "" or ends with "/"
    exclude: bool = False
    limit: int = 0  # an import pinned to a changelist; 0 = the run's pin


@dataclass
class Scope:
    """What one project is: the lines path (one branch or stream) and the history path (all its branches)."""

    path: str  # the given path, ``//depot/Game/Main/...``
    stream: str  # ``//Game/main`` when the path is in a stream depot
    history_root: str  # commit paths are relative to it: ``//depot/Game/``
    history: list[str]  # prefixes whose changelists are the project's commits
    branches: list[str]  # prefixes that hold a copy of the measured tree (streams, or the path itself)
    inner: str  # the measured part below the branch, "" or ending with "/"
    branch_parent: str = ""  # without ``branches``: every folder directly below this one is a branch
    mappings: list[Mapping] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    fold: bool = False  # the server ignores capitals in paths
    tree_case: dict[str, str] = field(default_factory=dict)  # folded tree path -> its spelling in the tree

    def label(self) -> str:
        return ", ".join(p + "..." for p in self.history)

    def _f(self, path: str) -> str:
        return fold_case(path) if self.fold else path

    def history_to_tree(self, rel: str) -> str:
        """A history path (relative to ``history_root``, unescaped) -> its path in the measured tree.

        Every branch maps to the same tree path, so a change made on a branch is seen on the file it became. A path
        outside the measured part is returned with a NUL prefix, never equal to a real path."""
        f = self._f
        full = unescape(self.history_root) + rel
        below = None
        if self.branches:
            for prefix in self.branches:
                up = unescape(prefix)
                if f(full).startswith(f(up)):
                    below = full[len(up):]
                    break
        else:
            parent = unescape(self.branch_parent)
            parts = full[len(parent):].split("/", 1) if f(full).startswith(f(parent)) else []
            below = parts[1] if len(parts) == 2 else None
        if below is None or not f(below).startswith(f(self.inner)):
            return "\0outside/" + rel
        tree = below[len(self.inner):]
        # On a case-insensitive server a branch may spell a folder differently: give the tree's spelling.
        return self.tree_case.get(fold_case(tree), tree) if self.tree_case else tree

    def in_history(self, depot_file: str) -> bool:
        key = self._f(depot_file)
        return any(key.startswith(self._f(p)) for p in self.history)

    def mapping_for(self, depot_file: str) -> int:
        """Index of the view line that decides for this file (a later line overrides an earlier one), -1 for none."""
        key = self._f(depot_file)
        return next((j for j in range(len(self.mappings) - 1, -1, -1)
                     if key.startswith(self._f(self.mappings[j].depot))), -1)

    def to_tree(self, depot_file: str) -> str | None:
        """Escaped depot file -> unescaped tree path through the view; None when the view leaves it out."""
        j = self.mapping_for(depot_file)
        if j < 0 or self.mappings[j].exclude:
            return None
        m = self.mappings[j]
        return m.tree + unescape(depot_file[len(m.depot):])

    def imports(self) -> dict[str, str]:
        """Stream imports: tree folder -> depot path, for files that come from outside the stream."""
        own = self._f(self.stream + "/" if self.stream else self.path[:-3])
        return {m.tree: m.depot + "..." for m in self.mappings
                if not m.exclude and m.tree and not self._f(m.depot).startswith(own)}


def _depot_type(conn: P4Conn, depot: str) -> str:
    same = (lambda a, b: fold_case(a) == fold_case(b)) if conn.case_insensitive else (lambda a, b: a == b)
    for r in list_depots(conn):
        if same(r["name"], depot):
            return r["type"]
    raise P4Error(f"there is no depot //{depot} on {conn.port} (or no access to it)")


def resolve_scope(conn: P4Conn, path: str, history_path: str = "") -> Scope:
    """Which path is measured and which paths' changelists count as the project's commits.

    * A stream depot: the stream holding ``path`` and every stream linked to it by parent and child, not every
      stream in the depot.
    * Otherwise: the folder above the first branch-named folder (``//depot/Game`` for ``//depot/Game/Main``). It is
      never widened to a whole depot: when that folder is the depot root, only ``path`` is read and a warning says
      so. A path with no branch-named folder is its own history.
    * ``history_path`` replaces either rule.

    On a case-insensitive server the path may be typed in any capitals; it is compared without them everywhere.
    """
    scope_path = normalize_depot_path(path)
    prefix = scope_path[:-3]
    f = fold_case if conn.case_insensitive else (lambda x: x)
    parts = prefix[2:].strip("/").split("/")
    depot = parts[0]
    warnings: list[str] = []
    if _depot_type(conn, depot) == "stream":
        streams = {s["stream"]: s for s in list_streams(conn, depot)}
        chosen = max((s for s in streams if f(prefix).startswith(f(s + "/"))), key=len, default="")
        if not chosen:
            raise P4Error(f"{scope_path} is in stream depot //{depot} but in none of its streams")
        family = _stream_family(chosen, streams)
        inner = prefix[len(chosen) + 1:]
        scope = Scope(scope_path, chosen, f"//{depot}/", [s + "/" for s in sorted(family)], [s + "/" for s in family],
                      inner, warnings=warnings)
    else:
        idx = next((i for i in range(1, len(parts)) if BRANCH_NAME.match(parts[i])), 0)
        if idx >= 2:
            root = "//" + "/".join(parts[:idx]) + "/"
            inner = "/".join(parts[idx + 1:]) + "/" if idx + 1 < len(parts) else ""
            scope = Scope(scope_path, "", root, [root], [], inner, branch_parent=root, warnings=warnings)
        else:
            if idx == 1:
                warnings.append(f"commits are read from {scope_path} only: the folder above its branch is the whole "
                                f"depot //{depot}; give a history path to count the project's other branches")
            else:
                warnings.append(f"no branch folder (Main, Dev, Release…) found in {scope_path}: commits are read from "
                                "this path only; give a history path to count other branches")
            scope = Scope(scope_path, "", prefix, [prefix], [prefix], "", warnings=warnings)
    if history_path:
        hist = path_prefix(history_path)
        scope.history_root, scope.history = hist, [hist]
        scope.warnings = [w for w in warnings if not w.startswith(("commits are read", "no branch folder"))]
        if not f(prefix).startswith(f(hist)):
            scope.warnings.append(f"the lines path {scope_path} is outside the history path {hist}...")
    scope.fold = conn.case_insensitive
    return scope


def _stream_family(chosen: str, streams: dict[str, dict[str, str]]) -> set[str]:
    """Every stream reachable from ``chosen`` through parent and child links."""
    children: dict[str, list[str]] = {}
    for name, s in streams.items():
        children.setdefault(s["parent"], []).append(name)
    seen, todo = set(), [chosen]
    while todo:
        name = todo.pop()
        if name in seen or name not in streams:
            continue
        seen.add(name)
        todo.extend(children.get(name, []))
        parent = streams[name]["parent"]
        if parent and parent != "none":
            todo.append(parent)
    return seen


_VIEW_LINE = re.compile(r'^(-?)"?(//[^"]+?)"?\s+"?([^"]*?)"?\s*$')


def resolve_view(conn: P4Conn, scope: Scope, pin: int) -> None:
    """Fill ``scope.mappings`` as the measured tree was at ``pin``: the stream's view (with its imports and
    exclusions) or, outside streams, the path itself."""
    scope.mappings = []
    if not scope.stream:
        scope.mappings = [Mapping(scope.path[:-3], "")]
        return
    try:
        spec = _first(run_marshal(conn, "stream", "-o", "-v", f"{scope.stream}@{pin}", timeout=60))
    except P4Error:
        spec = _first(run_marshal(conn, "stream", "-o", "-v", scope.stream, timeout=60))
        scope.warnings.append(f"the server could not give the stream view of {scope.stream} as of change {pin}; "
                              "its current view was used")
    limits: dict[str, int] = {}
    for key in sorted(k for k in spec if k.startswith("ChangeView")):
        depot, _, change = spec[key].rpartition("@")
        if change.isdigit() and depot.endswith("/..."):
            limits[depot[:-3]] = int(change)
    for key in sorted((k for k in spec if re.fullmatch(r"View\d+", k)), key=lambda k: int(k[4:])):
        m = _VIEW_LINE.match(spec[key].strip())
        if not m or not m.group(2).endswith("/...") or not (m.group(3) == "..." or m.group(3).endswith("/...")):
            scope.warnings.append(f"stream view line not understood and left out: {spec[key].strip()[:120]}")
            continue
        depot = m.group(2)[:-3]
        tree = "" if m.group(3) == "..." else unescape(m.group(3)[:-3])
        # The measured part of the stream: keep what lies below ``inner``, re-rooted at it.
        if scope.inner:
            inner, here = scope._f(scope.inner), scope._f(tree)
            if inner.startswith(here):
                depot, tree = depot + escape(scope.inner[len(tree):]), ""
            elif here.startswith(inner):
                tree = tree[len(scope.inner):]
            else:
                continue
        scope.mappings.append(Mapping(depot, tree, exclude=bool(m.group(1)), limit=limits.get(m.group(2)[:-3], 0)))


# --------------------------------------------------------------------------- pin and history


def _iso(epoch: str | int) -> str:
    ts = int(epoch or 0)
    # Epoch 0 is a placeholder some migrated depots carry; it is not a date.
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts > 0 else ""


def latest_change(conn: P4Conn, paths: Iterable[str], at: str = "") -> int:
    """The newest submitted changelist touching any of ``paths`` (escaped prefixes), optionally ``@at``."""
    best = 0
    for prefix in paths:
        spec = f"{prefix}...{'@' + at if at else ''}"
        for r in run_marshal(conn, "changes", "-m", "1", "-s", "submitted", spec, timeout=120):
            best = max(best, int(r.get("change", 0) or 0))
    return best


def history_changes(conn: P4Conn, scope: Scope, pin: int, timeout: int = 900,
                    log: logging.Logger | None = None) -> list[dict[str, Any]]:
    """Every submitted changelist touching the history path up to ``pin``, newest first, each once."""
    out: dict[int, dict[str, Any]] = {}
    for prefix in scope.history:
        for r in iter_marshal(conn, "changes", "-l", "-s", "submitted", f"{prefix}...@{pin}", timeout=timeout, log=log):
            if "change" not in r:
                continue
            desc = (r.get("desc") or "").strip()
            change = int(r["change"])
            out.setdefault(change, {
                "change": change, "time": int(r.get("time", "0") or 0), "user": (r.get("user") or "").strip(),
                "date": _iso(r.get("time", "0")), "desc": desc, "subject": desc.splitlines()[0] if desc else "",
            })
    return [out[k] for k in sorted(out, reverse=True)]


def _describe_files(rec: dict[str, str]) -> list[dict[str, Any]]:
    files = []
    i = 0
    while f"depotFile{i}" in rec:
        files.append({
            "depot": rec[f"depotFile{i}"], "action": rec.get(f"action{i}", ""), "type": rec.get(f"type{i}", ""),
            "rev": int(rec.get(f"rev{i}", "0") or 0), "size": int(rec.get(f"fileSize{i}", "-1") or -1),
        })
        i += 1
    return files


# Errors that hold for every command of the run, not for one batch: splitting the batch would only repeat them.
_WHOLE_RUN = re.compile(r"password|P4PASSWD|ticket|session has expired|login|connect to server failed|"
                        r"TCP (?:connect|receive|send)|SSL|trust", re.I)


def describe_files(
    conn: P4Conn, changes: list[int], timeout: float = 1800, log: logging.Logger | None = None,
    tick: Callable[[int, int, str], None] | None = None,
) -> tuple[dict[int, list[dict[str, Any]]], dict[str, list[int]]]:
    """``({change: [{depot, action, type, rev, size}]}, gaps)``, ``DESCRIBE_MAX_FILES`` files each.

    Nothing here fails the project. ``gaps`` lists the changelists without a file list: ``timed_out`` (not
    described within ``timeout``, for all of them together), ``failed`` (the server refused even that changelist
    alone, e.g. "Request too large" / maxresults: a refused batch is retried in halves first) and ``no_record``
    (asked for, but the server returned nothing for it). Login and connection errors are raised: they hold for
    every changelist."""
    deadline = time.monotonic() + timeout
    batches = [changes[i:i + DESCRIBE_BATCH] for i in range(0, len(changes), DESCRIBE_BATCH)]
    Gaps = dict[str, list[int]]

    def describe(batch: list[int]) -> tuple[dict[int, list[dict[str, Any]]], Gaps]:
        left = deadline - time.monotonic()
        if left <= 0:
            return {}, {"timed_out": batch}
        try:
            rows = run_marshal(conn, "describe", "-s", "-m", str(DESCRIBE_MAX_FILES), *map(str, batch),
                               timeout=min(600.0, left))
        except subprocess.TimeoutExpired:
            return {}, {"timed_out": batch}
        except P4Error as exc:
            if _WHOLE_RUN.search(str(exc)):
                raise
            if len(batch) == 1:
                if log is not None:
                    log.warning("p4: change %s could not be described: %s", batch[0], str(exc)[:200])
                return {}, {"failed": batch}
            half = len(batch) // 2
            (a, ga), (b, gb) = describe(batch[:half]), describe(batch[half:])
            return {**a, **b}, {k: ga.get(k, []) + gb.get(k, []) for k in {*ga, *gb}}
        got = {int(r["change"]): _describe_files(r) for r in rows if r.get("change")}
        return got, {"no_record": [c for c in batch if c not in got]}

    out: dict[int, list[dict[str, Any]]] = {}
    gaps: Gaps = {"timed_out": [], "failed": [], "no_record": []}
    with ThreadPoolExecutor(P4_PARALLEL) as pool:
        for n, (part, part_gaps) in enumerate(pool.map(describe, batches)):
            if tick is not None:
                tick(min(len(changes), n * DESCRIBE_BATCH), len(changes), "changelists")
            out.update(part)
            for key, ids in part_gaps.items():
                gaps[key].extend(ids)
            if log is not None and n and n % 50 == 0:
                log.info("p4: listed the files of %s of %s changelists", f"{n * DESCRIBE_BATCH:,}", f"{len(changes):,}")
    for key in gaps:
        gaps[key].sort(reverse=True)
    if log is not None and any(gaps.values()):
        log.warning("p4: %s of %s changelists have no file list: %s", f"{sum(map(len, gaps.values())):,}",
                    f"{len(changes):,}", ", ".join(f"{k}={len(v)}" for k, v in gaps.items() if v))
    return out, gaps


def _action_word(action: str) -> str:
    """A Perforce file action in the words the Subversion and Plastic exporters use."""
    if action in REMOVED_ACTIONS:
        return "deleted"
    if action in ("add", "branch", "move/add", "import"):
        return "added"
    return "modified"


_HEADER = re.compile(r"^Change (\d+) by ")
_FILE_HDR = re.compile(r"^==== (.+)#(\d+) \((\S+)\) ====\s*$")
_SUMMARY = re.compile(r"^(add|deleted|changed) \d+ chunks (\d+)(?: / (\d+))? lines\s*$")


def parse_describe_summary(text: str) -> dict[int, dict[str, list[int]]]:
    """``{change: {depot file: [additions, deletions]}}`` from ``p4 describe -ds`` (counts only, no diff text).

    ``changed a / b lines`` replaces a lines with b: a deletions and b additions, as a unified diff counts them."""
    out: dict[int, dict[str, list[int]]] = {}
    cur: dict[str, list[int]] | None = None
    path: str | None = None
    for line in text.splitlines():
        m = _HEADER.match(line)
        if m:
            cur, path = out.setdefault(int(m.group(1)), {}), None
            continue
        if cur is None:
            continue
        h = _FILE_HDR.match(line)
        if h:
            path = h.group(1)
            cur.setdefault(path, [0, 0])
            continue
        s = _SUMMARY.match(line)
        if s and path is not None:
            kind, a, b = s.group(1), int(s.group(2)), int(s.group(3) or 0)
            if kind == "add":
                cur[path][0] += a
            elif kind == "deleted":
                cur[path][1] += a
            else:
                cur[path][1] += a
                cur[path][0] += b
    return out


def export_commits_jsonl(
    conn: P4Conn, scope: Scope, out_path: Path, *, changes: list[dict[str, Any]],
    files_of: dict[int, list[dict[str, Any]]], is_bot: Callable[[str, str], bool], max_commits: int = 0,
    timeout: float = 1800, log: logging.Logger | None = None, write_json: Callable[[Path, Any], None] | None = None,
    details: bool = True, tick: Callable[[int, int, str], None] | None = None,
) -> tuple[int, list[dict[str, str]], dict[str, int]]:
    """One JSON object per changelist, with its full message and changed files and, with ``details``, its file
    churn: in the shape of the Subversion and Plastic exporters. Without ``details`` no line is counted and no
    file is printed: the file lists in ``files_of`` already show the merges.

    Returns ``(records written, integration changelists, line-count gaps)``. ``changes`` is newest first. Only the
    history path's files count; paths are relative to ``scope.history_root``. An integration changelist is a merge
    and carries no file list. Past ``max_commits`` only the newest changelists get line counts. A changelist without
    a file list in ``files_of`` gets none. Line counts that are not read within ``timeout`` are left at 0 and counted
    in the gaps: ``{"counted": changelists asked for, "timed_out": ..., "failed": ...}``."""
    capped = bool(details and max_commits and len(changes) > max_commits)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    budget = {"left": P4_PRINT_LIMIT, "over_budget": 0, "unreadable": 0, "not_text_or_large": 0}
    timed_out: set[int] = set()
    failed: set[int] = set()
    lock = threading.Lock()

    def scoped(change: int) -> list[dict[str, Any]]:
        return [f for f in files_of.get(change, []) if scope.in_history(f["depot"])]

    merges: list[dict[str, str]] = []
    is_merge = {c["change"]: any(f["action"] in INTEGRATION_ACTIONS for f in scoped(c["change"])) for c in changes}
    detail = [c["change"] for i, c in enumerate(changes)
              if details and (not capped or i < max_commits) and not is_merge[c["change"]] and c["change"] in files_of]

    def summary(batch: list[int]) -> dict[int, dict[str, list[int]]]:
        left = deadline - time.monotonic()
        try:
            if left <= 0:
                raise subprocess.TimeoutExpired("p4 describe", timeout)
            return parse_describe_summary(run_p4_text(conn, "describe", "-ds", *map(str, batch), timeout=min(600.0, left)))
        except subprocess.TimeoutExpired:
            with lock:
                timed_out.update(batch)
        except P4Error:
            with lock:
                failed.update(batch)
        return {}

    def lines_of(change: int, f: dict[str, Any]) -> tuple[int, int]:
        """(additions, deletions) of an added or deleted file: its text, printed, counted in memory."""
        add = f["action"] not in REMOVED_ACTIONS
        rev = f["rev"] if add else f["rev"] - 1
        if rev < 1 or not is_text_type(f["type"]) or f["size"] > P4_PRINT_MAX_BYTES:
            with lock:
                budget["not_text_or_large"] += 1
            return 0, 0
        left = deadline - time.monotonic()
        with lock:
            if left <= 0:
                timed_out.add(change)
                return 0, 0
            if budget["left"] <= 0:
                budget["over_budget"] += 1
                return 0, 0
            budget["left"] -= 1
        data = run_p4_bytes(conn, "print", "-q", f"{f['depot']}#{rev}", timeout=max(1, int(min(120.0, left))))
        if data is None or len(data) > P4_PRINT_MAX_BYTES:
            with lock:
                budget["unreadable"] += 1
            return 0, 0
        if not data or b"\x00" in data[:8000]:
            return 0, 0
        n = data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
        return (n, 0) if add else (0, n)

    counts: dict[int, dict[str, list[int]]] = {}
    with ThreadPoolExecutor(P4_PARALLEL) as pool:
        for n, part in enumerate(pool.map(summary, [detail[i:i + DESCRIBE_BATCH] for i in range(0, len(detail), DESCRIBE_BATCH)])):
            if tick is not None:
                tick(min(len(detail), n * DESCRIBE_BATCH), len(detail), "changelists counted")
            counts.update(part)
        wanted = set(detail)
        printed: dict[tuple[int, str], Any] = {}
        for c in changes:
            if c["change"] in wanted:
                for f in scoped(c["change"]):
                    if f["action"] in ("add", "delete"):
                        printed[(c["change"], f["depot"])] = pool.submit(lines_of, c["change"], f)

        count = 0
        with out_path.open("w", encoding="utf-8") as fh:
            for i, c in enumerate(changes):
                if tick is not None:
                    tick(i, len(changes), "changelists")
                name = c["user"] or "(unknown)"
                files: list[dict[str, Any]] = []
                if is_merge[c["change"]]:
                    merges.append({"sha": str(c["change"]), "date": c["date"], "author": game_metrics.hide_email(name), "subject": c["subject"],
                                   "kind": "integration"})
                elif c["change"] in wanted:
                    diff = counts.get(c["change"], {})
                    for f in scoped(c["change"]):
                        rel = unescape(f["depot"][len(scope.history_root):])
                        fut = printed.get((c["change"], f["depot"]))
                        if fut is not None:
                            add, dele = fut.result()
                        elif f["action"] in NO_LINE_ACTIONS:
                            add = dele = 0
                        else:
                            add, dele = diff.get(f["depot"], (0, 0))
                        files.append({"path": rel, "additions": add, "deletions": dele})
                    files.sort(key=lambda x: x["path"])
                record = {
                    "sha": str(c["change"]), "author_name": game_metrics.hide_email(name), "author_email": "", "author_date": c["date"],
                    "subject": c["subject"], "message": c["desc"], "is_bot": bool(is_bot(name, "")),
                }
                changed = [{"path": unescape(f["depot"][len(scope.history_root):]), "action": _action_word(f["action"])}
                           for f in scoped(c["change"])]
                record.update(files_changed=len(changed), changed_files=sorted(changed, key=lambda x: x["path"]))
                if details:
                    record.update(files=files, additions=sum(f["additions"] for f in files),
                                  deletions=sum(f["deletions"] for f in files))
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                count += 1

    meta = {
        "total_commits": len(changes),
        "detail_commits_exported": 0 if not details else min(len(changes), max_commits) if capped else len(changes),
        "capped": capped, "detail_limit": max_commits or None,
        "files_over_print_budget": budget["over_budget"], "files_unreadable": budget["unreadable"],
        "added_or_deleted_files_not_counted": budget["not_text_or_large"],
        "changelists_without_file_list": sum(1 for c in changes if c["change"] not in files_of),
        "changelists_line_counts_timed_out": len(timed_out),
        "changelists_describe_failed": len(failed),
        "note": (
            "Line counts of edited files come from `p4 describe -ds` (counts only). Added and deleted files are "
            "counted with `p4 print` when they are text and under P4_PRINT_MAX_BYTES. Integration changelists are "
            "merges and carry no file list."
        ),
    }
    if (capped or budget["over_budget"] or budget["unreadable"] or timed_out or failed
            or meta["changelists_without_file_list"]):
        if log is not None:
            log.warning("commits.jsonl: %s", json.dumps(meta))
        if write_json is not None:
            write_json(out_path.parent / "commits_detail_meta.json", meta)
    return count, merges, {"counted": len(detail), "timed_out": len(timed_out), "failed": len(failed)}


# --------------------------------------------------------------------------- files at the pin


@dataclass
class FileRev:
    depot: str  # escaped
    rev: int
    change: int
    time: int
    type: str
    size: int = -1
    synced: str = ""  # where ``p4 sync`` puts it, relative to the tree, when that is not its tree path


_TOO_LARGE = re.compile(r"too large|maxresults|maxscanrows|maxlocktime|snapshot|over \d+ (?:rows|files)", re.I)


def _listing(conn: P4Conn, cmd: tuple[str, ...], prefix: str, rev: str, timeout: int) -> list[dict[str, str]]:
    """``p4 <cmd> prefix...rev``; when the server says the answer is too large, the same folder by folder."""
    try:
        return run_marshal(conn, *cmd, f"{prefix}...{rev}", timeout=timeout)
    except P4Error as exc:
        if not _TOO_LARGE.search(str(exc)):
            raise
    rows = run_marshal(conn, *cmd, f"{prefix}*{rev}", timeout=timeout)
    for d in run_marshal(conn, "dirs", f"{prefix}*{rev}", timeout=timeout):
        if d.get("dir"):
            rows.extend(_listing(conn, cmd, d["dir"] + "/", rev, timeout))
    return rows


def list_files(
    conn: P4Conn, scope: Scope, at: str, timeout: int = 900, sizes: bool = True, report: dict[str, int] | None = None,
) -> dict[str, FileRev]:
    """``{tree path: FileRev}`` of every file in the measured view ``@at`` (a changelist or a workspace name).

    Deleted files are left out. A numeric ``at`` is capped by an import's own changelist. Sizes come from
    ``p4 sizes`` at the same revision. On a case-insensitive server every folder is spelled one way
    (``canonical_case``); ``FileRev.synced`` keeps the spelling ``p4 sync`` writes.

    ``report`` is filled with what happened to every file the server listed: ``listed``, ``kept``, ``excluded`` (by
    an exclusion line of the stream view: expected), ``no_view_line`` (matches no line of the view), ``same_path``
    (another file already has its tree path) and ``other_line`` (decided by a view line that did not list it)."""
    out: dict[str, FileRev] = {}
    taken: dict[str, str] = {}  # folded tree path -> tree path, to find two files with one path
    seen: set[str] = set()
    placed: set[str] = set()
    excluded: set[str] = set()
    unplaced: set[str] = set()
    clashes: set[str] = set()
    for index, m in enumerate(scope.mappings):
        if m.exclude:
            continue
        rev = f"@{min(m.limit, int(at))}" if (m.limit and at.isdigit()) else f"@{at}"
        args = ("files", "-e") if at.isdigit() else ("files",)
        rows = _listing(conn, args, m.depot, rev, timeout)
        size_of = {}
        if sizes:
            size_of = {r["depotFile"]: int(r.get("fileSize", "-1") or -1)
                       for r in _listing(conn, ("sizes",), m.depot, rev, timeout) if r.get("depotFile")}
        for r in rows:
            depot = r.get("depotFile", "")
            if not depot or r.get("action", "") in REMOVED_ACTIONS:
                continue
            seen.add(depot)
            # Only the view line that decides for this file (a later line overrides an earlier one).
            winner = scope.mapping_for(depot)
            if winner < 0:
                unplaced.add(depot)
                continue
            if winner != index:
                if scope.mappings[winner].exclude:
                    excluded.add(depot)
                continue
            tree = scope.to_tree(depot)
            if tree is None:
                unplaced.add(depot)
                continue
            key = scope._f(tree)
            if key in taken:
                if out[taken[key]].depot != depot:
                    clashes.add(depot)
                continue
            taken[key] = tree
            placed.add(depot)
            out[tree] = FileRev(depot, int(r.get("rev", 0) or 0), int(r.get("change", 0) or 0),
                                int(r.get("time", 0) or 0), r.get("type", ""), size_of.get(depot, -1))
    if scope.fold:
        spelled = canonical_case(out)
        out = {spelled[t]: FileRev(**{**f.__dict__, "synced": t if spelled[t] != t else ""}) for t, f in out.items()}
    if report is not None:
        accounted = placed | excluded | unplaced | clashes
        report.update(listed=len(seen), kept=len(out), excluded=len(excluded - placed),
                      no_view_line=len(unplaced - placed), same_path=len(clashes - placed),
                      other_line=len(seen - accounted))
    return out


def listing_problems(path: str, pin: int, report: dict[str, int], fold: bool) -> list[str]:
    """Warnings for files of the lines path that are not in the measured tree. Raises P4Error when none are left:
    a project with no files is never measured as zero lines."""
    listed, kept = report.get("listed", 0), report.get("kept", 0)
    if not kept:
        if not listed:
            hint = "" if fold else "; paths on this server are case-sensitive, so check the capitals"
            raise P4Error(f"there are no files in {path} at change {pin}{hint}")
        raise P4Error(f"{path} has {listed:,} files at change {pin}, but none of them could be placed in the "
                      f"measured tree ({report.get('excluded', 0):,} excluded by the stream view, "
                      f"{report.get('no_view_line', 0):,} matching no line of the view)")
    reasons = [f"{report[k]:,} {text}" for k, text in (
        ("no_view_line", "matched no line of the view"), ("same_path", "had the same path as another file"),
        ("other_line", "were not listed by the view line that decides for them")) if report.get(k)]
    if not reasons:
        return []
    left_out = sum(report.get(k, 0) for k in ("no_view_line", "same_path", "other_line"))
    return [f"{left_out:,} of the {listed:,} files of {path} at change {pin} were left out of the measured tree: "
            + ", ".join(reasons)]


def change_details(conn: P4Conn, changes: Iterable[int]) -> dict[int, dict[str, Any]]:
    """``{change: {"user", "date"}}`` for changelists that are not in the history (stream imports)."""
    ids = sorted(set(changes))
    out: dict[int, dict[str, Any]] = {}
    for i in range(0, len(ids), DESCRIBE_BATCH):
        for r in run_marshal(conn, "describe", "-s", "-m", "1", *map(str, ids[i:i + DESCRIBE_BATCH]), timeout=300):
            if r.get("change"):
                out[int(r["change"])] = {"user": (r.get("user") or "").strip(), "date": _iso(r.get("time", "0"))}
    return out


def annotate(conn: P4Conn, file: FileRev, follow_integrations: bool, timeout: int = 300) -> list[int]:
    """The changelist of each line of ``file``. Whitespace-only changes are ignored.

    ``p4 annotate`` always sends the line text with the number: only the number is kept, in memory."""
    flags = ["-c", "-dw", "-q", *(["-I"] if follow_integrations else [])]
    rows = run_marshal(conn, "annotate", *flags, f"{file.depot}#{file.rev}", timeout=timeout)
    out = []
    for r in rows:
        if "lower" in r:
            out.append(int(r["lower"]))
    if not out and file.size:
        raise P4Error("p4 annotate gave no lines (binary file?)")
    return out


def blame(conn: P4Conn, file: FileRev, known: set[int], timeout: int = 300) -> list[int]:
    """Who wrote each line: ``annotate -I`` follows integrations, so a merged line belongs to the change that wrote
    it on its branch. A line whose change is outside the history (an integration from elsewhere) takes the plain
    ``annotate -c`` change instead, the integration into this branch, so that it has a date."""
    followed = annotate(conn, file, True, timeout)
    if all(c in known for c in followed):
        return followed
    plain = annotate(conn, file, False, timeout)
    if len(plain) != len(followed):
        return plain
    return [f if f in known else p for f, p in zip(followed, plain)]


# --------------------------------------------------------------------------- local workspace


def resolve_local_tree(depot_path: str, root: str | Path | None = None, overrides: dict[str, str] | None = None) -> Path:
    """The folder that already holds this depot path on this machine (a synced workspace), so nothing is downloaded.

    ``overrides`` maps a depot path to its folder exactly. Otherwise ``root`` is a workspace root and the folder is
    ``ROOT/<path under the depot>`` or ``ROOT/<depot>/<path under the depot>``. Raises P4Error, naming every place
    tried, when nothing is found: a run that asked for a local tree must never silently fall back to a download."""
    scope = normalize_depot_path(depot_path)
    for key, folder in (overrides or {}).items():
        if normalize_depot_path(key) == scope:
            p = Path(folder).expanduser()
            if not p.is_dir():
                raise P4Error(f"local folder for {scope} not found: {p}")
            return p
    if not root:
        raise P4Error(f"no local folder given for {scope}")
    parts = path_prefix(scope)[2:].rstrip("/").split("/")
    depot, rest = parts[0], parts[1:]
    base = Path(root).expanduser()
    tried: list[Path] = []
    for cand in (base.joinpath(*rest), base.joinpath(depot, *rest)):
        tried.append(cand)
        if cand.is_dir() and any(cand.iterdir()):
            return cand
    raise P4Error(f"no local folder for {scope}; looked in: " + ", ".join(str(t) for t in tried))


def compare_revisions(at_pin: dict[str, FileRev], in_workspace: dict[str, FileRev], fold: bool = False) -> dict[str, int]:
    """How a workspace's have list differs from the files at the pin (by depot path's tree path, without capitals
    when ``fold``)."""
    if fold:
        at_pin = {fold_case(k): v for k, v in at_pin.items()}
        in_workspace = {fold_case(k): v for k, v in in_workspace.items()}
    return {
        "other_revision": sum(1 for p, f in at_pin.items() if p in in_workspace and in_workspace[p].rev != f.rev),
        "missing": sum(1 for p in at_pin if p not in in_workspace),
        "extra": sum(1 for p in in_workspace if p not in at_pin),
    }


def compare_sizes(tree: Path, at_pin: dict[str, FileRev]) -> dict[str, int]:
    """Without a workspace name: compare names and sizes of the local files with the pin.

    A text file may have Windows line endings locally (the server stores LF): its size is compared without the CRs.
    Unicode, UTF-16 and keyword-expanded files change size on the way, so they are only checked for presence."""
    out = {"missing": 0, "size_differs": 0, "not_size_checked": 0, "checked": 0}
    for rel, f in at_pin.items():
        path = tree / rel
        try:
            size = path.stat().st_size
        except OSError:
            out["missing"] += 1
            continue
        base, _, mods = f.type.partition("+")
        if f.size < 0 or base in {"unicode", "utf16", "xunicode", "xutf16", "ktext", "kxtext"} or "k" in mods:
            out["not_size_checked"] += 1
            continue
        out["checked"] += 1
        if size == f.size:
            continue
        if is_text_type(f.type):
            try:
                if size - path.read_bytes().count(b"\r\n") == f.size:
                    continue
            except OSError:
                pass
        out["size_differs"] += 1
    return out


def tree_stats(tree: Path) -> tuple[int, int]:
    """``(files, bytes)`` on disk, ignoring Perforce's own dotfiles (``.p4config``, ``.p4ignore``)."""
    files = size = 0
    for root, dirs, names in os.walk(tree):
        dirs[:] = [d for d in dirs if not d.startswith(".p4")]
        for name in names:
            if name.startswith(".p4"):
                continue
            try:
                size += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
            files += 1
    return files, size


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


# --------------------------------------------------------------------------- download


def _force_rmtree(path: Path) -> None:
    """``p4 sync`` can leave files read-only; remove regardless."""

    def onerror(func: Callable[..., Any], p: str, _exc: Any) -> None:
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(p)

    shutil.rmtree(path, onerror=onerror)


def _delete_client(conn: P4Conn, client: str) -> bool:
    try:
        run_p4_text(conn, "client", "-d", client, timeout=60)
    except (P4Error, subprocess.TimeoutExpired):
        return False
    with _OWN_LOCK:
        _OWN_CLIENTS.discard(client)
    return True


_LEFT_BEHIND: list[tuple[P4Conn, str]] = []


@atexit.register
def _delete_leftover_clients() -> None:
    """A run stopped in the middle of a download still removes its temporary clients."""
    for conn, client in list(_LEFT_BEHIND):
        if client in _OWN_CLIENTS:
            _delete_client(conn, client)


def download(
    conn: P4Conn, scope: Scope, files: dict[str, FileRev], dest: Path, wanted: Iterable[str],
    log: logging.Logger | None = None, timeout: int = 3600, progress_every: float = 20.0,
) -> dict[str, Any]:
    """Download the ``wanted`` tree paths of ``files`` at their exact revisions through a temporary client, and leave
    an empty placeholder for every other file, so the tree has every name of the project but not the bytes of
    what is not needed. ``dest`` is scratch (the caller deletes it). The temporary client is always deleted;
    ``sync -p`` keeps the server from recording what it holds. ``progress_every`` 0: no progress lines of its own."""
    if dest.exists():
        _force_rmtree(dest)
    dest.mkdir(parents=True)
    wanted = sorted(set(wanted) & set(files))
    client = f"{conn.client_prefix}{CLIENT_STEM}{uuid.uuid4().hex[:12]}"
    view = []
    for m in scope.mappings:
        tree = escape(m.tree)
        view.append(f'\t{"-" if m.exclude else ""}"{m.depot}..." "//{client}/{tree}..."')
    spec = (
        f"Client: {client}\nOwner: {conn.user}\nHost:\nRoot: {dest}\n"
        "Description:\n\tTemporary read-only download by the LH2 game profiler; deleted when it ends.\n"
        "Options: allwrite noclobber nocompress unlocked nomodtime normdir\n"
        "SubmitOptions: leaveunchanged\nLineEnd: unix\nView:\n" + "\n".join(view) + "\n"
    )
    stats = {
        "files": len(files), "bytes": sum(max(f.size, 0) for f in files.values()),
        "downloaded_files": len(wanted), "downloaded_bytes": sum(max(files[p].size, 0) for p in wanted),
        "client": client, "client_deleted": False,
    }
    stats["placeholder_files"] = stats["files"] - stats["downloaded_files"]
    stats["placeholder_bytes"] = stats["bytes"] - stats["downloaded_bytes"]
    stop = threading.Event()
    with _OWN_LOCK:
        _OWN_CLIENTS.add(client)
        _LEFT_BEHIND.append((conn, client))
    try:
        run_p4_text(conn, "client", "-i", stdin=spec, timeout=60)
        if log is not None:
            log.info("p4 %s: downloading %s of %s files (%s of %s) through the temporary client %s; the rest are "
                     "binary or asset files, left as empty placeholders", scope.path, f"{len(wanted):,}",
                     f"{len(files):,}", human_bytes(stats["downloaded_bytes"]), human_bytes(stats["bytes"]), client)

        def report() -> None:
            started = time.monotonic()
            while not stop.wait(progress_every):
                done_files, done_bytes = tree_stats(dest)
                if log is not None:
                    log.info("p4 %s: downloaded %s files / %s after %ds", scope.path, f"{done_files:,}",
                             human_bytes(done_bytes), int(time.monotonic() - started))

        if progress_every > 0:
            threading.Thread(target=report, daemon=True).start()
        deadline = time.monotonic() + timeout
        with tempfile.TemporaryDirectory(prefix="p4-list-") as tmp:
            for i in range(0, len(wanted), SYNC_BATCH):
                listing = Path(tmp) / "files.txt"
                listing.write_text("".join(f"{files[p].depot}#{files[p].rev}\n" for p in wanted[i:i + SYNC_BATCH]),
                                   encoding="utf-8")
                left = max(1, int(deadline - time.monotonic()))
                for _ in iter_marshal(conn, "sync", "-p", "-q", client=client, xfile=str(listing), timeout=left, log=log):
                    pass
        # On a case-insensitive server ``p4 sync`` writes each file with its own stored capitals, so one folder can
        # arrive as several: move each file to its tree path, where every folder is spelled one way.
        moved = False
        for rel in wanted:
            src_rel = files[rel].synced
            if not src_rel or src_rel == rel:
                continue
            src, dst = dest / src_rel, dest / rel
            if src.exists() and not (dst.exists() and os.path.samefile(src, dst)):
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dst)
                moved = True
        if moved:
            for root, _dirs, _names in sorted(os.walk(dest), key=lambda w: -len(w[0])):
                if root != str(dest) and not os.listdir(root):
                    os.rmdir(root)
        keep = set(wanted)
        for rel in files:
            if rel in keep:
                continue
            path = dest / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        missing = [p for p in wanted if not (dest / p).exists()]
        if missing:
            raise P4Error(f"{len(missing)} files were not downloaded (no read access to them?)")
        return stats
    finally:
        stop.set()
        stats["client_deleted"] = _delete_client(conn, client)
        if not stats["client_deleted"] and log is not None:
            log.warning("p4: the temporary client %s could not be deleted; ask the Perforce admin to remove it", client)


def user_accounts(conn: P4Conn, timeout: int = 120) -> tuple[set[str], dict[str, str], str]:
    """From one ``p4 users -a``: the accounts whose server type is service or operator (not people, whatever their
    name), and the Email of every account, keyed by the user name in lower case. When the list cannot be read (the
    login may not, or the server is too slow), neither, and a warning: the name rules still apply, names are not
    joined by email, and the project goes on."""
    found = "service and operator accounts are only found by their names, and names are not joined by email"
    try:
        machines, emails = set(), {}
        for r in iter_marshal(conn, "users", "-a", timeout=timeout):
            user = r.get("User", "")
            if not user:
                continue
            if (r.get("Type") or "").lower() in NON_PERSON_TYPES:
                machines.add(user)
            if r.get("Email"):
                emails[user.casefold()] = r["Email"]
        return machines, emails, ""
    except P4Error:
        return set(), {}, f"the login may not list the server's user accounts, so {found}"
    except subprocess.TimeoutExpired:
        return set(), {}, f"listing the server's user accounts took too long, so {found}"
