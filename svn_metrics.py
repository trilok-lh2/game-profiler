"""Reads history, files and line authorship of one Subversion project with the ``svn`` command.

Only change metadata and line counts are returned, never file contents.

Credentials. The password is only ever given to ``svn`` on stdin (``--password-from-stdin``) with ``--no-auth-cache``,
so it is not in the process list, not stored by svn, and not in the log. A URL carrying ``user:pass@`` is refused. A
server with an untrusted certificate fails with a message that says so; set ``SVN_TRUST_SERVER_CERT=1`` only after
verifying the server yourself.

Line counts. ``svn diff -c N`` is a unified diff of the whole revision, added and deleted files included. A revision that
creates a branch or tag, or changes ``svn:mergeinfo``, is a merge and carries no file list, so a branch copy does not
look like thousands of authored lines. Past ``max_commits`` only the newest revisions are diffed.
"""
from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import quote, unquote, urlsplit

import game_metrics

DIFF_WORKERS = 6
ACTIONS = {"A": "added", "M": "modified", "D": "deleted", "R": "replaced"}
MERGE_PATHS_MAX = 5  # paths of one revision looked at: a merge is recorded on its target, not on every file
DROPPED_TRIES = 5  # attempts in a row that bring nothing new before a dropped connection counts as a failure
RETRY_PAUSE = 3.0  # seconds, times the number of the attempt
MERGEINFO = "svn:mergeinfo"
# The server or the network ended the answer early: truncated body, reset, or timed-out connection.
_DROPPED = re.compile(r"E120106|E120108|E175012|E000104|E000110|E730054|E730060|truncated HTTP|connection (?:was )?(?:reset|closed)", re.I)


class SvnError(RuntimeError):
    """An svn command failed; the message is safe to show (no credentials in it)."""


class SvnDropped(SvnError):
    """The connection ended before the answer was complete; asking again can work."""


@dataclass
class SvnConn:
    """Credentials for one repository host. Empty user/password means: anonymous or the user's own svn config."""

    user: str = ""
    password: str = field(default="", repr=False)
    trust_cert: bool = False

    def base(self) -> list[str]:
        args = ["--non-interactive", "--no-auth-cache"]
        if self.user:
            args += ["--username", self.user]
        if self.password:
            args.append("--password-from-stdin")
        if self.trust_cert:
            args.append("--trust-server-cert-failures=unknown-ca,cn-mismatch,expired,not-yet-valid,other")
        return args


def svn_available() -> bool:
    return shutil.which("svn") is not None


def normalize_url(url: str) -> str:
    """Validate and canonicalise a repository URL (no trailing slash, no embedded credentials)."""
    u = url.strip().rstrip("/")
    parts = urlsplit(u)
    if parts.scheme not in {"http", "https", "svn", "svn+ssh", "file"}:
        raise ValueError(f"not a Subversion URL (http, https, svn, svn+ssh or file): {url!r}")
    if parts.password is not None or (parts.username and parts.scheme != "svn+ssh"):
        raise ValueError("put the user name in --svn-user and the password in SVN_PASSWORD, not in the URL")
    return u


def host_of(url: str) -> str:
    return urlsplit(url).hostname or "local"


def slug_for(url: str) -> str:
    path = unquote(urlsplit(url).path).strip("/")
    return re.sub(r"[^A-Za-z0-9._-]+", "-", path.replace("/", "-")).strip("-") or "repo"


def _scrub(conn: SvnConn, text: str) -> str:
    return text.replace(conn.password, "***") if conn.password else text


def run_svn(conn: SvnConn, *args: str, timeout: int = 300, check: bool = True, binary: bool = False) -> Any:
    """Output of one svn command. Every command here only reads, so a dropped connection is simply tried again."""
    for attempt in range(1, DROPPED_TRIES + 1):
        try:
            return _run_once(conn, *args, timeout=timeout, check=check, binary=binary)
        except SvnDropped:
            if attempt == DROPPED_TRIES or args[0] == "checkout":  # checkout_head continues a checkout itself
                raise
            time.sleep(RETRY_PAUSE * attempt)


