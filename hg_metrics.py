"""Mercurial: reads one local ``.hg`` repository, read only, through a temporary view.

Safety
  * Every hg command goes through ``run_hg``, which checks it against an allowlist (``_guard``): reading commands only.
  * The repository's own ``.hg/hgrc`` is never loaded (``HGRCSKIPREPO=1``), nor any user or system configuration
    (``HGRCPATH`` empty), so no extension or hook named there can run. ``trusted.*`` is never set.
  * hg writes caches into ``.hg/cache`` even when it only reads. So hg never opens the client's repository: it opens a
    *view*, a ``.hg`` folder of our own whose ``store`` is a link (a symlink; on Windows a directory junction) to the
    client's ``.hg/store``, with copies of what lives outside the store (``requires``, ``bookmarks``, ``localtags``).
    Caches land in the view. If no link can be made, the store is copied after a free-space check.
  * A link is always removed by itself before the folder around it is deleted (``remove_tree``), so a delete never goes
    through it into the client's store, also after a run that was killed.
  * largefiles and LFS contents are never read or fetched: they become empty placeholders.

File names: hg keeps them as bytes. On Windows it writes them with the ANSI code page, elsewhere as they are, so paths
from hg's output are decoded the same way (``fs_decode``) to match the exported files. Messages and names are UTF-8.

Revision numbers are local to a clone; the full hashes of the pinned commits and of every head are what repeat a run.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import game_metrics

HG_VERSION = "7.2.6"  # requirements-hg.txt
# The pinned Mercurial of the profiler's own Python, never another hg on PATH; -I keeps PYTHONPATH and the current
# folder out of it.
HG_COMMAND = [sys.executable, "-I", "-c", "from mercurial import dispatch; dispatch.run()"]
DETAIL_TIMEOUT = float(os.environ.get("HG_DETAIL_TIMEOUT") or 0)  # seconds for the line counts; 0: the history timeout
SEP, REC, LIST = "\x1f", "\x1e", "\x1d"
VIEW_MARKER = "LH2-HG-VIEW"
NODE = re.compile(r"^[0-9a-f]{40}$")
_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
_LINK_TAGS = {0xA0000003, 0xA000000C}  # IO_REPARSE_TAG_MOUNT_POINT (junction), IO_REPARSE_TAG_SYMLINK
_UNSUPPORTED = {
    "narrowhg": "a narrow clone, which holds only part of the files",
    "narrowhg-experimental": "a narrow clone, which holds only part of the files",
    "remotefilelog": "a shallow clone, which holds only part of the history",
    "exp-remotefilelog-repo-req-1": "a shallow clone, which holds only part of the history",
}


class HgError(RuntimeError):
    pass


def hg_available() -> bool:
    return importlib.util.find_spec("mercurial") is not None


def hg_version() -> str:
    try:
        out = subprocess.run([*HG_COMMAND, "version", "-q"], capture_output=True, env=hg_env(), timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    m = re.search(rb"version ([^)\s]+)", out)
    return m.group(1).decode() if m else ""


def hg_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("HG")}
    env.update(HGPLAIN="1", HGENCODING="utf-8", HGENCODINGMODE="replace", HGRCPATH="", HGRCSKIPREPO="1")
    return env


# Elsewhere than Windows, names hg stores that are not UTF-8 (a repository made on Windows stores them in its ANSI
# code page): decoded name -> the bytes hg stores, so that commands still name the file as hg knows it.
_RAW_NAMES: dict[str, bytes] = {}


def _decode_part(part: bytes) -> str:
    try:
        return part.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return part.decode("cp1252")  # Western Windows, the usual source of such names
    except UnicodeDecodeError:
        return part.decode("latin-1")  # the five bytes cp1252 leaves undefined


def fs_decode(raw: bytes) -> str:
    """A file name from hg's output. On Windows decoded the way hg writes it to disk (the ANSI code page). Elsewhere
    UTF-8; a part that is not UTF-8 is read as Windows-1252, and ``export`` renames it the same way in the tree."""
    if os.name == "nt":
        return raw.decode("mbcs", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        name = "/".join(_decode_part(part) for part in raw.split(b"/"))
        _RAW_NAMES[name] = raw
        return name


def fs_encode(name: str) -> bytes:
    """The bytes hg stores for a name ``fs_decode`` gave."""
    if os.name == "nt":
        return name.encode("mbcs", "replace")
    return _RAW_NAMES.get(name) or name.encode("utf-8", "surrogateescape")


def hg_arg(name: str) -> str:
    """A file name as a command-line argument that reaches hg as the bytes it stores."""
    return name if os.name == "nt" else os.fsdecode(fs_encode(name))


def _rename_legacy_names(tree: Path, names: Iterable[str]) -> int:
    """Give what ``hg archive`` wrote under names that are not UTF-8 the names ``fs_decode`` gave (only in our own export
    folder). On disk such a name is the raw bytes, or, on a file system that takes UTF-8 only (a Windows folder mounted
    into Docker), the bytes with U+FFFD for each one it could not read. Returns how many files and folders were renamed."""
    if os.name == "nt":
        return 0
    count, done = 0, set()
    for name in names:
        raw = _RAW_NAMES.get(name)
        if raw is None:
            continue
        if raw.startswith(b".hglf/"):
            raw = raw[len(b".hglf/"):]  # a largefile is exported under its own name
        here = os.fsencode(tree)
        for part in raw.split(b"/"):
            good = _decode_part(part).encode("utf-8")
            target = os.path.join(here, good)
            if good != part and target not in done:
                found = [c for c in (os.path.join(here, part), os.path.join(here, part.decode("utf-8", "replace").encode()))
                         if c != target and os.path.lexists(c)]
                if found:
                    if os.path.lexists(target):
                        raise HgError(f"two names in {os.fsdecode(here)!r} differ only in their encoding "
                                      f"({_decode_part(part)!r}); rename one of them in the repository")
                    os.rename(found[0], target)
                    count += 1
                done.add(target)
            here = target
    return count


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


# --------------------------------------------------------------------------- deleting without following links


def _is_link(path: str | Path) -> bool:
    """A symlink or a Windows junction: its target must never be deleted with it."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT) and getattr(st, "st_reparse_tag", 0) in _LINK_TAGS


