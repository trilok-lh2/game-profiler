"""Reads history, files and line authorship of one Plastic SCM (Unity Version Control) repository with ``cm``.

Every call names the repository explicitly (``repo@host:8087``). Only change metadata and line counts are returned, never
file contents.

Credentials. ``cm`` has no way to read a password from the environment, so a run configures a private client config
(``cm configure --clientconf``) under a throw-away ``HOME`` and deletes it at the end. The password is on that one command
line for a moment; it never goes into repos.json, logs or the archive. With no password the user's own configured ``cm``
client is used unchanged.

Line counts. ``cm diff cs:N`` lists the changed items; lines come from ``cm diffmetrics`` for a changed file and ``cm cat``
for an added or removed text file, bounded by ``PLASTIC_LINES_LIMIT`` files and ``PLASTIC_CAT_MAX_BYTES`` per file. The
destination of a merge link is a merge and carries no file list.

Checked against a live 11.0.16 server with user/password login. ``cm`` prints dates in this computer's time zone, so they
are asked for with their offset and stored as UTC.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import game_metrics
import profiler_config as config

PLASTIC_LINES_LIMIT = config.integer("PLASTIC_LINES_LIMIT", 50000, minimum=0)
PLASTIC_CAT_MAX_BYTES = config.integer("PLASTIC_CAT_MAX_BYTES", 2 * 1024 * 1024, minimum=0)
LINES_WORKERS = 8
LOG_CHANGESETS = 2000  # changesets per `cm log` call, so one answer stays small on a large repository
ACTIONS = {"A": "added", "C": "modified", "D": "deleted", "M": "moved"}
DATE_FORMAT = "yyyy-MM-ddTHH:mm:sszzz"
# Field / record separators for ``--format`` (comments can hold tabs and newlines).
FS = "\x1f"
RS = "\x1e"


class PlasticError(RuntimeError):
    """A cm command failed; the message is safe to show (no credentials in it)."""


@dataclass
class PlasticConn:
    """How to reach one Plastic server. ``password`` empty means: use the user's own cm client config."""

    server: str  # host:port, or an org@cloud name
    user: str = ""
    password: str = field(default="", repr=False)
    workingmode: str = "UPWorkingMode"
    home: str = ""  # private HOME created by ``connect``

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.home:
            env["HOME"] = self.home
        return env

    def spec(self, repo: str) -> str:
        return f"{repo}@{self.server}"

    def label(self) -> str:
        return f"{self.user or 'default'}@{self.server}"


def cm_available() -> bool:
    return shutil.which("cm") is not None


def _scrub(conn: PlasticConn, text: str) -> str:
    return text.replace(conn.password, "***") if conn.password else text


