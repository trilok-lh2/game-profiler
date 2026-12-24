"""Reads one Subversion or Plastic project into one shape both systems share.

One revision is pinned at the start. The history up to it and the files at it are what every number describes, so work
committed while the run is going does not change the result.

  history   all branches: the project root in Subversion, the whole repository in Plastic. Merges count as commits.
  files     one branch: trunk (or the URL given) in Subversion, the main branch in Plastic
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import plastic_metrics
import svn_metrics
from progress import Steps

_OUTSIDE = "\0outside/"  # a history path that is not in the measured tree; never equal to a real path


@dataclass
class GameSource:
    tree: Path
    scratch: bool  # the tree is a download the caller must delete
    tree_source: str
    branch: str
    revision: int
    commits: list[dict[str, Any]]  # {"change", "user", "date", "desc", "files"}
    merges: int
    last_change: dict[str, dict[str, Any]]
    blame: Callable[[str], list[int]]
    to_tree_path: Callable[[str], str] = lambda path: path
    versioned: set[str] | None = None
    external_dirs: list[str] = field(default_factory=list)
    ignore_text: str = ""
    warnings: list[str] = field(default_factory=list)
    reviews: int | None = None  # Plastic code reviews; None where there are none to count (Subversion) or they are unreadable


def _downloaded(tree: Path, total: int) -> Callable[[], str]:
    """Status of a download: files on disk now, of the number the server listed (0 = unknown)."""
    def status() -> str:
        files, size = svn_metrics.tree_stats(tree)
        of = f" of {total:,}" if total >= files else ""
        return f"{files:,}{of} files, {size / 1_048_576:,.1f} MB"
    return status


def _attach_files(commits: list[dict[str, Any]], churn_path: Path) -> None:
    """Fill ``files`` of each commit from commits.jsonl where the history itself did not list them."""
    files = {}
    with churn_path.open(encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            files[int(row["sha"])] = [f["path"].lstrip("/") for f in row.get("files") or row.get("changed_files") or []]
    for c in commits:
        c.setdefault("files", files.get(c["change"], []))


def _last_change_from_history(commits: list[dict[str, Any]], to_tree_path: Callable[[str], str]) -> dict[str, dict[str, Any]]:
    """Fallback for ``list_versioned``: the newest commit that lists each path."""
    out: dict[str, dict[str, Any]] = {}
    for c in sorted(commits, key=lambda c: -c["change"]):
        for path in c["files"]:
            out.setdefault(to_tree_path(path), {k: c[k] for k in ("change", "user", "date")})
    return out


def _check_local(tree: Path, versioned: set[str], warnings: list[str]) -> None:
    missing = sum(1 for p in versioned if not (tree / p).is_file())
    if versioned and missing > 0.01 * len(versioned):
        warnings.append(f"the local folder lacks {missing} of {len(versioned)} files of the measured revision")


def tree_path_mapper(below: str) -> Callable[[str], str]:
    """Maps a project-relative history path (``trunk/x``, ``branches/b/x``) into the measured tree.

    ``below`` is the measured folder relative to the project root: ``trunk``, ``trunk/Client`` or ""."""
    base = svn_metrics.below_branch(below) if below else ""

    def convert(path: str) -> str:
        inner = svn_metrics.below_branch(path) if below else path
        if not base:
            return inner
        return inner[len(base) + 1:] if inner.startswith(base + "/") else _OUTSIDE + path

    return convert


def read_svn(
    conn: svn_metrics.SvnConn, info: dict[str, Any], scratch: Path, churn_path: Path, *,
    is_bot: Callable[[str, str], bool], max_commits: int, timeout: int, log: logging.Logger, steps: Steps,
    write_json: Callable[[Path, Any], None],
) -> GameSource:
    url = str(info.get("url") or "")
    server = svn_metrics.connect(conn, url)
    root = server["root"]
    history_url, tree_url = svn_metrics.resolve_scopes(conn, url, server)
    tree_info = server if tree_url == url else svn_metrics.connect(conn, tree_url)
    project, below = svn_metrics.split_layout(tree_info["relative"].lstrip("^"))
    warnings: list[str] = []
    rev = int(server["head"])

    local = bool(info.get("local_root") or info.get("local_dirs"))
    if local:
        tree = svn_metrics.resolve_local_tree(url, info.get("local_root"), info.get("local_dirs"))
        inner = tree / tree_url[len(url):].strip("/") if tree_url != url else tree
        tree = inner if inner.is_dir() else tree
        check = svn_metrics.workspace_check(conn, tree_url, tree)
        if not check.get("checked"):
            warnings.append(f"the local folder could not be compared with the repository ({check.get('note')})")
        else:
            if check["modified_items"]:
                warnings.append(f"the local working copy has {check['modified_items']} modified items")
            if check["working_copy_revision"] < check["head_revision"]:
                rev = int(check["working_copy_revision"])
                warnings.append(f"the local working copy is at r{rev}, behind r{check['head_revision']}; "
                                f"everything is measured as of r{rev}")
    pin = str(rev)

    log.info("svn %s: reading the history of %s at r%s", tree_url, history_url, pin)
    # /branches and /tags next to a trunk make every branch part of the project's history.
    history_info = {**server, "relative": "^/" + project}
    changes = list(svn_metrics.iter_revisions(conn, history_url, history_info, timeout=timeout, rev=pin))
    to_tree_path = tree_path_mapper(below)
    if below and svn_metrics.below_branch(below):
        # Only part of a branch is measured, e.g. trunk/GameA: other projects' commits are not this project's.
        changes = [c for c in changes if any(not to_tree_path(p["path"]).startswith(_OUTSIDE) for p in c["paths"])]
    steps.start(2, f"Reading the lines changed in the newest {max_commits:,} commits" if max_commits > 0
                else "Saving commit messages and finding merges")
    _, merges = svn_metrics.export_commits_jsonl(
        conn, history_url, churn_path, changes=changes, is_bot=is_bot, max_commits=max_commits, timeout=timeout,
        log=log, write_json=write_json, rev=pin, details=max_commits > 0, tick=steps.tick,
    )
    commits = [{**{k: c[k] for k in ("change", "user", "date", "desc")},
                "files": [p["path"] for p in c["paths"] if p["kind"] != "dir" and p["action"] != "D"]} for c in changes]

    steps.start(3, "Listing the project's files")
    last_change = svn_metrics.list_versioned(conn, tree_url, pin)
    versioned = set(last_change)
    if local:
        steps.start(4, "Checking the local working copy")
        _check_local(tree, versioned, warnings)
    else:
        tree = scratch
        steps.start(4, "Downloading the files", _downloaded(tree, len(versioned)))
        svn_metrics.checkout_head(conn, tree_url, tree, log, pin)
    found_externals = svn_metrics.externals(conn, tree_url, pin, root, copy=tree)
    ignore_text = svn_metrics.ignore_patterns(conn, tree_url, pin, copy=tree)
    if not local:
        shutil.rmtree(tree / ".svn", ignore_errors=True)

    # Externals: another repository's files are third party; another folder of this repository is own code.
    mounts: dict[str, tuple[str, str]] = {}
    external_dirs: list[str] = []
    for ext in found_externals:
        folder = ext["folder"]
        if not folder or ".." in folder.split("/"):
            continue
        own = svn_metrics.in_repository(ext["url"], root)
        if own and svn_metrics.in_repository(ext["url"], tree_url):
            if local:
                versioned = {p for p in versioned if not p.startswith(folder + "/")}
            continue  # already in the measured tree
        ext_rev = ext["rev"] or (pin if own else "")
        if not own:
            external_dirs.append(folder)
        if not local:
            if not svn_metrics.same_server(ext["url"], root):
                warnings.append(f"external {folder} is on another server and was not downloaded, so its lines are missing")
                continue
            try:
                (tree / folder).parent.mkdir(parents=True, exist_ok=True)
                svn_metrics.export_head(conn, ext["url"], tree / folder, log, rev=ext_rev, ignore_externals=True)
            except (svn_metrics.SvnError, subprocess.TimeoutExpired, OSError):
                warnings.append(f"external {folder} could not be downloaded, so its lines are missing")
                continue
        if own:
            mounts[folder + "/"] = (ext["url"], ext_rev)
            try:
                for path, change in svn_metrics.list_versioned(conn, ext["url"], ext_rev).items():
                    last_change[f"{folder}/{path}"] = change
                    versioned.add(f"{folder}/{path}")
            except svn_metrics.SvnError:
                warnings.append(f"the file list of external {folder} could not be read")

    def blame(path: str) -> list[int]:
        for prefix, (ext_url, ext_rev) in mounts.items():
            if path.startswith(prefix):
                return svn_metrics.blame(conn, ext_url, path[len(prefix):], ext_rev)
        return svn_metrics.blame(conn, tree_url, path, pin)

    return GameSource(
        tree=tree, scratch=not local, tree_source="local working copy" if local else "exported revision",
        branch=tree_info["relative"], revision=rev, commits=commits, merges=sum(m["kind"] == "merge" for m in merges), last_change=last_change,
        blame=blame, to_tree_path=to_tree_path, versioned=versioned if local else None, external_dirs=external_dirs,
        ignore_text=ignore_text, warnings=warnings,
    )


def read_plastic(
    conn: plastic_metrics.PlasticConn, info: dict[str, Any], scratch: Path, churn_path: Path, *,
    is_bot: Callable[[str, str], bool], max_commits: int, timeout: int, log: logging.Logger, steps: Steps,
    write_json: Callable[[Path, Any], None],
) -> GameSource:
    repo = str(info.get("repo") or "")
    warnings: list[str] = []
    log.info("plastic %s: reading changesets", repo)
    # Changeset 0 is created with the repository, nobody committed it.
    changes = [c for c in plastic_metrics.iter_changesets(conn, repo, timeout=timeout) if c["change"] > 0]
    branch = plastic_metrics.main_branch(conn, repo)
    on_main = [c["change"] for c in changes if c["branch"].strip("/").lower() == branch.strip("/").lower()]
    if not on_main:
        raise plastic_metrics.PlasticError(f"{repo} has no changesets on its main branch {branch}")
    head = max(on_main)
    steps.start(2, f"Reading the lines changed in the newest {max_commits:,} commits" if max_commits > 0
                else "Saving commit messages and finding merges")
    changed: dict[int, list[dict[str, str]]] = {}
    try:
        changed = plastic_metrics.changed_files(conn, repo, changes, timeout=timeout, tick=steps.tick)
    except (plastic_metrics.PlasticError, subprocess.TimeoutExpired):
        warnings.append("the files each commit changed could not be read, so commits.jsonl lacks them")
    _, merges = plastic_metrics.export_commits_jsonl(
        conn, repo, churn_path, changes=changes, merges=plastic_metrics.merge_destinations(conn, repo), is_bot=is_bot,
        max_commits=max_commits, timeout=timeout, log=log, write_json=write_json, details=max_commits > 0,
        tick=steps.tick, changed=changed,
    )
    commits = [{k: c[k] for k in ("change", "user", "date", "desc")} for c in changes]
    reviews: int | None = None
    try:
        reviews = plastic_metrics.review_count(conn, repo)
    except (plastic_metrics.PlasticError, subprocess.TimeoutExpired):
        warnings.append("the server's code reviews could not be read, so their count is left empty")
    _attach_files(commits, churn_path)

    steps.start(3, "Listing the project's files")
    listed = True
    try:
        last_change = plastic_metrics.list_versioned(conn, repo, head)
    except (plastic_metrics.PlasticError, subprocess.TimeoutExpired):
        last_change = {}
    if not last_change:
        listed = False
        last_change = _last_change_from_history(commits, lambda p: p)
        warnings.append("the server's file list could not be read; " + (
            "last changes come from the commit history" if last_change else "when files last changed is only known where blame ran"))

    local = bool(info.get("local_root") or info.get("local_dirs"))
    versioned: set[str] | None = None
    if local:
        steps.start(4, "Checking the local workspace")
        tree = plastic_metrics.resolve_local_tree(repo, info.get("local_root"), info.get("local_dirs"))
        if listed:
            versioned = set(last_change)
            _check_local(tree, versioned, warnings)
        warnings.append("the local workspace is not compared with the server; it must be up to date with the main branch")
    else:
        tree = scratch
        steps.start(4, "Downloading the files", _downloaded(tree, len(last_change) if listed else 0))
        plastic_metrics.sync_working_tree(conn, repo, tree, log, changeset=head)
    return GameSource(
        tree=tree, scratch=not local, tree_source="local workspace" if local else "downloaded changeset",
        branch=branch, revision=head, commits=commits, merges=len(merges), last_change=last_change,
        blame=lambda path: plastic_metrics.blame(conn, repo, path, head), versioned=versioned, warnings=warnings,
        reviews=reviews,
    )