def _unlink(path: str | Path) -> None:
    """Remove a link itself. ``rmdir`` removes a junction or a directory symlink on Windows without touching its target."""
    if os.name == "nt" and os.path.isdir(path):
        os.rmdir(path)
    else:
        os.unlink(path)


def _force(func: Callable[..., Any], path: str, _exc: Any) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    func(path)


def remove_tree(path: Path, *, ignore_errors: bool = True) -> bool:
    """Delete ``path`` and everything below it, never through a link.

    Every link below it (or ``path`` itself, if it is one) is removed by itself first, and only then is the rest
    deleted. If a link cannot be removed, nothing else is deleted, so a delete can never reach the link's target.
    Returns whether ``path`` is gone."""
    try:
        if not os.path.lexists(path):
            return True
        if _is_link(path):
            _unlink(path)
            return True
        for root, dirs, files in os.walk(path, topdown=True, followlinks=False):
            kept = []
            for name in dirs:
                sub = os.path.join(root, name)
                if _is_link(sub):
                    _unlink(sub)
                else:
                    kept.append(name)
            dirs[:] = kept  # never walk into a link
            for name in files:
                if _is_link(os.path.join(root, name)):
                    os.unlink(os.path.join(root, name))
        for attempt in range(10):  # on Windows an hg of a killed run may still hold a file for a moment
            try:
                if sys.version_info >= (3, 12):
                    shutil.rmtree(path, onexc=_force)
                else:
                    shutil.rmtree(path, onerror=_force)
                return True
            except OSError:
                if attempt == 9:
                    raise
                time.sleep(0.5)
        return True
    except OSError:
        if not ignore_errors:
            raise
        return not os.path.lexists(path)


# --------------------------------------------------------------------------- the view


@dataclass
class HgRepo:
    """A client's repository as hg sees it: through ``view``, a folder of ours."""

    repo: Path  # the client's folder; hg never opens it
    work: Path  # our folder for this repository: the view, the empty largefiles cache, pattern files
    view: Path
    view_kind: str  # "link" or "copy"
    requirements: list[str]
    config: list[str] = field(default_factory=list)  # --config pairs for largefiles and LFS
    store: Path = Path()  # the client's store (for the before/after check)

    @property
    def largefiles(self) -> bool:
        return "largefiles" in self.requirements

    @property
    def lfs(self) -> bool:
        return "lfs" in self.requirements


def _lines(path: Path) -> list[str]:
    try:
        return [x.strip() for x in path.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
    except OSError:
        return []


def _link(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))  # no admin rights needed, unlike a symlink
    else:
        os.symlink(target, link, target_is_directory=True)


