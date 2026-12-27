"""Reads one Subversion, Plastic, Perforce or Mercurial project into one shape all systems share.

One revision is pinned at the start. The history up to it and the files at it are what every number describes, so work
committed while the run is going does not change the result.

  history   all branches: the project root in Subversion, the whole repository in Plastic, in Perforce the folder
            above the branch folder or the streams linked to the chosen one, in Mercurial every shared commit of the
            repository (secret ones are left out). Merges and integrations count as commits.
  files     one branch: trunk (or the URL given) in Subversion, the main branch in Plastic, the path or stream given
            in Perforce, the newest head of "default" (or the branch or commit given) in Mercurial
"""
from __future__ import annotations

import functools
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import ai_evidence
import game_metrics
import hg_metrics
import p4_metrics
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
    imports: dict[str, str] = field(default_factory=dict)  # Perforce stream imports: tree folder -> depot path
    finish: Callable[[], list[str]] = lambda: []  # checks once the numbers are made: more warnings; may raise
    cleanup: Callable[[], None] = lambda: None  # removes what the reader made besides the tree (Mercurial's view)
    automated_users: frozenset[str] = frozenset()  # accounts the server marks as not people (Perforce service and
    # operator accounts)
    reviews: int | None = None  # Plastic code reviews; None where there are none to count (Subversion, Perforce,
    # Mercurial) or they are unreadable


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


# ── Perforce ────────────────────────────────────────────────────────────────

# Files whose content a rule reads, downloaded whatever type they are stored as. A test checks that the names the
# rules in game_profiler.py use are all here.
P4_RULE_FILE_NAMES = frozenset({
    "package.json", "projectversion.txt", "project.godot",
    # package-manager lock files and manifests next to vendor folders (game_profiler.LOCKFILE_BACKED_DEP_DIRS)
    "composer.lock", "composer.json", "go.mod", "go.sum", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "npm-shrinkwrap.json", "podfile.lock", "podfile", "bower.json", "cartfile.resolved", "cartfile",
    # ignore files
    ".gitignore", ".p4ignore", ".ignore", ".sccignore", *ai_evidence.IGNORE_FILES,
})
P4_RULE_FILE_EXTS = frozenset({".uproject", ".uplugin", ".meta", ".yyp", ".cryproject"})
_P4_LICENCE_NAME = re.compile(r"^(?:licen[sc]e|copying|copyright|unlicense)(?:[-._].*)?$", re.I)
# Text assets scc does not count: an empty placeholder keeps their names for the rules without their bytes.
P4_TEXT_ASSET_EXTS = frozenset({
    ".unity", ".prefab", ".asset", ".mat", ".anim", ".controller", ".overridecontroller", ".physicmaterial",
    ".physicsmaterial2d", ".mask", ".playable", ".signal", ".lighting", ".terrainlayer", ".mixer", ".rendertexture",
    ".flare", ".guiskin", ".fontsettings", ".spriteatlas", ".spriteatlasv2", ".brush", ".cubemap", ".giparams",
    ".preset", ".shadervariants", ".fbx", ".obj", ".dae", ".ma", ".mtl", ".ply", ".stl", ".gltf",
})