def _run_once(conn: SvnConn, *args: str, timeout: int, check: bool, binary: bool) -> Any:
    proc = subprocess.run(
        ["svn", *args, *conn.base()],
        input=(conn.password + "\n").encode() if conn.password else None,
        capture_output=True, timeout=timeout, env={**os.environ, "LC_ALL": "C"},
    )
    if proc.returncode != 0 and check:
        msg = _scrub(conn, proc.stderr.decode("utf-8", "replace").strip()) or "svn stopped without a message (connection lost?)"
        if "certificate" in msg.lower():
            msg += " (verify the server, then set SVN_TRUST_SERVER_CERT=1 to accept it)"
        kind = SvnDropped if _DROPPED.search(msg) or not proc.stderr.strip() else SvnError
        raise kind(f"svn {args[0] if args else ''} failed: {msg[:300]}")
    return proc.stdout if binary else proc.stdout.decode("utf-8", "replace")


def connect(conn: SvnConn, url: str) -> dict[str, str]:
    """Prove the URL is readable and return ``{root, relative, uuid, head}``."""
    if not svn_available():
        raise SvnError("`svn` is not installed (Subversion command-line client)")
    root = ET.fromstring(run_svn(conn, "info", "--xml", url, timeout=60)).find("entry")
    if root is None:
        raise SvnError(f"{url} is not a Subversion path")
    repo = root.find("repository")
    return {
        "root": (repo.findtext("root") if repo is not None else "") or "",
        "uuid": (repo.findtext("uuid") if repo is not None else "") or "",
        "head": root.get("revision", ""),
        "relative": unquote(root.findtext("relative-url") or ""),  # "^/trunk"
    }


def list_children(conn: SvnConn, url: str) -> list[str]:
    """Immediate sub-folders of ``url`` (trunk, branches, tags, or one folder per project)."""
    out = run_svn(conn, "list", url, timeout=120)
    return sorted(ln.rstrip("/") for ln in out.splitlines() if ln.endswith("/"))


# --------------------------------------------------------------------------- history


def _iso(value: str) -> str:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except ValueError:
        return ""


def iter_revisions(
    conn: SvnConn, url: str, info: dict[str, str], timeout: int = 900, rev: str = ""
) -> Iterator[dict[str, Any]]:
    """Every revision touching ``url``, newest first, with its paths restricted to the scope.

    ``rev`` pins the newest revision read, so commits landing during the run do not change the result."""
    scope = info["relative"][1:] if info["relative"].startswith("^") else info["relative"]  # "/trunk"
    prefix = scope.rstrip("/") + "/"
    out = run_svn(conn, "log", "--xml", "-v", "-r", f"{rev or 'HEAD'}:1", at_revision(url, rev), timeout=timeout)
    for entry in ET.fromstring(out).iter("logentry"):
        paths = []
        for p in entry.iter("path"):
            path = unquote(p.text or "")
            if path != scope and not path.startswith(prefix):
                continue
            paths.append({
                "path": path[len(prefix):] if path.startswith(prefix) else "",
                "action": p.get("action", ""), "kind": p.get("kind", ""),
                "copyfrom": bool(p.get("copyfrom-path")), "prop_mods": p.get("prop-mods") == "true",
            })
        msg = (entry.findtext("msg") or "").strip()
        yield {
            "change": int(entry.get("revision", "0")),
            "user": (entry.findtext("author") or "").strip(),  # absent for anonymous commits
            "date": _iso(entry.findtext("date") or ""),
            "desc": msg, "subject": msg.splitlines()[0] if msg else "",
            "paths": paths,
        }


def at_revision(url: str, rev: str = "") -> str:
    """``url@rev``. Without a revision the URL is left as it was given."""
    return f"{url}@{rev}" if rev else url


# --------------------------------------------------------------------------- per-revision churn

_INDEX = re.compile(r"^Index: (.+)$")
_PROP = re.compile(r"^(?:Added|Modified|Deleted): (\S+)\s*$")


def parse_diff(text: str) -> tuple[dict[str, list[int]], bool]:
    """``({path: [additions, deletions]}, mergeinfo_changed)`` from ``svn diff -c N`` output.

    File hunks start at ``@@``; property sections (``Property changes on:``) are never counted as
    lines, only inspected for ``svn:mergeinfo``."""
    files: dict[str, list[int]] = {}
    path: str | None = None
    in_hunk = False
    in_props = False
    mergeinfo = False
    for line in text.splitlines():
        m = _INDEX.match(line)
        if m:
            path, in_hunk, in_props = m.group(1), False, False
            files.setdefault(path, [0, 0])
            continue
        if line.startswith("Property changes on:"):
            in_hunk, in_props = False, True
            continue
        if in_props:
            pm = _PROP.match(line)
            if pm and pm.group(1) == MERGEINFO:
                mergeinfo = True
            continue
        if path is None:
            continue
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+") and not line.startswith("+++"):
            files[path][0] += 1
        elif in_hunk and line.startswith("-") and not line.startswith("---"):
            files[path][1] += 1
    return files, mergeinfo