def _tree_bytes(folder: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(folder, followlinks=False):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _check_space(where: Path, need: int, what: str) -> None:
    free = shutil.disk_usage(where).free
    if need * 1.1 + (64 << 20) > free:
        raise HgError(f"not enough free disk space for {what}: {need / (1 << 20):,.0f} MB needed, "
                      f"{free / (1 << 20):,.0f} MB free in {where}")


def open_repo(repo: Path, work: Path, log: logging.Logger | None = None) -> HgRepo:
    """Make the view of ``repo`` in ``work`` (removing a view a killed run left there). Raises HgError."""
    repo = Path(repo).expanduser().resolve()
    hgdir = repo / ".hg"
    if not hgdir.is_dir():
        raise HgError(f"{repo.name}: not the top folder of a Mercurial repository (it has no .hg folder)")
    requires = _lines(hgdir / "requires")
    source = hgdir
    if {"shared", "relshared"} & set(requires):
        raw = (hgdir / "sharedpath").read_bytes().strip()
        target = Path(raw.decode("mbcs") if os.name == "nt" else os.fsdecode(raw))
        source = (target if target.is_absolute() else hgdir / target).resolve()
        source_requires = _lines(source / "requires")
    else:
        source_requires = requires
    store = source / "store"
    # A share-safe repository (the default since Mercurial 6.1) lists "store" in store/requires.
    every = set(requires) | set(source_requires) | set(_lines(store / "requires"))
    if "store" not in every or not store.is_dir():
        raise HgError(f"{repo.name} uses the old repository layout without a store folder (Mercurial before 0.9.2); "
                      "make a converted copy with `hg clone --pull <folder> <new folder>` and profile that copy")
    for name, what in _UNSUPPORTED.items():
        if name in every:
            raise HgError(f"{repo.name} is {what}; profile a full clone instead")

    remove_tree(work, ignore_errors=False)
    view = work / "view"
    meta = view / ".hg"
    meta.mkdir(parents=True)
    (work / VIEW_MARKER).write_text(f"temporary view of {repo}; the store is a link, never delete through it\n",
                                    encoding="utf-8")
    (meta / "requires").write_text("".join(f"{r}\n" for r in source_requires if r not in ("shared", "relshared")),
                                   encoding="utf-8")
    shared = set(_lines(hgdir / "shared")) if source != hgdir else set()
    for name, base in (("bookmarks", source if "bookmarks" in shared else hgdir), ("localtags", hgdir)):
        if (base / name).is_file():
            shutil.copyfile(base / name, meta / name)
    kind = "link"
    try:
        _link(store, meta / "store")
    except OSError as exc:
        kind = "copy"
        if log:
            log.warning("hg %s: the store could not be linked (%s); copying it", repo.name, exc)
        try:
            _check_space(work, _tree_bytes(store), "a copy of the repository's store")
            shutil.copytree(store, meta / "store", symlinks=True)
        except (OSError, HgError) as exc2:
            remove_tree(work)
            raise HgError(f"{repo.name}: no temporary view could be made (no link: {exc}; no copy: {exc2})") from exc2
    config: list[str] = []
    if "largefiles" in every:
        cache = work / "largefiles-placeholders"
        cache.mkdir()
        config += ["--config", "extensions.largefiles=", "--config", f"largefiles.usercache={cache}"]
    if "lfs" in every:
        config += ["--config", "extensions.lfs=", "--config", "lfs.url=null://"]
    return HgRepo(repo=repo, work=work, view=view, view_kind=kind, requirements=sorted(every), config=config, store=store)


def close_repo(h: HgRepo) -> bool:
    return remove_tree(h.work)


def fingerprint(h: HgRepo) -> dict[str, tuple[int, int]]:
    """Size and modification time of each file in the client's ``.hg`` and store: shows a commit or a pull during the
    run. Read with the file system only."""
    out: dict[str, tuple[int, int]] = {}
    for base in {h.repo / ".hg", h.store}:
        for root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs if not _is_link(os.path.join(root, d))]
            for name in files:
                path = os.path.join(root, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                out[path] = (st.st_size, st.st_mtime_ns)
    return out


# --------------------------------------------------------------------------- running hg

_COMMANDS = {"log", "files", "annotate", "archive", "cat", "version"}
_CONFIG_KEYS = {"extensions.largefiles", "extensions.lfs", "lfs.url", "largefiles.usercache", "ui.archivemeta"}
_REFUSED = {"--hidden", "--cwd", "--repository", "-R", "--config", "--debugger", "--profile", "--remote", "--ssh",
            "--remotecmd", "--insecure", "-e", "--subrepos", "-S"}


def _guard(argv: list[str]) -> None:
    """Refuse anything but the reading commands we use, with our own options only."""
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        flag = argv[i]
        if flag == "--config":
            key = argv[i + 1].partition("=")[0] if i + 1 < len(argv) else ""
            if key not in _CONFIG_KEYS:
                raise HgError(f"hg --config {key} refused")
            i += 2
        elif flag == "-R":
            i += 2
        elif flag == "--noninteractive":
            i += 1
        else:
            raise HgError(f"hg option {flag} refused")
    command = argv[i] if i < len(argv) else ""
    if command not in _COMMANDS:
        raise HgError(f"hg {command or '(no command)'} refused: only reading commands are allowed")
    rest = argv[i + 1:]
    bad = [a for a in rest if a in _REFUSED]
    if bad:
        raise HgError(f"hg {command} {bad[0]} refused")
    if command == "cat" and not (len(rest) > 2 and rest[0] == "-r" and all(a.startswith("path:.hglf/") for a in rest[2:])):
        raise HgError("hg cat is allowed for the largefiles placeholders (.hglf/...) only")


def _argv(h: HgRepo, args: Iterable[str], config: Iterable[str] = ()) -> list[str]:
    argv = ["--noninteractive", "-R", str(h.view), *h.config, *config, *args]
    _guard(argv)
    return argv


def run_hg(h: HgRepo, *args: str, config: Iterable[str] = (), timeout: float = 300) -> bytes:
    argv = _argv(h, args, config)
    proc = subprocess.run([*HG_COMMAND, *argv], capture_output=True, env=hg_env(), timeout=timeout, cwd=str(h.view))
    if proc.returncode != 0:
        detail = _text(proc.stderr or proc.stdout).strip().splitlines()
        raise HgError(f"hg {args[0]} failed: {' / '.join(detail)[:300] or f'exit {proc.returncode}'}")
    return proc.stdout


def _stream(h: HgRepo, args: Iterable[str], timeout: float, log: logging.Logger | None) -> Iterator[bytes]:
    """stdout in chunks while hg runs; past ``timeout`` hg is stopped and TimeoutExpired raised."""
    args = list(args)
    argv = _argv(h, args)
    with tempfile.TemporaryFile() as err:  # a file, not a pipe: an unread full pipe would stall hg
        proc = subprocess.Popen([*HG_COMMAND, *argv], stdout=subprocess.PIPE, stderr=err, env=hg_env(), cwd=str(h.view))
        deadline = time.monotonic() + timeout
        watchdog = threading.Timer(max(0.0, timeout), proc.kill)  # also when hg is silent for a long time
        watchdog.start()
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read1(1 << 16)
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if not chunk:
                    break
                yield chunk
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
            proc.wait()
        if proc.returncode != 0:
            err.seek(0)
            raise HgError(f"hg {args[0]} failed: {_text(err.read()).strip()[:300]}")


# --------------------------------------------------------------------------- history


@dataclass
class Commit:
    rev: int
    node: str
    phase: str
    p1: int
    p2: int
    branch: str
    when: int  # unix time; 0 for a commit without a real date
    date: str  # ISO 8601 in UTC, as the other systems give it; "" without a real date
    author: str
    closes: bool
    files: list[str]  # added and modified, as hg names them (largefiles as .hglf/...)
    lfs: list[str]
    bookmarks: list[str]
    desc: str
    added: list[str] = field(default_factory=list)  # of ``files``, the ones the commit added
    removed: list[str] = field(default_factory=list)

    @property
    def is_merge(self) -> bool:
        return self.p2 != -1


def tip(h: HgRepo) -> tuple[int, str]:
    rev, _, node = _text(run_hg(h, "log", "-r", "tip", "-T", "{rev}" + SEP + "{node}")).partition(SEP)
    return int(rev or -1), node


def read_commits(h: HgRepo, revset: str, timeout: float) -> list[Commit]:
    """Every visible commit of ``revset``, oldest first. Hidden (obsolete) commits are not visible."""
    fields = ["{rev}", "{node}", "{phase}", "{p1rev}", "{p2rev}", "{branch}", "{date|hgdate}", "{author}", "{get(extras, 'close')}", "{join(file_adds, '" + LIST + "')}",
              "{join(file_mods, '" + LIST + "')}",
              "{join(file_dels, '" + LIST + "')}", "{join(lfs_files, '" + LIST + "')}" if h.lfs else "",
              "{join(bookmarks, '" + LIST + "')}", "{desc}"]
    out = run_hg(h, "log", "-r", revset, "-T", SEP.join(fields) + REC, timeout=timeout)
    commits = []
    for raw in out.split(REC.encode()):
        parts = raw.split(SEP.encode())
        if len(parts) < len(fields):
            continue
        rev, node, phase, p1, p2, branch, hgdate, author, close, adds, mods, dels, lfs, marks = parts[:14]
        when = int(float(_text(hgdate).split()[0] or 0))  # seconds since 1970 in UTC; the offset is the author's zone
        added = [fs_decode(p) for p in adds.split(LIST.encode()) if p]
        names = added + [fs_decode(p) for p in mods.split(LIST.encode()) if p]
        commits.append(Commit(
            rev=int(rev), node=_text(node), phase=_text(phase), p1=int(p1), p2=int(p2), branch=_text(branch),
            when=when, date=datetime.fromtimestamp(when, tz=timezone.utc).isoformat() if when > 0 else "",
            author=_text(author), closes=_text(close) == "1",
            files=names, lfs=[fs_decode(p) for p in lfs.split(LIST.encode()) if p],
            bookmarks=[_text(b) for b in marks.split(LIST.encode()) if b], desc=_text(SEP.encode().join(parts[14:])),
            added=added, removed=[fs_decode(p) for p in dels.split(LIST.encode()) if p],
        ))
    return sorted(commits, key=lambda c: c.rev)


def ancestors(parents: dict[int, tuple[int, int]], start: Iterable[int]) -> set[int]:
    seen: set[int] = set()
    todo = [r for r in start if r >= 0]
    while todo:
        rev = todo.pop()
        if rev in seen or rev not in parents:
            continue
        seen.add(rev)
        todo.extend(p for p in parents[rev] if p >= 0)
    return seen


def descendants(commits: list[Commit], start: int) -> set[int]:
    seen = {start}
    for c in commits:  # oldest first: parents come before children
        if c.p1 in seen or c.p2 in seen:
            seen.add(c.rev)
    return seen


def heads_of(commits: Iterable[Commit], revs: set[int]) -> list[int]:
    """Commits of ``revs`` with no child in ``revs``."""
    has_child = {p for c in commits if c.rev in revs for p in (c.p1, c.p2)}
    return sorted(r for r in revs if r not in has_child)


MAIN_BOOKMARKS = ("main", "master", "trunk", "default")  # the names a converted Git repository gives its main line


def pick_head(open_heads: list[Commit]) -> tuple[Commit, str]:
    """The open head whose files are measured, and why: the ``@`` bookmark, then a bookmark named main, master, trunk or
    default, then the newest (a guess: a converted Git repository's newest head can be its gh-pages website)."""
    for mark in ("@", *MAIN_BOOKMARKS):
        for c in open_heads:
            if mark in c.bookmarks:
                return c, f"bookmark {mark}"
    newest = max(open_heads, key=lambda c: (c.when, c.rev))
    return newest, "newest head" if len(open_heads) > 1 else "only head"


def branch_heads(commits: list[Commit], revs: set[int], branch: str) -> list[Commit]:
    """Heads of a named branch: its commits with no child on the same branch."""
    on = {c.rev: c for c in commits if c.rev in revs and c.branch == branch}
    has_child = {p for c in on.values() for p in (c.p1, c.p2)}
    return [c for r, c in sorted(on.items()) if r not in has_child]


AUTHOR = re.compile(r"^\s*(?P<name>.*?)\s*<(?P<email>[^<>]*)>\s*$")


def split_author(author: str) -> tuple[str, str]:
    """``("Bob", "bob@x.com")`` from ``Bob <bob@x.com>``; ``("", "bob@x.com")`` from an address alone."""
    m = AUTHOR.match(author)
    if m:
        return m.group("name").strip().strip('"'), m.group("email").strip()
    text = author.strip()
    if "@" in text and " " not in text:
        return "", text
    return text, ""


def author_names(commits: Iterable[Commit]) -> tuple[dict[str, str], list[str]]:
    """The name to count for each author string, and warnings.

    The email is dropped, so one person with two addresses counts once. An address without a name takes the name the
    same address has on other commits, else the part before the ``@``; when that makes different addresses one person,
    a warning says so."""
    by_email: dict[str, dict[str, int]] = {}
    authors = {c.author for c in commits}
    for author in authors:
        name, email = split_author(author)
        if name and email:
            counts = by_email.setdefault(email.lower(), {})
            counts[name] = counts.get(name, 0) + sum(1 for c in commits if c.author == author)
    names: dict[str, str] = {}
    guessed: dict[str, set[str]] = {}
    emails_of: dict[str, set[str]] = {}
    for author in sorted(authors):
        name, email = split_author(author)
        if not name and email:
            known = by_email.get(email.lower())
            if known:
                name = max(known.items(), key=lambda kv: (kv[1], kv[0]))[0]
            else:
                name = email.split("@", 1)[0]
                guessed.setdefault(name.casefold(), set()).add(email.lower())
        names[author] = name
        if email:
            emails_of.setdefault(name.casefold(), set()).add(email.lower())
    warnings = []
    for key, emails in sorted(guessed.items()):
        if len(emails_of.get(key, set())) > 1:
            warnings.append(f"{len(emails_of[key])} different email addresses are counted as one person, "
                            f"\"{key}\", because at least one of them has no name (the part before the @ is used)")
    return names, warnings


# ``hg convert`` commits as this account, for example the "update tags" commit it adds itself on the day of the conversion.
CONVERT_ACCOUNT = "convert-repo"


def is_convert_tags_commit(c: Commit) -> bool:
    """The "update tags" commit ``hg convert`` makes: its date is the conversion's, not the project's."""
    return c.author.strip().casefold() == CONVERT_ACCOUNT and c.desc.strip() == "update tags"


def resolve_rev(h: HgRepo, spec: str) -> str:
    """The full hash of one commit given as a hash (or its start), a revision number, a tag, a bookmark or a branch."""
    spec = spec.strip()
    if re.fullmatch(r"-?\d+", spec):
        revset = f"rev({int(spec)})"
    elif re.fullmatch(r"[0-9a-fA-F]{6,40}", spec):
        revset = f"id('{spec.lower()}')"
    elif re.fullmatch(r"[\w.@/+-]+", spec) and "::" not in spec:
        revset = f"'{spec}'"  # a name: quoted, so it is never read as a revset expression
    else:
        raise HgError(f"not a commit: {spec!r} (give a hash, a revision number, a tag, a bookmark or a branch)")
    try:
        nodes = _text(run_hg(h, "log", "-r", revset, "-T", "{node}\n")).split()
    except HgError as exc:
        raise HgError(f"commit {spec!r} is not in this repository ({exc})") from exc
    if len(nodes) != 1:
        raise HgError(f"commit {spec!r} is not in this repository")
    return nodes[0]


def manifest(h: HgRepo, rev: int) -> dict[str, int]:
    """``{path: size}`` of the files at ``rev``, as hg names them (largefiles as their .hglf placeholder)."""
    out = run_hg(h, "files", "-r", str(rev), "-T", "{path}" + SEP + "{size}" + REC, timeout=600)
    files = {}
    for raw in out.split(REC.encode()):
        path, _, size = raw.rpartition(SEP.encode())
        if path:
            files[fs_decode(path)] = int(size or 0)
    return files


def lfs_files(h: HgRepo, rev: int) -> list[str]:
    if not h.lfs:
        return []
    out = run_hg(h, "files", "-r", str(rev), "-T", "{path}" + REC, "set:lfs()", timeout=600)
    return [fs_decode(p) for p in out.split(REC.encode()) if p]


def tree_path(path: str) -> str:
    """Where a history path is in the exported tree: a largefile's ``.hglf/x`` placeholder name is ``x``."""
    return path[6:] if path.startswith(".hglf/") else path


def export(h: HgRepo, rev: int, dest: Path, files: dict[str, int], lfs: list[str],
           log: logging.Logger | None = None) -> dict[str, Any]:
    """``hg archive`` of ``rev`` into ``dest``. largefiles and LFS files become empty placeholders: their contents are
    never read or fetched."""
    large = [p for p in files if p.startswith(".hglf/")]
    skip = set(large) | set(lfs)
    need = sum(size for path, size in files.items() if path not in skip)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _check_space(dest.parent, need, f"exporting {h.repo.name}")
    remove_tree(dest, ignore_errors=False)
    if large:
        # An empty file per largefile in our own cache: archive takes it instead of the real one. A placeholder
        # (.hglf/...) holds only the largefile's hash.
        cache = h.work / "largefiles-placeholders"
        for start in range(0, len(large), 100):
            out = run_hg(h, "cat", "-r", str(rev), *("path:" + hg_arg(p) for p in large[start:start + 100]), timeout=600)
            for digest in _text(out).split():
                if re.fullmatch(r"[0-9a-f]{40}", digest):
                    (cache / digest).write_bytes(b"")
    args = ["archive", "-r", str(rev), "-t", "files"]
    if lfs:
        listing = h.work / "lfs-files.txt"
        listing.write_bytes(b"".join(fs_encode(p) + b"\n" for p in lfs))
        args += ["-X", f"listfile:{listing}"]
    run_hg(h, *args, str(dest), config=["--config", "ui.archivemeta=false"], timeout=3600)
    renamed = _rename_legacy_names(dest, files)
    for path in lfs:
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"")
    (dest / ".hg_archival.txt").unlink(missing_ok=True)
    if log:
        log.info("hg %s: exported r%s (%s files, %s placeholders)", h.repo.name, rev, len(files), len(skip))
    return {"files": len(files), "bytes": need, "largefiles_placeholders": len(large), "lfs_placeholders": len(lfs),
            "names_not_utf8": renamed}