@functools.lru_cache(maxsize=1)
def scc_known_names() -> tuple[frozenset[str], frozenset[str]]:
    """``(extensions, file names)`` scc counts, from ``scc --languages``: a file scc reads must be downloaded."""
    try:
        out = subprocess.run(["scc", "--languages"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return frozenset(), frozenset()
    exts, names = set(), set()
    for line in out.splitlines():
        m = re.search(r"\(([^()]*)\)\s*$", line)
        for item in (m.group(1).split(",") if m else []):
            item = item.strip().lower()
            if not item:
                continue
            names.add(item)  # "makefile", "cmakelists.txt", ".dockerignore"
            if not item.startswith("."):
                exts.add("." + item)
    return frozenset(exts), frozenset(names)


def p4_needs_content(rel: str, ftype: str) -> bool:
    """Whether a file must be downloaded for the numbers to be the same as with a full download.

    Downloaded: code and everything else scc counts, files the rules read, and other small text. Left as an empty
    placeholder: binary files (art, audio, packages) and text assets scc does not count (scenes, prefabs)."""
    name = rel.rsplit("/", 1)[-1].lower()
    ext = os.path.splitext(name)[1]
    if ftype.startswith("symlink"):
        return False
    if name in P4_RULE_FILE_NAMES or ext in P4_RULE_FILE_EXTS or _P4_LICENCE_NAME.match(name) or ai_evidence.is_tool_path(rel):
        return True
    exts, names = scc_known_names()
    if ext in exts or name in names or ext in game_metrics.SOURCE_EXTS:
        return True
    # Download verified-format scene and map sources for the data counter, even when Perforce labels them binary.
    if ext in game_metrics.GAME_DATA_EXTS - {".tab", ".dat"}:
        return True
    if ext in P4_TEXT_ASSET_EXTS:
        return False
    return p4_metrics.is_text_type(ftype)


def read_p4(
    conn: p4_metrics.P4Conn, info: dict[str, Any], scratch: Path, churn_path: Path, *,
    is_bot: Callable[[str, str], bool], max_commits: int, timeout: int, log: logging.Logger, steps: Steps,
    write_json: Callable[[Path, Any], None],
) -> GameSource:
    path = str(info.get("path") or "")
    scope = p4_metrics.resolve_scope(conn, path, str(info.get("history_path") or ""))
    warnings = scope.warnings
    latest = p4_metrics.latest_change(conn, ["//"])
    pin = int(info.get("changelist") or 0) or latest
    if not latest or pin > latest:
        raise p4_metrics.P4Error(f"change {pin} is not a submitted changelist on {conn.port} (newest: {latest})")
    p4_metrics.resolve_view(conn, scope, pin)
    log.info("p4 %s: pinned at change %s; lines from %s, commits from %s", path, pin, scope.stream or scope.path,
             scope.label())
    record: dict[str, Any] = {"lines_path": scope.path, "stream": scope.stream, "history_paths": [p + "..." for p in scope.history],
                              "imports": scope.imports()}

    local = bool(info.get("local_root") or info.get("local_dirs"))
    tree = p4_metrics.resolve_local_tree(path, info.get("local_root"), info.get("local_dirs")) if local else scratch
    workspace = str(info.get("workspace") or "") if local else ""
    listing: dict[str, int] = {}
    at_pin: dict[str, p4_metrics.FileRev] | None = None
    if workspace:
        # Part of pinning: a workspace exactly at an older changelist is measured at that one.
        at_pin = p4_metrics.list_files(conn, scope, str(pin), report=listing)
        have = p4_metrics.list_files(conn, scope, workspace, sizes=False)
        diff = p4_metrics.compare_revisions(at_pin, have, scope.fold)
        if any(diff.values()):
            own = [m.depot for m in scope.mappings if not m.exclude]
            ws_change = p4_metrics.latest_change(conn, own, at=workspace)
            behind = None
            if 0 < ws_change < pin:
                p4_metrics.resolve_view(conn, scope, ws_change)
                behind_listing: dict[str, int] = {}
                behind = p4_metrics.list_files(conn, scope, str(ws_change), report=behind_listing)
                if any(p4_metrics.compare_revisions(behind, have, scope.fold).values()):
                    behind = None
                    p4_metrics.resolve_view(conn, scope, pin)
            if behind is not None:
                warnings.append(f"the workspace {workspace} is at change {ws_change}, behind change {pin}; "
                                f"everything is measured as of change {ws_change}")
                pin, at_pin, listing = ws_change, behind, behind_listing
                diff = {}
            else:
                warnings.append(f"the workspace {workspace} differs from change {pin}: {diff['other_revision']} files "
                                f"at another revision, {diff['missing']} missing, {diff['extra']} not in the change")
        record["workspace_check"] = {"workspace": workspace, **diff}

    log.info("p4 %s: reading the history of %s up to change %s", path, scope.label(), pin)
    changes = p4_metrics.history_changes(conn, scope, pin, timeout=timeout, log=log)
    machines, emails, why = p4_metrics.user_accounts(conn)
    if why:
        warnings.append(why)
    details = max_commits > 0
    steps.start(2, f"Reading the lines changed in the newest {max_commits:,} commits" if details
                else "Saving commit messages and finding merges")
    # File lists and line counts share one time limit; what does not fit is left out with a warning.
    detail_timeout = p4_metrics.DETAIL_TIMEOUT or timeout
    started = time.monotonic()
    files_of, gaps = p4_metrics.describe_files(conn, [c["change"] for c in changes], timeout=detail_timeout, log=log,
                                               tick=steps.tick)
    undescribed = [c for ids in gaps.values() for c in ids]
    limit = f"P4_DETAIL_TIMEOUT, {detail_timeout:g}s"
    complete = "LoC, the commit count, contributors and the development period are complete"

    def rel_paths(change: int, removed: bool = True) -> list[str]:
        return [p4_metrics.unescape(f["depot"][len(scope.history_root):]) for f in files_of.get(change, [])
                if scope.in_history(f["depot"]) and (removed or f["action"] not in p4_metrics.REMOVED_ACTIONS)]

    unknown = set(undescribed)
    if undescribed:
        why = ", ".join(f"{len(gaps[k]):,} {text}" for k, text in (
            ("timed_out", "ran out of time"), ("failed", "failed on the server"),
            ("no_record", "had no record from the server")) if gaps[k])
        warnings.append(
            f"the file lists of {len(undescribed):,} of {len(changes):,} changelists could not be read ({why}; {limit}): "
            "their files, line counts and merges are missing, so the AI evidence from commits is incomplete"
            + ("" if scope.inner else f"; {complete}"))
    if scope.inner:
        # Only part of a branch is measured: other parts' commits are not this project's. A changelist without a
        # file list cannot be checked, so it is kept. (Only whether a path is outside counts here, so the tree's
        # spelling of paths, known once the files are listed, is not needed yet.)
        changes = [c for c in changes if c["change"] in unknown
                   or len(files_of.get(c["change"], [])) >= p4_metrics.DESCRIBE_MAX_FILES
                   or any(not scope.history_to_tree(p).startswith("\0") for p in rel_paths(c["change"]))]
        if undescribed:
            warnings.append(
                f"only part of the branch is measured ({scope.inner.rstrip('/')}), and {len(undescribed):,} changelists "
                "could not be checked for files in it, so all of them are counted: the commit count may be too high, "
                "and the contributors and development period may include other parts of the branch; LoC is complete")
    left = max(0.0, detail_timeout - (time.monotonic() - started))
    _, merges, gaps = p4_metrics.export_commits_jsonl(
        conn, scope, churn_path, changes=changes, files_of=files_of, is_bot=is_bot, max_commits=max_commits,
        timeout=left, log=log, write_json=write_json, details=details, tick=steps.tick,
    )
    if gaps["timed_out"] or gaps["failed"]:
        parts = [f"{n:,} {why}" for n, why in ((gaps["timed_out"], "ran out of time"), (gaps["failed"], "failed on the "
                 "server")) if n]
        warnings.append(f"the line counts of {gaps['timed_out'] + gaps['failed']:,} of {gaps['counted']:,} changelists "
                        f"are missing ({', '.join(parts)}; {limit}), so the AI evidence from commit sizes is "
                        f"incomplete; {complete}")
    commits = [{**{k: c[k] for k in ("change", "user", "date", "desc")}, "email": emails.get(c["user"].casefold(), ""),
                "files": rel_paths(c["change"], removed=False)} for c in changes]

    steps.start(3, "Listing the project's files")
    if at_pin is None:
        at_pin = p4_metrics.list_files(conn, scope, str(pin), report=listing)
    if local:
        steps.start(4, "Checking the local workspace")
        if scope.fold:
            # The folder holds the files with whatever capitals its machine gave them: use those.
            on_disk = {}
            for root, dirs, names in os.walk(tree):
                dirs[:] = [d for d in dirs if not d.startswith(".p4")]
                for name in names:
                    rel = os.path.relpath(os.path.join(root, name), tree).replace(os.sep, "/")
                    on_disk.setdefault(p4_metrics.fold_case(rel), rel)
            at_pin = {on_disk.get(p4_metrics.fold_case(rel), rel): f for rel, f in at_pin.items()}
        disk = p4_metrics.compare_sizes(tree, at_pin)
        record["folder_check"] = disk
        if disk["missing"] or disk["size_differs"]:
            warnings.append(f"the local folder lacks {disk['missing']} files of change {pin} and {disk['size_differs']} "
                            "files differ in size")
        if not workspace:
            warnings.append(f"the local folder was compared with change {pin} by file names and sizes only, so it is "
                            "not fully verified; give the workspace name to compare every file's revision")

    warnings.extend(p4_metrics.listing_problems(scope.path, pin, listing, scope.fold))
    record["listing"] = listing
    if scope.fold:
        scope.tree_case = {p4_metrics.fold_case(rel): rel for rel in at_pin}

    # Last change of every file. One outside the history (a stream import) is looked up, so every file has a date.
    by_change = {c["change"]: c for c in changes}
    outside = p4_metrics.change_details(conn, {f.change for f in at_pin.values() if f.change not in by_change})
    last_change = {}
    for rel, f in at_pin.items():
        known = by_change.get(f.change) or outside.get(f.change) or {}
        last_change[rel] = {"change": f.change, "user": known.get("user", ""), "date": known.get("date", "")}

    if not local:
        full = bool(info.get("full_download"))
        wanted = list(at_pin) if full else [rel for rel, f in at_pin.items() if p4_needs_content(rel, f.type)]
        steps.start(4, "Downloading the files", _downloaded(tree, len(at_pin)))
        stats = p4_metrics.download(conn, scope, at_pin, tree, wanted, log=log, progress_every=0)
        record["download"] = {"mode": "full" if full else "selective", **stats}
        if not stats["client_deleted"]:
            warnings.append(f"the temporary client {stats['client']} could not be deleted; ask the Perforce admin to "
                            "remove it")
    record["pinned_change"] = pin
    write_json(churn_path.parent / "p4_source.json", record)

    in_history = set(by_change)
    pinned_files = at_pin
    return GameSource(
        tree=tree, scratch=not local, tree_source="local workspace" if local else "downloaded changelist",
        branch=scope.stream or scope.path, revision=pin, commits=commits, merges=len(merges), last_change=last_change,
        blame=lambda rel: p4_metrics.blame(conn, pinned_files[rel], in_history), to_tree_path=scope.history_to_tree,
        versioned=set(at_pin) if local else None, warnings=warnings, imports=scope.imports(),
        automated_users=frozenset(machines),
    )


# ── Mercurial ───────────────────────────────────────────────────────────────


def _hg_rev_given(info: dict[str, Any]) -> str:
    """The commit given, as text; "" for none. Revision 0 is a real commit, so this is never a truthiness test."""
    value = info.get("rev")
    return "" if value is None else str(value).strip()


def read_hg(
    info: dict[str, Any], scratch: Path, churn_path: Path, *, is_bot: Callable[[str, str], bool], max_commits: int,
    timeout: int, log: logging.Logger, steps: Steps, write_json: Callable[[Path, Any], None],
) -> GameSource:
    """One local Mercurial repository, read through a temporary view (see hg_metrics); the working copy is never read."""
    h = hg_metrics.open_repo(Path(str(info.get("repo") or "")), scratch.with_name(scratch.name + "-hgview"), log)
    try:
        return _read_hg(h, info, scratch, churn_path, is_bot=is_bot, max_commits=max_commits, timeout=timeout, log=log,
                        steps=steps, write_json=write_json)
    except BaseException:
        hg_metrics.close_repo(h)
        raise


def _read_hg(
    h: hg_metrics.HgRepo, info: dict[str, Any], scratch: Path, churn_path: Path, *, is_bot: Callable[[str, str], bool],
    max_commits: int, timeout: int, log: logging.Logger, steps: Steps, write_json: Callable[[Path, Any], None],
) -> GameSource:
    name = h.repo.name
    warnings: list[str] = []
    before = hg_metrics.fingerprint(h)
    pin_rev, pin_node = hg_metrics.tip(h)
    if pin_rev < 0:
        raise hg_metrics.HgError(f"{name} has no commits")
    log.info("hg %s: pinned at r%s %s", name, pin_rev, pin_node)
    commits = hg_metrics.read_commits(h, f"0:{pin_rev}", timeout)
    by_rev = {c.rev: c for c in commits}
    parents = {c.rev: (c.p1, c.p2) for c in commits}

    sel = hg_metrics.select(h, commits, name=name, given_rev=_hg_rev_given(info),
                            given_heads=[str(n) for n in info.get("heads") or []],
                            given_branch=str(info.get("branch") or "").strip())
    warnings.extend(sel.warnings)
    history, secret, rule, heads, chosen, chosen_by, branch = (
        sel.history, sel.secret, sel.rule, sel.heads, sel.chosen, sel.chosen_by, sel.branch)
    lines = chosen.rev
    log.info("hg %s: lines from %s r%s %s; commits: %s", name, branch, lines, chosen.node, rule)

    kept = {r: by_rev[r] for r in sorted(history)}
    names, name_warnings = hg_metrics.author_names(kept.values())
    warnings.extend(name_warnings)
    undated = sum(1 for c in kept.values() if c.when <= 0)
    if undated:
        warnings.append(f"{undated} commits have no real date (time 0, 1970): they are counted without a date")
    commit_rows = [{"change": c.rev, "user": names.get(c.author, c.author), "email": hg_metrics.split_author(c.author)[1],
                    "date": c.date, "in_period": not hg_metrics.is_convert_tags_commit(c), "desc": c.desc, "files": [hg_metrics.tree_path(p) for p in c.files]} for c in sorted(kept.values(), key=lambda c: -c.rev)]
    merges = sum(1 for c in kept.values() if c.is_merge)

    details = max_commits > 0
    steps.start(2, f"Reading the lines changed in the newest {max_commits:,} commits" if details
                else "Saving commit messages and finding merges")
    lfs_at = hg_metrics.lfs_files(h, lines)
    exclude = sorted({p for c in kept.values() for p in (*c.lfs, *c.files) if p in c.lfs or p.startswith(".hglf/")}
                     | set(lfs_at))
    detail_timeout = hg_metrics.DETAIL_TIMEOUT or timeout
    counts = hg_metrics.export_commits_jsonl(
        h, f"0:{pin_rev} and not secret()", kept, churn_path, names=names, is_bot=is_bot, max_commits=max_commits,
        timeout=detail_timeout, log=log, write_json=write_json, exclude=exclude, details=details, tick=steps.tick)
    if counts["missing"]:
        warnings.append(f"the line counts of {len(counts['missing']):,} of {len(kept):,} commits are missing (they ran out "
                        f"of time; HG_DETAIL_TIMEOUT, {detail_timeout:g}s), so the AI evidence from commit sizes is "
                        "incomplete; LoC, the commit count, contributors and the development period are complete")

    steps.start(3, "Listing the project's files")
    files_at = hg_metrics.manifest(h, lines)
    # Last change of every file: the newest ancestor of the measured commit that lists it (a clean merge lists none).
    at_lines = {hg_metrics.tree_path(p) for p in files_at}
    last_change: dict[str, dict[str, Any]] = {}
    for rev in sorted(hg_metrics.ancestors(parents, [lines]), reverse=True):
        c = by_rev[rev]
        for path in c.files:
            rel = hg_metrics.tree_path(path)
            if rel in at_lines and rel not in last_change:
                last_change[rel] = {"change": c.rev, "user": names.get(c.author, c.author), "date": c.date}

    steps.start(4, "Exporting the files from the repository", _downloaded(scratch, len(files_at)))
    exported = hg_metrics.export(h, lines, scratch, files_at, lfs_at, log)
    placeholders = exported["largefiles_placeholders"] + exported["lfs_placeholders"]
    if placeholders:
        warnings.append(f"{placeholders} files are largefiles or LFS files: their contents were not read or downloaded, "
                        "so they are empty placeholders and any lines in them are not counted")
    if exported["names_not_utf8"]:
        warnings.append(f"{exported['names_not_utf8']} file or folder names are not UTF-8 (the repository was probably made "
                        "on Windows): they are read as Windows-1252, so a letter in them may be shown wrongly")
    subs = hg_metrics.subrepos(scratch)
    if subs:
        warnings.append(f"subrepositories are not read, so their lines are missing: {', '.join(subs)}")

    record: dict[str, Any] = {
        "repo": name, "hg_version": hg_metrics.hg_version(), "requirements": h.requirements, "view": h.view_kind,
        "pin": {"rev": pin_rev, "node": pin_node}, "history_rule": rule,
        "heads": [by_rev[r].node for r in heads], "heads_given": bool(info.get("heads")),
        "lines": {"branch": branch, "rev": lines, "node": chosen.node, "closed": chosen.closes,
                  "bookmarks": chosen.bookmarks, "chosen_by": chosen_by},
        "commits": len(kept), "secret_left_out": len(secret), "undated": undated, "export": exported,
        "line_counts": {"counted": counts["counted"], "missing": len(counts["missing"]),
                        "timed_out": counts["timed_out"], "capped": counts["capped"]},
    }
    record_path = churn_path.parent / "hg_source.json"
    write_json(record_path, record)
    pinned = {pin_rev: pin_node, lines: chosen.node}

    def finish() -> list[str]:
        """Someone may commit or pull during the run: that is no error, but the pinned commits must still be there."""
        after = hg_metrics.fingerprint(h)
        changed = sum(1 for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        out = []
        if changed:
            if h.view_kind == "link":
                text = hg_metrics.run_hg(h, "log", "-r", "+".join(f"rev({r})" for r in pinned), "-T", "{rev} {node}\n")
                now = {int(r): n for r, n in (line.split() for line in text.decode().splitlines())}
                if now != pinned:
                    raise hg_metrics.HgError("the pinned commits were removed or renumbered during the run (the history "
                                             "was rewritten, e.g. with strip); run again")
            out.append(f"the repository changed during the run ({changed} files in .hg; someone may have committed or "
                       f"pulled): every number is still as of the pinned commit {pin_node[:12]}")
        record["repo_check"] = {"changed_files": changed, "pinned_still_valid": True}
        write_json(record_path, record)
        return out

    return GameSource(
        tree=scratch, scratch=True, tree_source="exported commit", branch=branch, revision=lines, commits=commit_rows,
        merges=merges, last_change=last_change, blame=lambda rel: hg_metrics.blame(h, lines, rel),
        to_tree_path=hg_metrics.tree_path, warnings=warnings, finish=finish, cleanup=lambda: hg_metrics.close_repo(h),
        automated_users=frozenset({hg_metrics.CONVERT_ACCOUNT}),
    )