def export_commits_jsonl(
    conn: SvnConn, url: str, out_path: Path, *, changes: list[dict[str, Any]],
    is_bot: Callable[[str, str], bool], max_commits: int = 0, timeout: int = 1800,
    log: logging.Logger | None = None, write_json: Callable[[Path, Any], None] | None = None,
    rev: str = "", details: bool = True, tick: Callable[[int, int, str], None] | None = None,
) -> tuple[int, list[dict[str, str]]]:
    """One JSON object per revision, with its full message and, with ``details``, its file churn.

    Returns ``(records written, merge revisions)``. ``changes`` is newest first; ``rev`` pins the URL. Without
    ``details`` the log is enough, except for the few revisions that may record a merge: their properties are read."""
    capped = bool(details and max_commits and len(changes) > max_commits)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    failed = 0

    def diff_of(change: dict[str, Any]) -> tuple[dict[str, list[int]], bool] | None:
        try:
            number = str(change["change"])
            if details:
                return parse_diff(run_svn(conn, "diff", "-c", number, at_revision(url, rev), timeout=600))
            # Only the changed folders themselves: a diff of the whole project takes seconds even for properties.
            where = [f"{url}/{quote(p)}".rstrip("/") + f"@{number}" for p in merge_paths(change)[:MERGE_PATHS_MAX]]
            return parse_diff(run_svn(conn, "diff", "--properties-only", "--depth", "empty", "-c", number, *where, timeout=600))
        except (SvnError, subprocess.TimeoutExpired):
            return None

    merges: list[dict[str, str]] = []
    count = 0
    with out_path.open("w", encoding="utf-8") as fh, ThreadPoolExecutor(DIFF_WORKERS) as pool:
        futures = {}
        for i, c in enumerate(changes):
            if not is_layout_copy(c) and (not capped or i < max_commits) and (details or merge_paths(c)):
                futures[c["change"]] = pool.submit(diff_of, c)
        for i, c in enumerate(changes):
            if time.monotonic() > deadline:
                raise subprocess.TimeoutExpired("svn diff", timeout)
            if tick is not None:
                tick(i, len(changes), "commits")
            name = c["user"] or "(unknown)"
            files: list[dict[str, Any]] = []
            merge = is_layout_copy(c)
            fut = futures.get(c["change"])
            if fut is not None:
                res = fut.result()
                if res is None:
                    failed += 1
                else:
                    by_file, mergeinfo = res
                    merge = merge or mergeinfo
                    if not merge:
                        files = sorted(
                            ({"path": p, "additions": a, "deletions": d} for p, (a, d) in by_file.items()),
                            key=lambda f: f["path"],
                        )
            if merge:
                merges.append({"sha": str(c["change"]), "date": c["date"], "author": game_metrics.hide_email(name),
                               "subject": c["subject"], "kind": "copy" if is_layout_copy(c) else "merge"})
            record = {
                "sha": str(c["change"]), "author_name": game_metrics.hide_email(name), "author_email": "", "author_date": c["date"],
                "subject": c["subject"], "message": c["desc"], "is_bot": bool(is_bot(name, "")),
            }
            changed = [{"path": p["path"], "action": ACTIONS.get(p["action"], p["action"])} for p in c["paths"] if p["kind"] != "dir"]
            record.update(files_changed=len(changed), changed_files=changed)
            if details:
                record.update(files=files, additions=sum(f["additions"] for f in files),
                              deletions=sum(f["deletions"] for f in files))
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            count += 1

    meta = {
        "total_commits": len(changes),
        "detail_commits_exported": 0 if not details else min(len(changes), max_commits) if capped else len(changes),
        "capped": capped, "detail_limit": max_commits or None, "revisions_diff_failed": failed,
        "note": (
            "Line counts come from `svn diff -c N` (added/deleted files included). A revision that copies a "
            "directory or changes svn:mergeinfo is a merge and carries no file list. Beyond the cap, only "
            "directory copies are recognised as merges."
        ),
    }
    if capped or failed:
        if log is not None:
            log.warning("commits.jsonl: %s", json.dumps(meta))
        if write_json is not None:
            write_json(out_path.parent / "commits_detail_meta.json", meta)
    return count, merges