def subrepos(tree: Path) -> list[str]:
    try:
        text = (tree / ".hgsub").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [line.split("=", 1)[0].strip() for line in text.splitlines() if "=" in line and not line.lstrip().startswith("#")]


def blame(h: HgRepo, rev: int, path: str, timeout: float = 300) -> list[int]:
    """The revision that last changed each line of ``path`` at ``rev``. ``-w``: whitespace-only changes are ignored, as
    with Subversion and Perforce. Only revision numbers are printed, never the lines."""
    out = run_hg(h, "annotate", "-r", str(rev), "-w", "-T", "{lines % '{rev} '}", "path:" + hg_arg(path), timeout=timeout)
    return [int(x) for x in out.split()]


# --------------------------------------------------------------------------- line counts per commit


def _diff_path(line: bytes) -> str:
    """The file of a ``diff --git a/X b/X`` line when no ---/+++ line follows (binary, empty or mode-only)."""
    body = line[len(b"diff --git a/"):].rstrip(b"\r\n")
    half = (len(body) - 3) // 2
    if body[half:half + 3] == b" b/" and body[:half] == body[half + 3:]:
        return fs_decode(body[:half])
    return fs_decode(body.rsplit(b" b/", 1)[-1])


def _count(lines: list[bytes]) -> list[dict[str, Any]]:
    """Per-file added / removed lines of one commit's git-style patch. The lines themselves are only counted."""
    files: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    in_hunk = False
    for line in lines:
        if line.startswith(b"diff --git a/"):
            cur = {"path": _diff_path(line), "additions": 0, "deletions": 0}
            files.append(cur)
            in_hunk = False
        elif cur is None:
            continue
        elif not in_hunk:
            if line.startswith(b"+++ b/"):
                cur["path"] = fs_decode(line[6:].rstrip(b"\r\n").rstrip(b"\t"))  # a tab follows a name with spaces
            elif line.startswith(b"rename to ") or line.startswith(b"copy to "):
                cur["path"] = fs_decode(line.split(b" to ", 1)[1].rstrip(b"\r\n"))
            elif line.startswith(b"@@"):
                in_hunk = True
        elif line.startswith(b"@@"):
            continue
        elif line[:1] == b"+":
            cur["additions"] += 1
        elif line[:1] == b"-":
            cur["deletions"] += 1
    return files