def slug_for(repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", repo).strip("-") or "repo"


# --------------------------------------------------------------------------- running cm


def run_cm(conn: PlasticConn, *args: str, timeout: int = 300, check: bool = True, binary: bool = False) -> Any:
    proc = subprocess.run(["cm", *args], capture_output=True, timeout=timeout, env=conn.env())
    if proc.returncode != 0 and check:
        msg = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
        raise PlasticError(f"cm {args[0] if args else ''} failed: {_scrub(conn, msg)[:300]}")
    return proc.stdout if binary else proc.stdout.decode("utf-8", "replace")


def find_records(conn: PlasticConn, obj: str, repo: str, fields: list[str], where: str = "", timeout: int = 900) -> Iterator[list[str]]:
    """``cm find <obj> … --format`` as lists of field values, one per object."""
    fmt = FS.join("{%s}" % f for f in fields) + RS
    args = ["find", obj]
    if where:
        args.append(f"where {where}")
    args += [f"on repository '{conn.spec(repo)}'", f"--format={fmt}", f"--dateformat={DATE_FORMAT}", "--nototal"]
    out = run_cm(conn, *args, timeout=timeout)
    for rec in out.split(RS):
        rec = rec.strip("\r\n")
        if not rec.strip():
            continue
        parts = rec.split(FS)
        if len(parts) == len(fields):
            yield parts


# --------------------------------------------------------------------------- connect


def connect(conn: PlasticConn, log: logging.Logger | None = None) -> None:
    """Configure a private client when a password was given, then prove the server answers."""
    if not cm_available():
        raise PlasticError("`cm` is not installed (Unity Version Control command-line client)")
    if conn.password:
        conn.home = tempfile.mkdtemp(prefix="datalabs-plastic-")
        conf_dir = Path(conn.home, ".plastic4")
        conf_dir.mkdir(mode=0o700)
        args = ["configure", "--language=en", f"--workingmode={conn.workingmode}", f"--user={conn.user}",
                f"--password={conn.password}", f"--server={conn.server}", f"--clientconf={conf_dir / 'client.conf'}"]
        run_cm(conn, *args, timeout=60)
    try:
        run_cm(conn, "repository", "list", conn.server, timeout=60)
    except PlasticError as exc:
        close(conn)
        raise PlasticError(f"cannot list repositories on {conn.server}: {exc}") from exc


def close(conn: PlasticConn) -> None:
    if conn.home:
        shutil.rmtree(conn.home, ignore_errors=True)
        conn.home = ""


def list_repositories(conn: PlasticConn) -> list[str]:
    out = run_cm(conn, "repository", "list", conn.server, "--format={repname}", timeout=60)
    names = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return sorted(n for n in names if not n.lower().startswith(("listing", "total")))


# --------------------------------------------------------------------------- history


def _iso(value: str) -> str:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%dT%H:%M:%S%z").astimezone(timezone.utc).isoformat()
    except ValueError:
        return ""


def identity(owner: str) -> tuple[str, str]:
    owner = owner.strip()
    return owner, owner if "@" in owner else ""


def iter_changesets(conn: PlasticConn, repo: str, timeout: int = 900) -> Iterator[dict[str, Any]]:
    """Every changeset on every branch, newest first."""
    rows = []
    for cid, parent, owner, date, branch, comment in find_records(
        conn, "changeset", repo, ["changesetid", "parent", "owner", "date", "branch", "comment"], timeout=timeout
    ):
        try:
            n = int(cid)
        except ValueError:
            continue
        comment = comment.strip()
        rows.append({
            "change": n, "parent": parent.strip(), "user": owner.strip(), "date": _iso(date), "branch": branch.strip(),
            "desc": comment, "subject": comment.splitlines()[0] if comment else "",
        })
    rows.sort(key=lambda r: -r["change"])
    yield from rows


def changed_files(
    conn: PlasticConn, repo: str, changes: list[dict[str, Any]], timeout: int = 900,
    tick: Callable[[int, int, str], None] | None = None,
) -> dict[int, list[dict[str, str]]]:
    """``{changeset: [{"path", "action"}]}`` from ``cm log``, which lists many changesets in one answer.

    The log does not say what is a folder: paths with something below them are taken for one and left out."""
    ids = sorted(c["change"] for c in changes)
    found: dict[int, dict[str, str]] = {}
    before = 0
    for i in range(0, len(ids), LOG_CHANGESETS):
        if tick is not None:
            tick(i, len(ids), "commits")
        last = ids[min(i + LOG_CHANGESETS, len(ids)) - 1]
        text = run_cm(
            conn, "log", f"cs:{last}@{conn.spec(repo)}", f"--from=cs:{before}@{conn.spec(repo)}", "--allbranches",
            "--repositorypaths", f"--csformat={RS}{{changesetid}}{{items}}", f"--itemformat={FS}{{shortstatus}}{{path}}",
            timeout=timeout)
        for record in text.split(RS)[1:]:
            number, *items = record.split(FS)
            if number.strip().isdigit():
                files = found.setdefault(int(number), {})
                for item in items:
                    files.setdefault(item[1:].strip("\r\n").lstrip("/"), ACTIONS.get(item[:1], item[:1]))
        before = last
    if ids and not found:
        raise PlasticError("cm log listed no changesets")
    folders = {path[:i] for files in found.values() for path in files for i, ch in enumerate(path) if ch == "/"} | {""}
    return {n: [{"path": p, "action": a} for p, a in sorted(files.items()) if p not in folders] for n, files in found.items()}


def merge_destinations(conn: PlasticConn, repo: str, timeout: int = 900) -> set[int]:
    """Changeset ids that are the destination of a merge link."""
    out: set[int] = set()
    try:
        for (dst,) in find_records(conn, "merge", repo, ["dstchangeset"], timeout=timeout):
            if dst.strip().isdigit():
                out.add(int(dst))
    except PlasticError:
        pass
    return out


def review_count(conn: PlasticConn, repo: str, timeout: int = 900) -> int:
    """Code reviews of the repository, whatever their status. Raises when the server cannot list them."""
    return sum(1 for (number,) in find_records(conn, "review", repo, ["id"], timeout=timeout) if number.strip())


def main_branch(conn: PlasticConn, repo: str) -> str:
    """The branch of changeset 0: the repository's main branch (``main`` or ``/main``)."""
    for (branch,) in find_records(conn, "changeset", repo, ["branch"], where="changesetid = 0"):
        if branch.strip():
            return branch.strip()
    return "main"


# --------------------------------------------------------------------------- per-changeset churn

_DIFF_FIELDS = ["status", "type", "revid", "parentrevid", "path", "srccmpath"]


def _unquote(path: str) -> str:
    """``cm diff`` prints paths as ``"/Assets/a.cs"``."""
    path = path.strip()
    return (path[1:-1] if len(path) > 1 and path[0] == path[-1] == '"' else path).lstrip("/\\")


def _path_before(path: str, moves: dict[str, str]) -> str:
    """Where ``path`` was before the changeset moved it or a folder above it."""
    for new in sorted(moves, key=len, reverse=True):
        if path == new or path.startswith(new + "/"):
            return moves[new] + path[len(new):]
    return path


def changeset_items(conn: PlasticConn, repo: str, cs: int) -> list[dict[str, Any]]:
    """Items changed by one changeset vs its parent (directories dropped). ``old_path`` is the path in the parent."""
    fmt = FS.join("{%s}" % f for f in _DIFF_FIELDS) + RS
    out = run_cm(conn, "diff", f"cs:{cs}@{conn.spec(repo)}", f"--format={fmt}", timeout=600)
    items, moves = [], {}
    for rec in out.split(RS):
        parts = rec.strip("\r\n").split(FS)
        if len(parts) != len(_DIFF_FIELDS):
            continue
        status, typ, revid, parent = (p.strip() for p in parts[:4])
        path, source = _unquote(parts[4]), _unquote(parts[5])
        if status == "M" and path and source:
            moves[path] = source
        if typ == "D" or not path:
            continue
        items.append({"status": status, "type": typ, "revid": revid, "parentrevid": parent, "path": path})
    # A file that was moved and edited is listed twice, as M and as C.
    edited = {it["path"] for it in items if it["status"] == "C"}
    items = [it for it in items if it["status"] != "M" or it["path"] not in edited]
    for it in items:
        it["old_path"] = _path_before(it["path"], moves)
    return items


def export_commits_jsonl(
    conn: PlasticConn, repo: str, out_path: Path, *, changes: list[dict[str, Any]], merges: set[int],
    is_bot: Callable[[str, str], bool], max_commits: int = 0, timeout: int = 1800,
    log: logging.Logger | None = None, write_json: Callable[[Path, Any], None] | None = None, details: bool = True,
    tick: Callable[[int, int, str], None] | None = None, changed: dict[int, list[dict[str, str]]] | None = None,
) -> tuple[int, list[dict[str, str]]]:
    """One JSON object per changeset, with its full message and, with ``details``, its file churn.

    Returns ``(records written, merge changesets)``. ``changes`` is newest first; past ``max_commits``
    only the newest changesets get per-file churn.
    """
    capped = bool(details and max_commits and len(changes) > max_commits)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    budget = {"left": PLASTIC_LINES_LIMIT, "skipped": 0, "unreadable": 0, "diff_failed": 0}
    merge_rows: list[dict[str, str]] = []
    deadline = time.monotonic() + timeout
    spec = conn.spec(repo)

    def is_binary(data: bytes) -> bool:
        return b"\x00" in data[:8000]

    def count_lines(item: dict[str, Any], change: int, parent: str) -> tuple[int, int]:
        if budget["left"] <= 0:
            budget["skipped"] += 1
            return 0, 0
        budget["left"] -= 1
        if item["type"] == "B":
            return 0, 0
        status = item["status"]
        try:
            if status == "C" and item["parentrevid"] not in ("", "-1"):
                out = run_cm(
                    conn, "diffmetrics", f"serverpath:/{item['old_path']}#cs:{parent}@{spec}",
                    f"serverpath:/{item['path']}#cs:{change}@{spec}",
                    f"--format={{0}}{FS}{{1}}{FS}{{2}}", timeout=120,
                )
                changed, added, deleted = (int(x) for x in out.strip().split(FS))
                return changed + added, changed + deleted
            if status in ("A", "D"):
                rev = item["revid"]  # for a deleted file: the revision that was deleted
                if rev in ("", "-1"):
                    return 0, 0
                data = run_cm(conn, "cat", f"revid:{rev}@{spec}", timeout=120, binary=True)
                if len(data) > PLASTIC_CAT_MAX_BYTES:
                    budget["unreadable"] += 1
                    return 0, 0
                if not data or is_binary(data):
                    return 0, 0
                n = data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
                return (n, 0) if status == "A" else (0, n)
        except (PlasticError, subprocess.TimeoutExpired, ValueError):
            budget["unreadable"] += 1
        return 0, 0

    count = 0
    with out_path.open("w", encoding="utf-8") as fh, ThreadPoolExecutor(LINES_WORKERS) as pool:
        for i, c in enumerate(changes):
            if time.monotonic() > deadline:
                raise subprocess.TimeoutExpired("cm diff", timeout)
            if tick is not None:
                tick(i, len(changes), "commits")
            name, email = identity(c["user"])
            is_merge = c["change"] in merges
            if is_merge:
                merge_rows.append({"sha": str(c["change"]), "date": c["date"], "author": game_metrics.hide_email(name),
                                   "subject": c["subject"], "kind": "merge"})
            files: list[dict[str, Any]] = []
            if details and not is_merge and (not capped or i < max_commits):
                try:
                    items = changeset_items(conn, repo, c["change"])
                except PlasticError:
                    items = []
                    budget["diff_failed"] += 1
                futures = [(it, pool.submit(count_lines, it, c["change"], c["parent"])) for it in items if it["status"] != "M"]
                files = [{"path": it["path"], "additions": 0, "deletions": 0} for it in items if it["status"] == "M"]
                for it, fut in futures:
                    add, dele = fut.result()
                    files.append({"path": it["path"], "additions": add, "deletions": dele})
                files.sort(key=lambda x: x["path"])
            record = {
                "sha": str(c["change"]), "author_name": game_metrics.hide_email(name), "author_email": "", "author_date": c["date"],
                "subject": c["subject"], "message": c["desc"], "is_bot": bool(is_bot(name, email)),
            }
            if changed and c["change"] in changed:
                record.update(files_changed=len(changed[c["change"]]), changed_files=changed[c["change"]])
            if details:
                record.update(files=files, additions=sum(f["additions"] for f in files),
                              deletions=sum(f["deletions"] for f in files))
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            count += 1

    meta = {
        "total_commits": len(changes),
        "detail_commits_exported": min(len(changes), max_commits) if capped else len(changes),
        "capped": capped, "detail_limit": max_commits or None,
        "files_over_budget": budget["skipped"], "files_unreadable_or_too_large": budget["unreadable"],
        "changesets_diff_failed": budget["diff_failed"],
        "note": (
            "Plastic line counts: cm diffmetrics for changed files (changed+added / changed+deleted), cm cat for "
            "added/removed text files, bounded by PLASTIC_LINES_LIMIT / PLASTIC_CAT_MAX_BYTES. Merge changesets "
            "carry no file list."
        ),
    }
    if capped or budget["skipped"] or budget["unreadable"] or budget["diff_failed"]:
        if log is not None:
            log.warning("commits.jsonl: %s", json.dumps(meta))
        if write_json is not None:
            write_json(out_path.parent / "commits_detail_meta.json", meta)
    return count, merge_rows


# --------------------------------------------------------------------------- working tree


def resolve_local_tree(repo: str, root: str | Path | None = None, overrides: dict[str, str] | None = None) -> Path:
    """The existing workspace folder for ``repo`` (``ROOT/<repo>``); never falls back to a download."""
    if (overrides or {}).get(repo):
        p = Path(overrides[repo]).expanduser()
        if not p.is_dir():
            raise PlasticError(f"local folder for {repo} not found: {p}")
        return p
    if not root:
        raise PlasticError(f"no local folder given for {repo}")
    cand = Path(root).expanduser() / repo
    if cand.is_dir() and any(cand.iterdir()):
        return cand
    raise PlasticError(f"no local folder for {repo}; looked in: {cand}")


def tree_stats(tree: Path) -> tuple[int, int]:
    """``(files, bytes)`` on disk, ignoring Plastic's own metadata (``.plastic``, ``.plastic4``, ``ignore.conf``)."""
    files = size = 0
    for root, dirs, names in os.walk(tree):
        dirs[:] = [d for d in dirs if not d.startswith(".plastic")]
        for name in names:
            if name.startswith(".plastic") or name == "ignore.conf":
                continue
            try:
                size += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
            files += 1
    return files, size


def sync_working_tree(
    conn: PlasticConn, repo: str, dest: Path, log: logging.Logger | None = None, timeout: int = 3600,
    changeset: int | None = None,
) -> int:
    """Download the main branch head (or ``changeset``) into ``dest`` through a throw-away workspace; returns the
    file count.

    ``dest`` is scratch (the caller deletes it). The workspace registration is always removed."""
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    wk = f"datalabs-{uuid.uuid4().hex[:12]}"
    try:
        branch = main_branch(conn, repo)
        if log is not None:
            log.info("plastic %s: downloading %s head into %s (large repositories take a while; "
                     "use a local workspace folder to skip it)", repo, branch, dest)
        run_cm(conn, "workspace", "create", wk, str(dest), conn.spec(repo), timeout=120)
        # A pinned changeset must really be the one downloaded, so only the branch form may fail quietly.
        spec = f"br:{branch}" if changeset is None else f"cs:{changeset}"
        run_cm(conn, "switch", spec, f"--workspace={dest}", "--noinput", timeout=timeout, check=changeset is not None)
        run_cm(conn, "update", str(dest), timeout=timeout)
        files, _ = tree_stats(dest)
        if log is not None:
            log.info("synced %s files of %s into %s", files, repo, dest)
        return files
    finally:
        run_cm(conn, "workspace", "delete", str(dest), check=False, timeout=60)  # a path: a bare name is not a spec


# --------------------------------------------------------------------------- file list and line authorship


def list_versioned(conn: PlasticConn, repo: str, changeset: int, timeout: int = 900) -> dict[str, dict[str, Any]]:
    """``{path: {"change", "user", "date"}}``: every file at ``changeset`` and who last changed it, in one call."""
    fmt = FS.join(["{path}", "{changeset}", "{owner}", "{date:%s}" % DATE_FORMAT, "{type}"]) + RS
    out = run_cm(conn, "ls", "/", "-R", f"--tree={changeset}@{conn.spec(repo)}", f"--format={fmt}", timeout=timeout)
    files = {}
    for rec in out.split(RS):
        parts = rec.strip("\r\n").split(FS)
        if len(parts) != 5 or parts[4].strip().lower() == "dir":
            continue
        path, change, owner, date, _ = (p.strip() for p in parts)
        if path.strip("/") and change.isdigit():
            files[path.lstrip("/")] = {"change": int(change), "user": owner, "date": _iso(date)}
    return files


def blame(conn: PlasticConn, repo: str, path: str, changeset: int, timeout: int = 300) -> list[int]:
    """The changeset that last changed each line of ``path`` as of ``changeset``. Whitespace-only changes are ignored."""
    out = run_cm(
        conn, "annotate", f"serverpath:/{path}#cs:{changeset}@{conn.spec(repo)}", "--format={changeset}",
        "--comparisonmethod=ignoreeolandwhitespaces", timeout=timeout,
    )
    rows = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not all(r.isdigit() for r in rows):
        raise PlasticError(f"cm annotate: unexpected output for {path}")
    return [int(r) for r in rows]