# --------------------------------------------------------------------------- working tree


def resolve_local_tree(url: str, root: str | Path | None = None, overrides: dict[str, str] | None = None) -> Path:
    """The existing working copy for ``url`` (``ROOT/<slug>``); never falls back to a download."""
    if (overrides or {}).get(url):
        p = Path(overrides[url]).expanduser()
        if not p.is_dir():
            raise SvnError(f"local folder for {url} not found: {p}")
        return p
    if not root:
        raise SvnError(f"no local folder given for {url}")
    cand = Path(root).expanduser() / slug_for(url)
    if cand.is_dir() and any(cand.iterdir()):
        return cand
    raise SvnError(f"no local folder for {url}; looked in: {cand}")


def tree_stats(tree: Path) -> tuple[int, int]:
    """``(files, bytes)`` on disk, ignoring the ``.svn`` metadata folder."""
    files = size = 0
    for root, dirs, names in os.walk(tree):
        dirs[:] = [d for d in dirs if d != ".svn"]
        for name in names:
            try:
                size += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
            files += 1
    return files, size


def workspace_check(conn: SvnConn, url: str, tree: Path) -> dict[str, Any]:
    """Compare a local working copy with the URL's newest revision, by revision number (no download).

    A working copy behind head, or with local modifications, skews every number measured on it."""
    out: dict[str, Any] = {"tree": str(tree)}
    out["files_local"], out["bytes_local"] = tree_stats(tree)
    try:
        wc = ET.fromstring(run_svn(conn, "info", "--xml", str(tree), timeout=60)).find("entry")
        head = ET.fromstring(run_svn(conn, "info", "--xml", url, timeout=60)).find("entry")
        wc_rev = int(wc.find("commit").get("revision"))  # type: ignore[union-attr]
        head_rev = int(head.find("commit").get("revision"))  # type: ignore[union-attr]
        status = run_svn(conn, "status", "-q", str(tree), timeout=300)
    except (SvnError, AttributeError, TypeError, ValueError, subprocess.TimeoutExpired):
        return {**out, "checked": False, "note": "not a working copy of this URL, or the server was unreachable"}
    modified = len([ln for ln in status.splitlines() if ln.strip()])
    out.update(checked=True, working_copy_revision=wc_rev, head_revision=head_rev, modified_items=modified,
               within_tolerance=wc_rev >= head_rev and modified == 0)
    return out


def export_head(
    conn: SvnConn, url: str, dest: Path, log: logging.Logger | None = None, timeout: int = 3600,
    rev: str = "", ignore_externals: bool = False,
) -> int:
    """Export the head revision (or ``rev``) into ``dest`` (no ``.svn`` metadata); returns the file count.
    ``dest`` is scratch."""
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    if log is not None:
        log.info("svn %s: exporting the head revision into %s (large repositories take a while; "
                 "use a local working copy to skip it)", url, dest)
    extra = [*(["-r", rev] if rev else []), *(["--ignore-externals"] if ignore_externals else [])]
    run_svn(conn, "export", "-q", "--force", *extra, at_revision(url, rev), str(dest), timeout=timeout)
    files, _ = tree_stats(dest)
    if log is not None:
        log.info("exported %s files of %s into %s", files, url, dest)
    return files


# --------------------------------------------------------------------------- layout, externals, blame

_LAYOUT_DIRS = ("trunk", "branches", "tags")


def split_layout(relative: str) -> tuple[str, str]:
    """``(project root, path below it)`` for a repository-relative path in the usual trunk/branches/tags layout.

    ``game/trunk`` -> ``("game", "trunk")``; ``game/branches/rel1/src`` -> ``("game", "branches/rel1/src")``.
    Without such a folder the path is its own project root."""
    parts = [p for p in relative.strip("/").split("/") if p and p != "^"]
    for i, part in enumerate(parts):
        if part.lower() in _LAYOUT_DIRS:
            return "/".join(parts[:i]), "/".join(parts[i:])
    return "/".join(parts), ""


def below_branch(path: str) -> str:
    """A project-relative path without its ``trunk/``, ``branches/<name>/`` or ``tags/<name>/`` prefix."""
    parts = path.split("/")
    if parts[0].lower() == "trunk":
        return "/".join(parts[1:])
    if parts[0].lower() in ("branches", "tags"):
        return "/".join(parts[2:])
    return path