def export_commits_jsonl(
    h: HgRepo, revset: str, keep: dict[int, Commit], out_path: Path, *, names: dict[str, str],
    is_bot: Callable[[str, str], bool], max_commits: int, timeout: float, log: logging.Logger | None = None,
    write_json: Callable[[Path, Any], None] | None = None, exclude: list[str] = (), details: bool = True,
    tick: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """One JSON object per commit, newest first, with its full message and changed files and, with ``details``, its
    line counts, in the shape the other systems write. Merges are written without line counts. Without ``details``
    no patch is read: the log already has the rest.

    One ``hg log -p --git`` stream. ``exclude`` (largefiles placeholders, LFS files) is left out of the patches.
    Past ``timeout`` the commits already read are kept and the rest have no line counts (``missing``)."""
    args = ["log", "-r", f"reverse({revset})", "--git", "-p", "-T", REC + "C" + SEP + "{rev}\n"]
    if exclude:
        listing = h.work / "excluded-from-patches.txt"
        listing.write_bytes(b"".join(fs_encode(p) + b"\n" for p in sorted(set(exclude))))
        args += ["-X", f"listfile:{listing}"]
    counted: dict[int, list[dict[str, Any]]] = {}
    lowest = None  # every commit above this one has been seen or has no patch left after ``exclude``
    timed_out = capped = False
    budget = max_commits if details and max_commits and len(keep) > max_commits else 0
    buf = b""
    head = (REC + "C" + SEP).encode()

    def take(record: bytes) -> bool:
        nonlocal lowest
        first, _, body = record.partition(b"\n")
        if not first.strip().isdigit():
            return True
        rev = int(first)
        lowest = rev
        if rev in keep:
            counted[rev] = [] if keep[rev].is_merge else _count(body.split(b"\n"))
            if tick is not None:
                tick(len(counted), len(keep), "commits")
        return not (budget and len(counted) >= budget)

    def read_patches() -> None:
        nonlocal lowest, capped, buf
        going = True
        for chunk in _stream(h, args, timeout, log):
            buf += chunk
            *done, buf = buf.split(head)
            for record in done:
                if record and not take(record):
                    going = False
                    break
            if not going:
                capped = True
                break
        else:
            if buf:
                take(buf)
            lowest = -1

    if not details:
        lowest = -1  # nothing to read: every commit is written without line counts
    else:
        try:
            read_patches()
        except subprocess.TimeoutExpired:
            timed_out = True
    covered = [r for r in keep if lowest is not None and r > lowest] if not capped else []
    missing = sorted(r for r in keep if r not in counted and r not in covered) if timed_out else []
    rows = {r: counted.get(r, []) for r in [*counted, *covered] if r in keep}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for rev in sorted(rows, reverse=True):
            c = keep[rev]
            name = names.get(c.author, c.author)
            files = rows[rev]
            record = {
                "sha": str(rev), "node": c.node, "author_name": game_metrics.hide_email(name), "author_email": "", "author_date": c.date,
                "subject": c.desc.split("\n", 1)[0], "message": c.desc, "is_bot": bool(is_bot(name, "")),
            }
            added = set(c.added)
            changed = sorted([{"path": tree_path(p), "action": "added" if p in added else "modified"} for p in c.files]
                             + [{"path": tree_path(p), "action": "deleted"} for p in c.removed], key=lambda x: x["path"])
            record.update(files_changed=len(changed), changed_files=changed)
            if details:
                record.update(files=files, additions=sum(f["additions"] for f in files),
                              deletions=sum(f["deletions"] for f in files))
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    if capped and write_json is not None:
        write_json(out_path.parent / "commits_detail_meta.json", {
            "capped": True, "total_commits": len(keep), "detail_commits_exported": len(rows), "detail_limit": max_commits,
            "note": "Per-commit line counts were limited to the newest commits to keep the cost bounded."})
        if log:
            log.warning("commits.jsonl: line counts for the newest %s of %s commits (cost cap)", len(rows), len(keep))
    return {"counted": len(rows), "missing": missing, "timed_out": timed_out, "capped": capped}


# --------------------------------------------------------------------------- which commits count, which files are measured


@dataclass
class Selection:
    history: set[int]  # the commits that count
    secret: set[int]  # left out
    rule: str
    heads: list[int]  # every head of ``history``, closed ones included: their hashes repeat the run
    chosen: Commit  # the commit whose files are measured
    chosen_by: str
    branch: str
    open_heads: list[Commit]  # every open head of ``history``, on every branch (for the UI)
    warnings: list[str]


def _all_branch_heads(commits: list[Commit], revs: set[int]) -> list[Commit]:
    return [c for b in sorted({c.branch for c in commits if c.rev in revs}) for c in branch_heads(commits, revs, b)]


def select(h: HgRepo, commits: list[Commit], *, name: str, given_rev: str = "", given_heads: Iterable[str] = (),
           given_branch: str = "") -> Selection:
    """The commits that count and the commit whose files are measured. Raises HgError with what to do instead.

    History: the ancestors of the given heads; else every shared commit up to the pin (also when the commit given is a
    head of it, as when it was picked among the heads); else, for an older commit, its ancestors and the commits on
    other branches dated on or before it. Secret commits are left out.
    Files: the commit given; else the bookmark given; else the branch's open head with the @ bookmark, then one with a
    main, master, trunk or default bookmark, then the newest (with a warning)."""
    by_rev = {c.rev: c for c in commits}
    by_node = {c.node: c for c in commits}
    parents = {c.rev: (c.p1, c.p2) for c in commits}
    given_heads = [n.strip().lower() for n in given_heads if n.strip()]
    warnings: list[str] = []
    shared = {c.rev for c in commits if c.phase != "secret"}
    chosen: Commit | None = None
    chosen_by = "commit given"
    if given_rev:
        chosen = by_node.get(resolve_rev(h, given_rev))
        if chosen is None:
            raise HgError(f"commit {given_rev} is not in the history up to the pin")
        if chosen.phase == "secret":
            raise HgError(f"commit {given_rev} is secret (private, never shared); give a shared commit")

    if given_heads:
        missing = [n for n in given_heads if n not in by_node]
        if missing:
            raise HgError(f"{len(missing)} of the {len(given_heads)} given heads are not in this repository "
                          f"({', '.join(m[:12] for m in missing)}); pull them first")
        candidate = ancestors(parents, [by_node[n].rev for n in given_heads])
        rule = "ancestors of the given heads"
    elif chosen is not None and chosen in _all_branch_heads(commits, shared):
        candidate = set(by_rev)
        rule = "every commit up to the pin"
        chosen_by = "head given"
    elif chosen is not None:
        later = descendants(commits, chosen.rev)
        dated = [c.rev for c in commits if c.rev not in later and c.when <= chosen.when]
        candidate = ancestors(parents, [chosen.rev, *dated])
        rule = "ancestors of the given commit, and commits on other branches dated on or before it"
        warnings.append(f"only a commit was given ({chosen.node[:12]}): commits on branches not merged into it are "
                        f"taken by their recorded date (on or before {chosen.date[:10] or 'no date'}), so they are "
                        "approximate; give the heads saved in hg_source.json (--hg-heads) to repeat a run exactly")
    else:
        candidate = set(by_rev)
        rule = "every commit up to the pin"
    secret = {r for r in candidate if by_rev[r].phase == "secret"}
    history = candidate - secret
    if secret:
        warnings.append(f"{len(secret)} secret commits are left out: they are private and were never shared")
    if not history:
        raise HgError(f"{name} has no shared commits up to the pin")
    if chosen is not None and chosen.rev not in history:
        raise HgError(f"commit {given_rev} is not an ancestor of the given heads")

    def others(chosen: Commit, heads: list[Commit]) -> str:
        return ", ".join(c.node[:12] + (f" ({', '.join(c.bookmarks)})" if c.bookmarks else "")
                         for c in heads if c is not chosen)

    if chosen is not None:
        branch = chosen.branch
        if given_branch and given_branch != branch and given_branch not in chosen.bookmarks:
            raise HgError(f"commit {given_rev} is on branch {branch}, not {given_branch}")
        open_tips = [c for c in branch_heads(commits, history, branch) if not c.closes]
        if chosen_by == "head given" and len(open_tips) > 1:
            warnings.append(f"branch {branch} has {len(open_tips)} open heads; the one given, {chosen.node[:12]} "
                            f"(r{chosen.rev}), is measured; the others: {others(chosen, open_tips)}")
    else:
        branch = given_branch or "default"
        tips = branch_heads(commits, history, branch)
        marked = [c for c in commits if c.rev in history and given_branch and given_branch in c.bookmarks]
        if not tips and marked:
            # A bookmark (a converted Git repository's master, say): measure the commit it marks.
            chosen, chosen_by, branch = marked[0], f"bookmark {given_branch} given", marked[0].branch
        elif not tips:
            listing = []
            for b in sorted({by_rev[r].branch for r in history}):
                n = sum(1 for c in branch_heads(commits, history, b) if not c.closes)
                if n:
                    listing.append(f"{b} ({n} open head{'' if n == 1 else 's'})")
            marks = sorted({m for r in history for m in by_rev[r].bookmarks})
            hint = "choose the branch whose files are measured with --hg-branch" if not given_branch else "check the name"
            raise HgError(f"{name} has no branch named {branch}; {hint}. Open branches: {', '.join(listing) or 'none'}"
                          + (f"; bookmarks: {', '.join(marks)}" if marks else ""))
        else:
            open_tips = [c for c in tips if not c.closes]
            if open_tips:
                chosen, chosen_by = pick_head(open_tips)
                if len(open_tips) > 1:
                    why = (f"the one with the bookmark {chosen_by.split(' ', 1)[1]}" if chosen_by.startswith("bookmark")
                           else "the newest, as no @, main, master, trunk or default bookmark marks one")
                    warnings.append(f"branch {branch} has {len(open_tips)} open heads; {why}, {chosen.node[:12]} "
                                    f"(r{chosen.rev}), is measured; the others: {others(chosen, open_tips)}")
            else:
                chosen, chosen_by = max(tips, key=lambda c: (c.when, c.rev)), "newest closed head"
                warnings.append(f"branch {branch} is closed; its newest head {chosen.node[:12]} (r{chosen.rev}) is measured")
    open_heads = [c for c in _all_branch_heads(commits, history) if not c.closes]
    return Selection(history=history, secret=secret, rule=rule, heads=heads_of(commits, history), chosen=chosen,
                     chosen_by=chosen_by, branch=branch, open_heads=open_heads, warnings=warnings)