def is_layout_copy(rev: dict[str, Any]) -> bool:
    """A branch or tag creation: a directory copied to ``trunk``, ``branches/<x>`` or ``tags/<x>``. A folder renamed inside trunk is not one."""
    return any(
        p["action"] in ("A", "R") and p["copyfrom"] and p["kind"] == "dir" and below_branch(p["path"]) == ""
        for p in rev["paths"]
    )


def merge_paths(rev: dict[str, Any]) -> list[str]:
    """Paths where this revision can have changed ``svn:mergeinfo``, folders first, highest first.

    A directory is only listed as modified when a property of it changed."""
    found = [p for p in rev["paths"] if p["action"] in ("M", "R") and (p["kind"] == "dir" or p["prop_mods"])]
    return [p["path"] for p in sorted(found, key=lambda p: (p["kind"] != "dir", p["path"].count("/"), p["path"]))]


def resolve_scopes(conn: SvnConn, url: str, info: dict[str, str]) -> tuple[str, str]:
    """``(history URL, tree URL)``: history is read from the project root (all branches), LoC from one branch.

    A project root given by the user is measured on its ``trunk``."""
    project, below = split_layout(info["relative"])
    history = f"{info['root']}/{quote(project)}" if project else info["root"]
    if below:
        return history, url
    if any(c.lower() == "trunk" for c in list_children(conn, url)):
        trunk = next(c for c in list_children(conn, url) if c.lower() == "trunk")
        return url, f"{url}/{quote(trunk)}"
    return url, url


def list_versioned(conn: SvnConn, url: str, rev: str, timeout: int = 900) -> dict[str, dict[str, Any]]:
    """``{path: {"change", "user", "date"}}``: every file in ``url@rev`` and who last changed it, in one call."""
    out = {}
    for entry in ET.fromstring(
        run_svn(conn, "list", "-R", "--xml", at_revision(url, rev), timeout=timeout)
    ).iter("entry"):
        commit = entry.find("commit")
        if entry.get("kind") != "file" or commit is None:
            continue
        out[entry.findtext("name") or ""] = {
            "change": int(commit.get("revision", "0")), "user": (commit.findtext("author") or "").strip(),
            "date": _iso(commit.findtext("date") or ""),
        }
    return out


def checkout_head(conn: SvnConn, url: str, dest: Path, log: logging.Logger, rev: str, timeout: int = 3600) -> None:
    """Like ``export_head``, but keeps ``.svn`` so that properties can be read from the copy.

    Over http a recursive ``propget`` on the server costs one request per file; on a working copy it costs none."""
    shutil.rmtree(dest, ignore_errors=True)
    log.info("svn %s: downloading r%s into %s (large repositories take a while; use a local working copy to skip it)",
             url, rev, dest)
    have = idle = 0
    while True:
        try:
            run_svn(conn, "checkout", "-q", "--ignore-externals", at_revision(url, rev), str(dest), timeout=timeout)
            break
        except SvnDropped:
            # Some public servers cut long downloads. The same checkout again continues with the missing files.
            now = sum(len(names) for _, _, names in os.walk(dest))  # .svn included: files arrive there first
            idle = 0 if now > have else idle + 1
            if idle >= DROPPED_TRIES:
                raise
            have = max(have, now)
            log.info("svn %s: the server ended the download early; continuing where it stopped", url)
            time.sleep(RETRY_PAUSE * (idle + 1))
            if (dest / ".svn").is_dir():
                run_svn(conn, "cleanup", str(dest), timeout=600)
    log.info("downloaded %s files of %s", tree_stats(dest)[0], url)


def _property(conn: SvnConn, name: str, url: str, rev: str, copy: Path | None = None) -> list[tuple[str, str]]:
    """``[(folder relative to url, value)]`` for a versioned property set anywhere below ``url``.

    Read from ``copy``, a working copy of ``url``, when there is a usable one, else from the server."""
    if copy is not None:
        try:
            return _property(conn, name, str(copy), "")
        except SvnError:
            pass  # not a working copy
    local = "://" not in url
    base = (url if local else unquote(url)).rstrip("/")
    where = f"{url}@" if local else at_revision(url, rev)  # the @ keeps an @ in a folder name from being a revision
    rows = []
    for target in ET.fromstring(
        run_svn(conn, "propget", "-R", "--xml", name, where, timeout=600)
    ).iter("target"):
        folder = target.get("path") or ""
        folder = folder if local else unquote(folder)
        folder = folder[len(base):].strip("/") if folder.startswith(base) else ""
        rows.append((folder, target.findtext("property") or ""))
    return rows


def ignore_patterns(conn: SvnConn, url: str, rev: str, copy: Path | None = None) -> str:
    """All ``svn:ignore`` / ``svn:global-ignores`` text below ``url`` ("" when it cannot be read)."""
    try:
        return "\n".join(v for name in ("svn:ignore", "svn:global-ignores") for _, v in _property(conn, name, url, rev, copy))
    except (SvnError, ET.ParseError, subprocess.TimeoutExpired):
        return ""


def parse_external(line: str) -> tuple[str, str, str] | None:
    """``(url, local folder, revision)`` from one ``svn:externals`` line, in the 1.5+ or the older order."""
    try:
        words = shlex.split(line)
    except ValueError:
        return None
    if not words or words[0].startswith("#"):
        return None
    rev = ""
    rest = []
    i = 0
    while i < len(words):
        if words[i] == "-r" and i + 1 < len(words):
            rev, i = words[i + 1], i + 2
        elif words[i].startswith("-r") and words[i][2:].isdigit():
            rev, i = words[i][2:], i + 1
        else:
            rest.append(words[i])
            i += 1
    if len(rest) != 2:
        return None
    is_url = [bool(re.match(r"^([a-z+]+://|\^/|//|/|\.\./)", w, re.I)) for w in rest]
    if is_url == [False, True]:
        rest.reverse()
    elif not is_url[0]:
        return None
    url, folder = rest
    head, sep, peg = url.rpartition("@")
    if sep and peg.isdigit():
        url, rev = head, rev or peg
    return url, folder.strip("/"), rev


def externals(conn: SvnConn, url: str, rev: str, root: str, copy: Path | None = None) -> list[dict[str, str]]:
    """Every external below ``url``: ``{"folder", "url", "rev"}`` with the URL made absolute."""
    out = []
    scheme = urlsplit(root).scheme
    for folder, value in _property(conn, "svn:externals", url, rev, copy):
        for line in value.splitlines():
            parsed = parse_external(line.strip())
            if parsed is None:
                continue
            target, local, pinned = parsed
            if target.startswith("^/"):
                target = f"{root}{posixpath.normpath('/' + target[2:])}"
            elif target.startswith("//"):
                target = f"{scheme}:{target}"
            elif target.startswith("/"):
                target = f"{scheme}://{urlsplit(root).netloc}{target}"
            elif target.startswith("../"):
                base = urlsplit(f"{url}/{quote(folder)}" if folder else url)
                target = f"{base.scheme}://{base.netloc}{posixpath.normpath(posixpath.join(base.path, target))}"
            out.append({"folder": f"{folder}/{local}".strip("/"), "url": target.rstrip("/"), "rev": pinned})
    return out


def same_server(a: str, b: str) -> bool:
    """Same scheme, host and port. Credentials are only ever sent to the server they were given for."""
    x, y = urlsplit(a), urlsplit(b)
    return (x.scheme, x.hostname, x.port) == (y.scheme, y.hostname, y.port)


def in_repository(url: str, root: str) -> bool:
    return unquote(url) == unquote(root) or unquote(url).startswith(unquote(root).rstrip("/") + "/")


def blame(conn: SvnConn, url: str, path: str, rev: str, timeout: int = 300) -> list[int]:
    """The revision that last changed each line of ``url/path@rev``.

    ``-g`` follows merges, so a merged line belongs to the commit that wrote it, not to the merge. Whitespace-only
    changes are ignored. Raises ``SvnError`` for binary files."""
    target = at_revision(f"{url}/{quote(path)}", rev)
    args = ["--xml", "-x", "-w --ignore-eol-style", target]
    try:
        out = run_svn(conn, "blame", "-g", *args, timeout=timeout)
    except SvnError:
        out = run_svn(conn, "blame", *args, timeout=timeout)  # servers without merge tracking
    lines = []
    for entry in ET.fromstring(out).iter("entry"):
        commit = entry.find("merged/commit")
        if commit is None:
            commit = entry.find("commit")
        lines.append(int(commit.get("revision", "0")) if commit is not None else 0)
    return lines
