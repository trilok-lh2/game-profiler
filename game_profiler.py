#!/usr/bin/env python3
"""Profile game codebases kept in Subversion, Plastic SCM (Unity Version Control), Perforce (Helix Core) or Mercurial.

For each project: total, handwritten, data, third-party and generated lines, commit count, contributor count,
development period, and rule-based evidence of AI-written code. LLM_MODE controls optional OpenAI analysis.

Usage:
  SVN_PASSWORD=... python game_profiler.py --svn-url https://host/svn/game/trunk --svn-user alice
  PLASTIC_PASSWORD=... python game_profiler.py --plastic-server host:8087 --plastic-user alice --plastic-repo game
  P4_PASSWORD=... python game_profiler.py --p4-port ssl:host:1666 --p4-user alice --p4-path //depot/Game/Main
  python game_profiler.py --hg-repo /path/to/local/repository

  # Continue an interrupted run
  python game_profiler.py --resume outputs/raw-extracts/raw-extract-HOST-STAMP
"""

from __future__ import annotations

import argparse
import atexit
import csv
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import ai_evidence
import game_metrics
import openai_loc
import game_sources
import hg_metrics
import p4_metrics
import plastic_metrics
import profiler_config as config
import summary_xlsx
import svn_metrics
from progress import Steps

# Extra passes at the end of a run over projects that failed with a retryable error.
DEFAULT_END_RETRY_PASSES = config.integer("EXTRACT_END_RETRY_PASSES", 1, minimum=0)

# Zero skips per-commit line counts.
COMMIT_DETAIL_LIMIT = config.integer("EXTRACT_COMMIT_DETAIL_LIMIT", 0, minimum=0)
HISTORY_TIMEOUT_SECONDS = config.integer("EXTRACT_HISTORY_TIMEOUT", 900)
SCC_TIMEOUT_SECONDS = config.integer("EXTRACT_SCC_TIMEOUT", 600)
RETRYABLE_ERROR_CLASSES = frozenset({"timeout", "network", "filesystem"})
# Wording used when a write to the local disk fails, as opposed to the server refusing us.
LOCAL_WRITE_MARKERS = ("could not write", "unable to write", "could not create", "unable to create", "cannot create",
                       "could not open", "unable to open", "errno 13", "[errno 1]")


BOT_NAME_PATTERNS = [
    re.compile(r, re.I)
    for r in [
        r"\bdependabot\b",
        r"\brenovate\b",
        r"\bsnyk-bot\b",
        r"\bgithub-actions\b",
        r"\bmergify\b",
        r"\bpre-commit-ci\b",
        r"\bwhitesource\b",
        r"\bgreenkeeper\b",
        r"\bimgbot\b",
        r"\[bot\](?!\w)",  # acme[bot]: "\b" after "]" needed a letter next, so the old pattern never matched
    ]
]


# Anything that can end up in a log line, a traceback or a support bundle goes through redact_secrets().
URL_CREDENTIAL_RE = re.compile(r"(https?://)[^/\s:@'\"]+:[^@/\s'\"]+@", re.I)
AUTH_HEADER_RE = re.compile(r"(Authorization\s*[:=]\s*(?:(?:Bearer|Basic|token)\s+)?)\S+", re.I)
P4_SECRET_RE = re.compile(r"(P4PASSWD\s*=\s*)\S+")


def redact_secrets(text: str) -> str:
    """Mask credentials in free text: user:secret@ in URLs and auth headers."""
    if not text:
        return text
    text = URL_CREDENTIAL_RE.sub(r"\1***:***@", text)
    text = re.sub(r"sk-[A-Za-z0-9_-]{12,}", "***", text)
    text = P4_SECRET_RE.sub(r"\1***", text)
    return AUTH_HEADER_RE.sub(r"\1***", text)


class RedactingFormatter(logging.Formatter):
    """Formats as usual, then redacts the whole line, traceback included."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


# total_loc = handwritten + data + third_party + generated.
# The rules are in game_metrics.py and ai_evidence.py.
# The brackets say what is counted, because no column here is a pull request: neither system has them by that name.
MERGE_COLUMN = "merge_count (recorded merges)"
LEGACY_MERGE_COLUMN = "merge_count (SVN/Plastic merges)"
REVIEW_COLUMN = "review_count (Plastic code reviews)"
LOC_FIELDS = ("total_loc", *(f"{bucket}_loc" for bucket in game_metrics.BUCKETS))
SUMMARY_FIELDS = [
    "org",
    "repo",
    "vcs",
    *LOC_FIELDS,
    "open_source_loc_pct",
    "commit_count",
    MERGE_COLUMN,
    REVIEW_COLUMN,
    "contributor_count",
    "development_period",
    "vibe_coded",
    "vibe_reason",
    "warnings",
    "error",
    "error_class",
]


FIELD_SOURCES = {
    "total_loc": "Handwritten + data + third-party + generated LOC, excluding blanks and comments.",
    "handwritten_loc": "First-party source after removing embedded data. Can include AI-written code.",
    "data_loc": "Standalone data, configuration and documentation plus embedded data in first-party source.",
    "generated_loc": "Files written by a tool: generator headers and file names, engine build folders, "
    "files signed by a build tool (automake, Bison ...), minified files.",
    "third_party_loc": "Known package and vendor folders, externals from other repositories, Asset Store and marketplace "
    "origins, a checked-in engine, open-source licences below the project's top level.",
    "open_source_loc_pct": "Same as in codebase-profiler: share of code lines in package-manager folders, under a folder with an "
    "open-source LICENSE / COPYING file (one in the top folder covers the whole project), or with an SPDX tag. It says how "
    "the code is licensed, not who wrote it, and overlaps the other line counts.",
    "commit_count": "Revisions of the whole project (all branches, merges included). Plastic changeset 0 is left out. "
    "Perforce: submitted changelists of the history path (the folder above the branch, or the linked streams). "
    "Mercurial: every shared commit up to the pin; secret (never shared) commits are left out.",
    MERGE_COLUMN: "Merges recorded by the version-control system, on any branch: Subversion and Plastic merges, Perforce "
    "changelists that integrate files from another branch, Mercurial commits with two parents. Creating a branch or tag "
    "does not count. Not the same as pull requests: bringing a branch up to date is a merge too, and work committed "
    "straight to trunk has none.",
    REVIEW_COLUMN: "Code reviews in Plastic, whatever their status: its closest match to pull requests. Empty for "
    "Subversion and Mercurial, which have no reviews, for Perforce (its reviews are in Swarm, a separate server that is "
    "not read), and when the Plastic server could not list them (see warnings). 0 = the team made none.",
    "contributor_count": "Different account names, ignoring case. Names that share an email address count as one person "
    "(Mercurial: the address in the author; Perforce: the Email of the user account; Subversion and Plastic: not joined), "
    "but never on an empty, noreply, localhost, build or other shared address, nor on one used by more than 3 names "
    "(a warning lists the names). GitHub's noreply address of one account (login@ or 12345+login@users.noreply.github.com) "
    "is that person's, so names with the identical one are joined. No output holds an author's or account's email address: an account named by its "
    "address is shown by the part before the @ (only a real address, with a dot after the @: \"chatouille@work\" is "
    "shown as it is). Build and bot accounts, and Perforce service and operator accounts, "
    "are left out and listed in game_history.json.",
    "development_period": "First to last commit date (UTC). Mercurial: the \"update tags\" commits that hg convert makes "
    "(as convert-repo, on the day of the conversion) are left out; they still count as commits.",
    "vibe_coded": "Yes = one direct trace or a tool file (CLAUDE.md, .cursor) of an AI tool, or two "
    "signals of different kinds (setup, style, history), in some "
    "handwritten code. No = not found, which is not proof that people wrote it. Projects whose last commit is before "
    "2024 are not checked and get No.",
    "vibe_reason": "Which signs were found and how many handwritten lines they cover.",
}


LICENSE_FILE_NAMES = frozenset(
    {
        "license",
        "license.md",
        "license.txt",
        "license.rst",
        "copying",
        "copying.md",
        "copying.txt",
        "licence",
        "licence.md",
        "licence.txt",
    }
)


OSS_LICENSE_MARKERS = (
    re.compile(r"\bMIT\b"),
    re.compile(r"\bApache(?:\s+License)?(?:\s*,?\s*version\s*)?2(\.0)?\b", re.I),
    re.compile(r"\bBSD[- ][23][- ]Clause\b", re.I),
    re.compile(r"\bBSD\b"),
    re.compile(r"\bISC\b"),
    re.compile(r"\bMPL(?:-|\s+)2(\.0)?\b", re.I),
    re.compile(r"\bGNU\s+(Lesser\s+|Affero\s+)?General\s+Public\s+License\b", re.I),
    re.compile(r"\b(?:LGPL|AGPL|GPL)-?[23](?:\.0)?\b", re.I),
    re.compile(r"\bUnlicense\b", re.I),
    re.compile(r"\bCC0\b", re.I),
    re.compile(r"\bBoost\s+Software\s+License\b", re.I),
    re.compile(r"\bArtistic\s+License\b", re.I),
    re.compile(r"\bZlib\b", re.I),
    re.compile(r"\bEclipse\s+Public\s+License\b", re.I),
    re.compile(r"\bMozilla\s+Public\s+License\b", re.I),
)


# Used for third-party code only: open_source_loc_pct reads licences exactly as codebase-profiler does.
LICENSE_WORDING = (
    re.compile(r"\bpermission\s+is\s+hereby\s+granted,\s+free\s+of\s+charge\b", re.I),
    re.compile(r"\bpermission\s+is\s+granted\s+to\s+anyone\s+to\s+use\s+this\s+software\b", re.I),
    re.compile(r"\bredistribution\s+and\s+use\s+in\s+source\s+and\s+binary\s+forms\b", re.I),
)


# A licence file that speaks about the game's own art and content is the team's statement about its own folder.
GAME_CONTENT_WORDING = re.compile(r"\bartwork\b|\bgame content\b|\bin-game\b", re.I)


PROPRIETARY_LICENSE_MARKERS = (
    re.compile(r"\ball\s+rights\s+reserved\b", re.I),
    re.compile(r"\bproprietary\b", re.I),
    re.compile(r"\bconfidential\b", re.I),
    re.compile(r"\bnot\s+licensed\s+for\b", re.I),
)


SPDX_LINE_RE = re.compile(
    r"SPDX-License-Identifier\s*:\s*([^\n*;]+)",
    re.I,
)


OSS_SPDX_IDS = frozenset(
    {
        "mit",
        "apache-2.0",
        "bsd-2-clause",
        "bsd-3-clause",
        "isc",
        "mpl-2.0",
        "gpl-2.0",
        "gpl-3.0",
        "gpl-2.0-only",
        "gpl-2.0-or-later",
        "gpl-3.0-only",
        "gpl-3.0-or-later",
        "lgpl-2.1",
        "lgpl-3.0",
        "agpl-3.0",
        "unlicense",
        "cc0-1.0",
        "bsl-1.0",
        "zlib",
        "epl-2.0",
        "0bsd",
        "openssl",
    }
)


# The same list as in codebase-profiler, so that open_source_loc_pct agrees with it.
CODE_LOC_EXTENSIONS = {
    ".aspx", ".c", ".cc", ".cpp", ".cs", ".cshtml", ".dart", ".fs", ".fsx", ".go", ".groovy", ".h", ".hpp",
    ".java", ".js", ".jsp", ".jsx", ".kt", ".kts", ".m", ".mm", ".php", ".py", ".rb", ".rs", ".scala",
    ".svelte", ".swift", ".ts", ".tsx", ".vue",
}


LOCKFILE_BACKED_DEP_DIRS: tuple[tuple[str, frozenset[str]], ...] = (
    ("vendor", frozenset({"composer.lock", "composer.json", "go.mod", "go.sum"})),
    (
        "node_modules",
        frozenset(
            {
                "package-lock.json",
                "yarn.lock",
                "pnpm-lock.yaml",
                "npm-shrinkwrap.json",
                "package.json",
            }
        ),
    ),
    ("pods", frozenset({"podfile.lock", "podfile"})),
    ("bower_components", frozenset({"bower.json"})),
)


CARTHAGE_MARKERS = frozenset({"cartfile.resolved", "cartfile"})


@dataclass
class RepoTarget:
    org: str  # server host
    full_name: str  # <host>/<project>
    vcs: str  # svn | plastic | p4
    meta: dict[str, Any]  # how to reach it: meta["svn"], meta["plastic"] or meta["p4"], never a password


def safe_name(name: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", name)


def setup_logger(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("raw_extract")
    level_name = config.get("EXTRACT_LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    logger.setLevel(level)
    logger.handlers.clear()
    fmt = RedactingFormatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def _tool_version(command: list[str]) -> str:
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=10,
        )
        text = (proc.stdout or proc.stderr or "").strip().splitlines()
        return text[0] if text else f"exit={proc.returncode}"
    except Exception as exc:
        return f"unavailable ({exc})"


def log_runtime_diagnostics(log: logging.Logger, args: argparse.Namespace) -> None:
    """Write environment details useful for support (never includes secrets)."""
    log.debug("=== Runtime diagnostics ===")
    log.debug("python=%s", sys.version.replace("\n", " "))
    log.debug("platform=%s", sys.platform)
    log.info("scc=%s data=%s workers=%s", _tool_version(["scc", "--version"]), args.data_analysis, args.workers)
    log.debug("workers=%s end_retry_passes=%s resume=%s", args.workers, args.end_retry_passes, args.resume)
    log.debug("output_dir=%s", args.output_dir)
    log.debug("=== End diagnostics ===")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def classify_error(exc: BaseException) -> str:
    """Map an exception to a stable error class for skip/retry decisions."""
    if isinstance(exc, openai_loc.AnalysisError):
        return "openai"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "timeout"
    text = str(exc).lower()
    if "timed out" in text or "timeout" in text:
        return "timeout"
    # "Permission denied" from our own disk (the download could not be written) is not a credentials
    # problem: on a Docker Desktop bind mount it is often transient, so it must not end the repo like auth does.
    if ("permission denied" in text or "operation not permitted" in text or "errno 13" in text) and any(
        marker in text for marker in LOCAL_WRITE_MARKERS
    ):
        return "filesystem"
    if any(
        token in text
        for token in (
            "401",
            "403",
            "authentication",
            "permission denied",
            "access denied",
            "bad credentials",
            "invalid password",
            "invalid token",
        )
    ):
        return "auth"
    if "404" in text or "not found" in text or "does not exist" in text or "couldn't be found" in text:
        return "not_found"
    if any(
        token in text
        for token in (
            "no space left",
            "disk quota",
            "not enough space",
            "errno 28",
        )
    ):
        return "disk_full"
    if any(
        token in text
        for token in (
            "network",
            "connection",
            "could not resolve",
            "truncated",
            "temporary failure",
            "tls",
            "ssl",
            "broken pipe",
            "connection reset",
            "unavailable",
        )
    ):
        return "network"
    return "unknown"


def is_retryable_error_class(error_class: str) -> bool:
    return error_class in RETRYABLE_ERROR_CLASSES


def target_row_key(target: RepoTarget) -> str:
    return target.full_name


def row_key(row: dict[str, Any]) -> str:
    return f"{row.get('org') or ''}/{row.get('repo') or ''}".strip("/")


@dataclass
class JobCheckpoint:
    """Persist per-repo progress so interrupted runs can resume."""

    run_dir: Path
    total: int = 0
    data_analysis: str = "local"
    created_at: str = ""
    updated_at: str = ""
    status_by_key: dict[str, dict[str, Any]] = field(default_factory=dict)
    rows_by_key: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def job_path(self) -> Path:
        return self.run_dir / "job.json"

    @property
    def summary_path(self) -> Path:
        return self.run_dir / "summary.csv"

    @classmethod
    def load_or_create(cls, run_dir: Path, total: int, data_analysis: str = "local") -> "JobCheckpoint":
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        job = cls(run_dir=run_dir, total=total, data_analysis=data_analysis, created_at=stamp, updated_at=stamp)
        if job.job_path.is_file():
            try:
                data = json.loads(job.job_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            if isinstance(data, dict):
                if data.get("data_analysis", "local") != data_analysis:
                    raise SystemExit("Resume requires the original analysis mode and model. Restore those settings or start a new run.")
                job.created_at = str(data.get("created_at") or stamp)
                job.total = int(data.get("total") or total)
                statuses = data.get("repos") or {}
                if isinstance(statuses, dict):
                    job.status_by_key = {
                        str(key): value
                        for key, value in statuses.items()
                        if isinstance(value, dict)
                    }
        if job.summary_path.is_file():
            with job.summary_path.open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    org = str(row.get("org") or "")
                    repo = str(row.get("repo") or "")
                    if not org or not repo:
                        continue
                    key = row_key(row)
                    if not row.get("error") and row.get("total_loc") and not row.get("data_loc"):
                        # Recalculate older summaries instead of inventing a zero data count.
                        job.status_by_key.pop(key, None)
                        continue
                    if MERGE_COLUMN not in row and LEGACY_MERGE_COLUMN in row:
                        row[MERGE_COLUMN] = row[LEGACY_MERGE_COLUMN]
                    job.rows_by_key[key] = dict(row)
                    if key not in job.status_by_key:
                        error = str(row.get("error") or "").strip()
                        error_class = str(row.get("error_class") or "").strip()
                        if not error_class and error:
                            error_class = "unknown"
                        job.status_by_key[key] = {
                            "status": "failed" if error else "ok",
                            "error_class": error_class,
                            "updated_at": stamp,
                        }
        job.persist()
        return job

    def completed_ok_keys(self) -> set[str]:
        return {
            key
            for key, meta in self.status_by_key.items()
            if meta.get("status") == "ok"
        }

    def failed_keys(self, *, retryable_only: bool = False) -> set[str]:
        failed: set[str] = set()
        for key, meta in self.status_by_key.items():
            if meta.get("status") != "failed":
                continue
            error_class = str(meta.get("error_class") or "unknown")
            if retryable_only and not is_retryable_error_class(error_class):
                continue
            failed.add(key)
        return failed

    def record(self, row: dict[str, Any]) -> None:
        key = row_key(row)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        error = str(row.get("error") or "").strip()
        error_class = str(row.get("error_class") or "").strip()
        status = "failed" if error else "ok"
        with self._lock:
            self.rows_by_key[key] = dict(row)
            self.status_by_key[key] = {
                "status": status,
                "error_class": error_class,
                "updated_at": stamp,
            }
            self.updated_at = stamp
            self._write_summary_unlocked()
            self._persist_unlocked()

    def rows(self) -> list[dict[str, Any]]:
        with self._lock:
            values = list(self.rows_by_key.values())
        values.sort(key=row_key)
        return values

    def persist(self) -> None:
        with self._lock:
            self._persist_unlocked()

    def write_summary(self) -> None:
        with self._lock:
            self._write_summary_unlocked()

    def replace_rows(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self.rows_by_key = {}
            for row in rows:
                key = row_key(row)
                if key:
                    self.rows_by_key[key] = dict(row)
            self.updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._write_summary_unlocked()
            self._persist_unlocked()

    def progress_snapshot(self) -> dict[str, Any]:
        with self._lock:
            ok = sum(1 for m in self.status_by_key.values() if m.get("status") == "ok")
            failed = sum(
                1 for m in self.status_by_key.values() if m.get("status") == "failed"
            )
            by_class: dict[str, int] = {}
            for meta in self.status_by_key.values():
                if meta.get("status") != "failed":
                    continue
                error_class = str(meta.get("error_class") or "unknown")
                by_class[error_class] = by_class.get(error_class, 0) + 1
            return {
                "total": self.total,
                "ok": ok,
                "failed": failed,
                "done": ok + failed,
                "error_classes": by_class,
            }

    def _persist_unlocked(self) -> None:
        payload = {
            "data_analysis": self.data_analysis,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "total": self.total,
            "progress": {
                "ok": sum(
                    1 for m in self.status_by_key.values() if m.get("status") == "ok"
                ),
                "failed": sum(
                    1
                    for m in self.status_by_key.values()
                    if m.get("status") == "failed"
                ),
                "done": len(self.status_by_key),
            },
            "repos": self.status_by_key,
        }
        write_json(self.job_path, payload)

    def _write_summary_unlocked(self) -> None:
        rows = list(self.rows_by_key.values())
        rows.sort(key=row_key)
        with self.summary_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=SUMMARY_FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)


def is_bot_author(name: str, email: str = "") -> bool:
    return any(p.search(f"{name} {email}") for p in BOT_NAME_PATTERNS)


def bot_check(source: game_sources.GameSource) -> Callable[[str, str], bool]:
    """The bot test for one project: the name rules, plus the accounts its server marks as not people."""
    machines = {game_metrics.person_key(u) for u in source.automated_users}
    return lambda name, email="": is_bot_author(name, email) or game_metrics.person_key(name) in machines


def _read_text_head(path: Path, limit: int = 12_000) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _license_text_is_oss(text: str) -> bool:
    if not text.strip():
        return False
    has_oss = any(marker.search(text) for marker in OSS_LICENSE_MARKERS)
    if not has_oss:
        return False
    # Reject proprietary wrappers that only mention OSS in passing.
    proprietary_hits = sum(1 for marker in PROPRIETARY_LICENSE_MARKERS if marker.search(text))
    if proprietary_hits and not re.search(
        r"\b(?:licensed\s+under|released\s+under|permission\s+is\s+hereby\s+granted)\b",
        text,
        re.I,
    ):
        return False
    return True


def _spdx_ids_are_oss(spdx_value: str) -> bool:
    # Support simple expressions: "MIT", "Apache-2.0 OR MIT"
    tokens = re.split(r"[\s()]+", spdx_value.strip().lower())
    ids = [t for t in tokens if t and t not in {"or", "and", "with"}]
    if not ids:
        return False
    return all(token in OSS_SPDX_IDS for token in ids)


def _file_has_oss_spdx(path: Path) -> bool:
    head = _read_text_head(path, 4_096)
    match = SPDX_LINE_RE.search(head)
    if not match:
        return False
    return _spdx_ids_are_oss(match.group(1))


def _collect_lockfile_backed_dep_roots(repo: Path) -> list[str]:
    """Return repo-relative directory prefixes proven by package-manager lock/manifests."""
    roots: list[str] = []
    repo_files_lower = {p.name.lower() for p in repo.iterdir() if p.is_file()} if repo.is_dir() else set()

    for dep_dir, markers in LOCKFILE_BACKED_DEP_DIRS:
        target = repo / dep_dir
        # Case variants: Pods vs pods, Vendor vs vendor
        if not target.is_dir():
            matches = [p for p in repo.iterdir() if p.is_dir() and p.name.lower() == dep_dir]
            target = matches[0] if matches else target
        if not target.is_dir():
            continue
        if repo_files_lower & {m.lower() for m in markers}:
            roots.append(target.relative_to(repo).as_posix().rstrip("/") + "/")

    # Nested package roots (monorepos): package.json + node_modules, composer + vendor
    for root, dirs, files in os.walk(repo):
        dirs[:] = [
            d
            for d in dirs
            if d not in (".git", ".hg", ".svn") and d.lower() not in {"node_modules", "vendor", "pods", ".venv", "venv"}
        ]
        files_lower = {name.lower() for name in files}
        rel = Path(root).relative_to(repo)
        for dep_dir, markers in LOCKFILE_BACKED_DEP_DIRS:
            if not (files_lower & {m.lower() for m in markers}):
                continue
            dep_path = Path(root) / dep_dir
            if not dep_path.is_dir():
                continue
            prefix = (
                (rel / dep_dir).as_posix().rstrip("/") + "/"
                if rel.as_posix() != "."
                else dep_dir.rstrip("/") + "/"
            )
            roots.append(prefix)

    carthage = repo / "Carthage" / "Checkouts"
    if carthage.is_dir() and (repo_files_lower & CARTHAGE_MARKERS):
        roots.append("Carthage/Checkouts/")
    # Deduplicate longest-first for prefix checks
    uniq = sorted({r.replace("\\", "/") for r in roots}, key=len, reverse=True)
    return uniq


def _collect_oss_license_roots(repo: Path, wording: bool = False) -> list[str]:
    """Directories whose LICENSE/COPYING text matches a recognized OSS license.

    ``wording`` also accepts a file that quotes a licence without naming it, and leaves out the team's own licences:
    those about the game's own content, or by a copyright holder of the licence in the top folder."""
    roots: list[str] = []
    team: set[str] = set()
    if wording:
        for path in repo.iterdir():
            if path.is_file() and path.name.lower() in LICENSE_FILE_NAMES:
                team.update(game_metrics.copyright_holders(_read_text_head(path))[:1])
    skip_dir_names = {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "site-packages",
        "dist",
        "build",
        "__pycache__",
    }
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in skip_dir_names and not d.startswith(".")]
        for filename in files:
            if filename.lower() not in LICENSE_FILE_NAMES:
                continue
            path = Path(root) / filename
            text = _read_text_head(path)
            if not _license_text_is_oss(text) and not (wording and any(m.search(text) for m in LICENSE_WORDING)):
                continue
            if wording and Path(root) != repo and (GAME_CONTENT_WORDING.search(text) or team & set(game_metrics.copyright_holders(text))):
                continue
            rel = Path(root).relative_to(repo).as_posix()
            roots.append("" if rel == "." else rel.rstrip("/") + "/")
    uniq = sorted({r.replace("\\", "/") for r in roots}, key=len, reverse=True)
    return uniq


def _count_file_lines(path: Path) -> int:
    try:
        with path.open("rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _dir_under_roots(rel_dir: str, roots: list[str]) -> bool:
    """True if rel_dir ('' for repo root) is inside any root prefix.

    Root '' means a repo-root OSS LICENSE covers the entire tree.
    """
    if not roots:
        return False
    if "" in roots:
        return True
    if not rel_dir or rel_dir == ".":
        return False
    prefix = rel_dir.replace("\\", "/").rstrip("/") + "/"
    for root in roots:
        if not root:
            continue
        r = root.replace("\\", "/")
        if not r.endswith("/"):
            r += "/"
        if prefix.startswith(r) or prefix.rstrip("/") == r.rstrip("/"):
            return True
    return False


def open_source_loc_pct(repo: Path) -> float | str:
    """Share of code lines with strong open-source evidence, computed as in codebase-profiler (path_bucket_loc_pcts).

      1) package-manager folders backed by a lock file or manifest
      2) folders with a recognized OSS LICENSE/COPYING file
      3) files with SPDX-License-Identifier using a known OSS licence id

    Counts every line of the code extensions, so its base differs from total_loc. Blank only without any code."""
    dep_roots = _collect_lockfile_backed_dep_roots(repo)
    license_roots = _collect_oss_license_roots(repo)
    total = open_source = 0
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in game_metrics.VCS_DIRS]
        rel = Path(root).relative_to(repo).as_posix()
        rel = "" if rel == "." else rel
        covered = _dir_under_roots(rel, dep_roots) or _dir_under_roots(rel, license_roots)
        for filename in files:
            path = Path(root) / filename
            if path.suffix.lower() not in CODE_LOC_EXTENSIONS:
                continue
            lines = _count_file_lines(path)
            total += lines
            if lines and (covered or _file_has_oss_spdx(path)):
                open_source += lines
    return round(100.0 * open_source / total, 1) if total else ""


_PLASTIC_CONNS: dict[tuple[str, str], plastic_metrics.PlasticConn] = {}
_PLASTIC_LOCK = threading.Lock()


def plastic_connection(target: RepoTarget, log: logging.Logger | None = None) -> plastic_metrics.PlasticConn:
    """One connection per (server, user), shared by every Plastic target of the run.

    The password comes from ``PLASTIC_PASSWORD`` only (never a CLI argument, never repos.json), so a
    resumed run needs the variable set again. Empty means: use the user's own configured ``cm`` client.
    """
    info = target.meta.get("plastic") or {}
    key = (str(info.get("server") or ""), str(info.get("user") or ""))
    with _PLASTIC_LOCK:  # projects start in parallel; a second login would leave its private config behind
        conn = _PLASTIC_CONNS.get(key)
        if conn is None:
            conn = plastic_metrics.PlasticConn(
                server=key[0], user=key[1], password=os.environ.get("PLASTIC_PASSWORD", ""),
                workingmode=config.get("PLASTIC_WORKINGMODE", "UPWorkingMode"),
            )
            plastic_metrics.connect(conn, log)
            _PLASTIC_CONNS[key] = conn
            atexit.register(close_plastic_connections)  # removes the private cm client config
        return conn


def close_plastic_connections() -> None:
    for conn in _PLASTIC_CONNS.values():
        plastic_metrics.close(conn)
    _PLASTIC_CONNS.clear()


def build_plastic_targets(
    server: str,
    user: str,
    repos: list[str],
    local_root: str = "",
    local_dirs: list[str] | None = None,
) -> list[RepoTarget]:
    """One target per repository: org is the server host, full_name ``<host>/<repo>``."""
    overrides: dict[str, str] = {}
    for item in local_dirs or []:
        name, sep, folder = item.partition("=")
        if not sep or not name.strip() or not folder.strip():
            raise SystemExit(f"--plastic-local-dir expects REPO=DIR, got {item!r}")
        overrides[name.strip()] = folder.strip()
    org = plastic_metrics.slug_for(server.split("@")[-1].split(":")[0])
    targets: list[RepoTarget] = []
    seen: set[str] = set()
    for raw in repos:
        repo = raw.strip().split("@")[0]
        if not repo or repo in seen:
            continue
        seen.add(repo)
        targets.append(
            RepoTarget(
                org=org,
                full_name=f"{org}/{plastic_metrics.slug_for(repo)}",
                meta={"plastic": {
                    "server": server, "user": user, "repo": repo,
                    **({"local_root": local_root} if local_root else {}),
                    **({"local_dirs": {repo: overrides[repo]}} if repo in overrides else {}),
                }},
                vcs="plastic",
            )
        )
    if not targets:
        raise SystemExit("--plastic-server needs at least one --plastic-repo")
    return sorted(targets, key=lambda t: t.full_name.lower())


def svn_connection(target: RepoTarget) -> svn_metrics.SvnConn:
    """Credentials for one Subversion target. The password comes from ``SVN_PASSWORD`` only (never argv or
    repos.json), so a resumed run needs it set again. Empty means anonymous / the user's own svn config."""
    info = target.meta.get("svn") or {}
    return svn_metrics.SvnConn(
        user=str(info.get("user") or ""),
        password=os.environ.get("SVN_PASSWORD", ""),
        trust_cert=config.get("SVN_TRUST_SERVER_CERT") == "1",
    )


def build_svn_targets(
    urls: list[str],
    user: str,
    local_root: str = "",
    local_dirs: list[str] | None = None,
) -> list[RepoTarget]:
    """One target per repository URL: org is the host, full_name ``<host>/<path slug>``."""
    overrides: dict[str, str] = {}
    for item in local_dirs or []:
        key, sep, folder = item.rpartition("=")
        if not sep or not key.strip() or not folder.strip():
            raise SystemExit(f"--svn-local-dir expects URL=DIR, got {item!r}")
        try:
            overrides[svn_metrics.normalize_url(key)] = folder.strip()
        except ValueError as exc:
            raise SystemExit(str(exc))
    targets: list[RepoTarget] = []
    seen: set[str] = set()
    for raw in urls:
        try:
            url = svn_metrics.normalize_url(raw)
        except ValueError as exc:
            raise SystemExit(str(exc))
        if url in seen:
            continue
        seen.add(url)
        org = re.sub(r"[^A-Za-z0-9._-]+", "-", svn_metrics.host_of(url)) or "svn"
        targets.append(
            RepoTarget(
                org=org,
                full_name=f"{org}/{svn_metrics.slug_for(url)}",
                meta={"svn": {
                    "url": url, "user": user,
                    **({"local_root": local_root} if local_root else {}),
                    **({"local_dirs": {url: overrides[url]}} if url in overrides else {}),
                }},
                vcs="svn",
            )
        )
    if not targets:
        raise SystemExit("--svn-url needs at least one repository URL")
    return sorted(targets, key=lambda t: t.full_name.lower())


_P4_CONNS: dict[tuple[str, str], p4_metrics.P4Conn] = {}
_P4_LOCK = threading.Lock()


def p4_connection(target: RepoTarget, log: logging.Logger | None = None) -> p4_metrics.P4Conn:
    """One connection per (server, user), shared by every Perforce target of the run.

    The password comes from ``P4_PASSWORD`` only (never a CLI argument, never repos.json), so a resumed run needs the
    variable set again. It reaches ``p4`` in the environment and is turned into a ticket by ``p4 login -p``."""
    info = target.meta.get("p4") or {}
    key = (str(info.get("port") or ""), str(info.get("user") or ""))
    with _P4_LOCK:
        conn = _P4_CONNS.get(key)
        if conn is None:
            conn = p4_metrics.P4Conn(port=key[0], user=key[1], password=os.environ.get("P4_PASSWORD", ""),
                                     client_prefix=str(info.get("client_prefix") or ""))
            p4_metrics.connect(conn, log, fingerprint=str(info.get("fingerprint") or ""))
            _P4_CONNS[key] = conn
        return conn


def _per_path(values: list[str], flag: str) -> tuple[str, dict[str, str]]:
    """``VALUE`` for every path, or ``PATH=VALUE`` for one (repeatable)."""
    default, per = "", {}
    for item in values:
        key, sep, value = item.rpartition("=")
        if sep and key.strip().startswith("//"):
            try:
                per[p4_metrics.normalize_depot_path(key)] = value.strip()
            except ValueError as exc:
                raise SystemExit(f"{flag}: {exc}")
        elif default:
            raise SystemExit(f"{flag} without PATH= can be given once")
        else:
            default = item.strip()
    return default, per


def build_p4_targets(
    port: str,
    user: str,
    paths: list[str],
    *,
    history_paths: list[str] | None = None,
    changelist: int = 0,
    local_root: str = "",
    local_dirs: list[str] | None = None,
    workspaces: list[str] | None = None,
    fingerprint: str = "",
    client_prefix: str = "",
    full_download: bool = False,
) -> list[RepoTarget]:
    """One target per depot path or stream: org is the server host, full_name ``<host>/<depot path>``."""
    if not port.strip():
        raise SystemExit("--p4-path needs --p4-port")
    history_default, history_per = _per_path(history_paths or [], "--p4-history-path")
    workspace_default, workspace_per = _per_path(workspaces or [], "--p4-workspace")
    overrides: dict[str, str] = {}
    for item in local_dirs or []:
        key, sep, folder = item.rpartition("=")
        if not sep or not key.strip() or not folder.strip():
            raise SystemExit(f"--p4-local-dir expects PATH=DIR, got {item!r}")
        try:
            overrides[p4_metrics.normalize_depot_path(key)] = folder.strip()
        except ValueError as exc:
            raise SystemExit(str(exc))
    for value in [history_default, *history_per.values()]:
        if value:
            try:
                p4_metrics.normalize_depot_path(value)
            except ValueError as exc:
                raise SystemExit(f"--p4-history-path: {exc}")
    host = port.strip().rsplit(":", 1)[0].split(":")[-1] if ":" in port else port.strip()
    org = re.sub(r"[^A-Za-z0-9._-]+", "-", host).strip("-") or "p4"
    targets: list[RepoTarget] = []
    seen: set[str] = set()
    for raw in paths:
        try:
            path = p4_metrics.normalize_depot_path(raw)
        except ValueError as exc:
            raise SystemExit(str(exc))
        if path in seen:
            continue
        seen.add(path)
        history = history_per.get(path, history_default)
        workspace = workspace_per.get(path, workspace_default)
        targets.append(
            RepoTarget(
                org=org,
                full_name=f"{org}/{p4_metrics.slug_for(path)}",
                meta={"p4": {
                    "port": port.strip(), "user": user, "path": path,
                    **({"history_path": p4_metrics.normalize_depot_path(history)} if history else {}),
                    **({"changelist": changelist} if changelist else {}),
                    **({"local_root": local_root} if local_root else {}),
                    **({"local_dirs": {path: overrides[path]}} if path in overrides else {}),
                    **({"workspace": workspace} if workspace else {}),
                    **({"fingerprint": fingerprint} if fingerprint else {}),
                    **({"client_prefix": client_prefix} if client_prefix else {}),
                    **({"full_download": True} if full_download else {}),
                }},
                vcs="p4",
            )
        )
    if not targets:
        raise SystemExit("--p4-port needs at least one --p4-path")
    if (workspace_default or workspace_per) and not (local_root or overrides):
        raise SystemExit("--p4-workspace names the workspace of a local folder: give --p4-local-root or --p4-local-dir")
    return sorted(targets, key=lambda t: t.full_name.lower())


def _per_repo(values: list[str], repos: list[Path], flag: str) -> tuple[str, dict[Path, str]]:
    """``VALUE`` for every repository, or ``DIR=VALUE`` for one of them (repeatable)."""
    default, per = "", {}
    for item in values:
        key, sep, value = item.rpartition("=")
        folder = Path(key.strip()).expanduser().resolve() if sep and key.strip() else None
        if folder is not None and folder in repos:
            per[folder] = value.strip()
        elif sep and key.strip() and any(ch in key for ch in "/\\"):
            raise SystemExit(f"{flag}: {key.strip()} is not one of the repositories given")
        elif default:
            raise SystemExit(f"{flag} without DIR= can be given once")
        else:
            default = item.strip()
    return default, per


def build_hg_targets(
    repos: list[str], root: str = "", *, branches: list[str] | None = None, revs: list[str] | None = None,
    heads: list[str] | None = None,
) -> list[RepoTarget]:
    """One target per local repository: ``--hg-repo DIR``, or every folder with a ``.hg`` right below ``--hg-root``."""
    folders = [Path(r).expanduser().resolve() for r in repos]
    if root:
        base = Path(root).expanduser().resolve()
        if not base.is_dir():
            raise SystemExit(f"--hg-root folder not found: {base}")
        folders += sorted((d.resolve() for d in base.iterdir() if (d / ".hg").is_dir()), key=lambda d: d.name.lower())
    unique: list[Path] = []
    for folder in folders:
        if folder not in unique:
            unique.append(folder)
    for folder in unique:
        if not (folder / ".hg").is_dir():
            raise SystemExit(f"{folder} is not the top folder of a Mercurial repository (no .hg folder)")
    if not unique:
        raise SystemExit("--hg-root holds no Mercurial repository" if root else "give --hg-repo or --hg-root")
    branch_default, branch_per = _per_repo(branches or [], unique, "--hg-branch")
    rev_default, rev_per = _per_repo(revs or [], unique, "--hg-rev")
    heads_default, heads_per = _per_repo(heads or [], unique, "--hg-heads")
    if len(unique) > 1 and (rev_default or heads_default):
        raise SystemExit("--hg-rev and --hg-heads name commits of one repository: give them as DIR=VALUE")
    targets, slugs = [], set()
    for folder in unique:
        slug = safe_name(folder.name) or "repo"
        n = 2
        while slug.lower() in slugs:
            slug, n = f"{safe_name(folder.name)}-{n}", n + 1
        slugs.add(slug.lower())
        nodes = [x.strip().lower() for x in heads_per.get(folder, heads_default).replace(" ", ",").split(",") if x.strip()]
        bad = [x for x in nodes if not hg_metrics.NODE.match(x)]
        if bad:
            raise SystemExit(f"--hg-heads expects full 40-character hashes, got {bad[0]!r}")
        rev = rev_per.get(folder, rev_default)
        branch = branch_per.get(folder, branch_default)
        targets.append(RepoTarget(org="hg", full_name=f"hg/{slug}", vcs="hg", meta={"hg": {
            "repo": str(folder),
            **({"branch": branch} if branch else {}),
            **({"rev": rev} if rev != "" else {}),
            **({"heads": nodes} if nodes else {}),
        }}))
    return sorted(targets, key=lambda t: t.full_name.lower())


VCS_NAMES = {"svn": "subversion", "plastic": "plastic", "p4": "perforce", "hg": "mercurial"}


def empty_summary_row(target: RepoTarget) -> dict[str, Any]:
    row: dict[str, Any] = {k: "" for k in SUMMARY_FIELDS}
    row.update(org=target.org, repo=target.full_name.split("/", 1)[-1], vcs=VCS_NAMES.get(target.vcs, target.vcs))
    return row


def process_repo(
    target: RepoTarget, *, run_dir: Path, clones_dir: Path, log: logging.Logger,
    openai_key: str = "", openai_model: str = openai_loc.MODEL,
) -> dict[str, Any]:
    """Extract a project on any supported VCS with optional OpenAI data classification."""
    slug = safe_name(target.full_name.replace("/", "__"))
    project_dir = run_dir / "projects" / slug
    project_dir.mkdir(parents=True, exist_ok=True)
    scratch = clones_dir / f"{slug}-game"
    row = empty_summary_row(target)
    source: game_sources.GameSource | None = None
    steps = Steps(log, target.full_name)
    try:
        steps.start(1, "Connecting and reading the commit log")
        options: dict[str, Any] = dict(
            steps=steps,
            is_bot=is_bot_author, max_commits=COMMIT_DETAIL_LIMIT, timeout=HISTORY_TIMEOUT_SECONDS, log=log,
            write_json=write_json,
        )
        churn_path = project_dir / "commits.jsonl"
        if target.vcs == "svn":
            source = game_sources.read_svn(svn_connection(target), target.meta["svn"], scratch, churn_path, **options)
        elif target.vcs == "plastic":
            source = game_sources.read_plastic(
                plastic_connection(target, log), target.meta["plastic"], scratch, churn_path, **options
            )
        elif target.vcs == "p4":
            source = game_sources.read_p4(p4_connection(target, log), target.meta["p4"], scratch, churn_path, **options)
        elif target.vcs == "hg":
            source = game_sources.read_hg(target.meta["hg"], scratch, churn_path, **options)
        else:
            raise RuntimeError(f"unsupported version-control system: {target.vcs}")

        history = game_metrics.history_summary(source.commits, bot_check(source))
        history.update(measured_branch=source.branch, measured_revision=source.revision,
                       tree_source=source.tree_source, merge_commits=source.merges, code_reviews=source.reviews)
        write_json(project_dir / "game_history.json", history)

        steps.start(5, "Counting lines and analysing data with OpenAI" if openai_key else "Counting and sorting lines locally")
        tree = game_metrics.classify(
            source.tree,
            external_dirs=source.external_dirs,
            versioned=source.versioned,
            license_roots=_collect_oss_license_roots(source.tree, wording=True),
            dependency_roots=_collect_lockfile_backed_dep_roots(source.tree),
            has_oss_spdx=_file_has_oss_spdx,
            ai_header=ai_evidence.credits_ai,
            openai_key=openai_key, openai_model=openai_model, tick=steps.tick,
            timeout=SCC_TIMEOUT_SECONDS,
            log=log,
        )
        tree.warnings.extend(source.warnings)
        tree.warnings.extend(history["warnings"])
        for folder, depot in sorted(source.imports.items()):
            inside = [f for f in tree.files if f.path.startswith(folder)]
            tree.warnings.append(
                f"stream import {folder.rstrip('/')} ({depot}) is counted as the studio's own code: "
                f"{sum(f.loc for f in inside)} LoC, {sum(f.loc for f in inside if f.bucket == game_metrics.HANDWRITTEN)} "
                "of them handwritten; its commits count only inside the history path")
        loc = game_metrics.report(tree)
        loc["scc_version"] = _tool_version(["scc", "--version"])
        row["open_source_loc_pct"] = loc["open_source_loc_pct"] = open_source_loc_pct(source.tree)
        write_json(project_dir / "game_loc.json", loc)

        steps.start(6, "Checking who wrote the code, and signs of AI")
        with churn_path.open(encoding="utf-8") as handle:
            evidence = ai_evidence.analyse(
                tree, ai_evidence.load_commits(source.commits), churn=(json.loads(line) for line in handle),
                last_change=source.last_change, to_tree_path=source.to_tree_path, blame=source.blame,
                ignore_text=source.ignore_text, log=log, tick=steps.tick,
            )
        write_json(project_dir / "ai_evidence.json", evidence)
        tree.warnings.extend(source.finish())

        row.update({k: loc[k] for k in LOC_FIELDS})
        row.update({MERGE_COLUMN: source.merges, REVIEW_COLUMN: "" if source.reviews is None else source.reviews})
        row.update(
            commit_count=history["total_commits"], contributor_count=history["contributor_count"],
            development_period=history["development_period"], vibe_coded=evidence["vibe_coded"],
            vibe_reason=evidence["vibe_reason"],
            warnings="; ".join(tree.warnings),
        )
        steps.close()
        for warning in tree.warnings:
            log.warning("%s: %s", target.full_name, warning)
        log.info("OK %s: total_loc=%s handwritten=%s commits=%s vibe_coded=%s", target.full_name, row["total_loc"],
                 row["handwritten_loc"], row["commit_count"], row["vibe_coded"])
    except Exception as exc:
        steps.close(finished=False)
        row["error"] = f"{steps.stage}: " + " ".join(redact_secrets(str(exc)).split())[:450]
        row["error_class"] = classify_error(exc)
        log.error("FAIL %s [%s]: %s", target.full_name, row["error_class"], row["error"], exc_info=log.isEnabledFor(logging.DEBUG))
    finally:
        if source is not None:
            source.cleanup()
        # Only ever our own download; a local folder is never touched. Never deleted through a link (hg_metrics).
        hg_metrics.remove_tree(scratch)
    return row


def zip_path_for(run_dir: Path) -> Path:
    """Next to the run folder, same name. Not with_suffix: a server name has dots, and two runs would share one zip."""
    return run_dir.with_name(run_dir.name + ".zip")


def zip_run_dir(run_dir: Path) -> Path:
    zip_path = zip_path_for(run_dir)
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in run_dir.rglob("*"):
            if path.is_file():
                # Keep the live clone cache out of the deliverable archive.
                if "clones/" in path.relative_to(run_dir).as_posix():
                    continue
                zf.write(path, path.relative_to(run_dir.parent).as_posix())
    return zip_path


def serialize_targets(targets: list[RepoTarget]) -> list[dict[str, Any]]:
    return [{"org": t.org, "full_name": t.full_name, "vcs": t.vcs, "meta": t.meta} for t in targets]


def load_targets_from_repos_json(path: Path) -> list[RepoTarget]:
    """The targets of an earlier run. Raises SystemExit when the file is missing, broken or from another tool."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        targets = [RepoTarget(org=t["org"], full_name=t["full_name"], vcs=t["vcs"], meta=t["meta"]) for t in data]
        ok = bool(targets) and all(t.vcs in ("svn", "plastic", "p4", "hg") and t.vcs in t.meta for t in targets)
    except (OSError, ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise SystemExit(f"--resume: {path} does not describe a Subversion, Plastic, Perforce or Mercurial run")
    return targets


def filter_targets_for_resume(
    targets: list[RepoTarget],
    checkpoint: JobCheckpoint,
    *,
    retry_failed: bool,
    retry_all_failed: bool,
) -> tuple[list[RepoTarget], int, int]:
    """Return (to_process, skipped_ok, skipped_failed)."""
    ok_keys = checkpoint.completed_ok_keys()
    failed_keys = checkpoint.failed_keys(retryable_only=not retry_all_failed)
    all_failed_keys = checkpoint.failed_keys(retryable_only=False)
    to_process: list[RepoTarget] = []
    skipped_ok = 0
    skipped_failed = 0
    for target in targets:
        key = target_row_key(target)
        if key in ok_keys:
            skipped_ok += 1
            continue
        if key in all_failed_keys:
            if retry_failed and key in failed_keys:
                to_process.append(target)
            else:
                skipped_failed += 1
            continue
        to_process.append(target)
    return to_process, skipped_ok, skipped_failed


def retryable_failed_targets(targets: list[RepoTarget], checkpoint: JobCheckpoint) -> list[RepoTarget]:
    """Targets whose latest result failed on a timeout / network / disk error. Not-found, auth and the like
    would fail the same way again, so they stay failed."""
    failed = checkpoint.failed_keys(retryable_only=True)
    return [target for target in targets if target_row_key(target) in failed]


def run_pass(
    targets: list[RepoTarget],
    checkpoint: JobCheckpoint,
    *,
    workers: int,
    log: logging.Logger,
    process_kwargs: dict[str, Any],
    label: str = "",
) -> None:
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(process_repo, target, **process_kwargs): target for target in targets}
        for fut in as_completed(futures):
            target = futures[fut]
            try:
                row = fut.result()
            except Exception as exc:
                log.exception("Worker crashed while collecting a repository result")
                row = empty_summary_row(target)
                row["error"] = redact_secrets(f"worker crash: {exc}")[:500]
                row["error_class"] = classify_error(exc)
            checkpoint.record(row)
            progress = checkpoint.progress_snapshot()
            log.info(
                "%sProgress %s/%s ok=%s failed=%s",
                label,
                progress["done"],
                progress["total"],
                progress["ok"],
                progress["failed"],
            )


def run_passes(
    targets: list[RepoTarget],
    checkpoint: JobCheckpoint,
    *,
    workers: int,
    retry_passes: int,
    log: logging.Logger,
    process_kwargs: dict[str, Any],
    retry_pool: list[RepoTarget] | None = None,
) -> None:
    """Process ``targets``, then re-process the repos that failed on a retryable error, up to ``retry_passes`` times.
    The run is only finished once those retries are in. ``retry_pool`` is every target of the run (default: ``targets``),
    so failures kept from an earlier, resumed pass of the same run are retried as well."""
    if targets:
        run_pass(targets, checkpoint, workers=workers, log=log, process_kwargs=process_kwargs)
    pool = targets if retry_pool is None else retry_pool
    for number in range(1, max(0, retry_passes) + 1):
        again = retryable_failed_targets(pool, checkpoint)
        if not again:
            return
        # One repo at a time: these failed on timeouts / network / disk trouble, which running them all at once
        # again (as the first pass did) tends to reproduce.
        log.info(
            "Retry pass %s/%s: %s repos failed on a timeout, network or disk error; retrying one at a time",
            number,
            retry_passes,
            len(again),
        )
        run_pass(
            again,
            checkpoint,
            workers=1,
            log=log,
            process_kwargs=process_kwargs,
            label=f"Retry {number}/{retry_passes} ",
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--openai", action="store_true", help="Send first-party source to OpenAI for data LOC classification using OPENAI_API_KEY")
    parser.add_argument("--output-dir", type=Path, default=Path("outputs/raw-extracts"))
    parser.add_argument("--workers", type=int, default=config.WORKERS, help="Projects processed at the same time")
    parser.add_argument("--resume", type=Path, default=None, help="Run folder to continue; finished projects are kept")
    parser.add_argument("--end-retry-passes", type=int, default=DEFAULT_END_RETRY_PASSES,
                        help="Extra passes at the end over projects that failed on a timeout, network or disk error")
    parser.add_argument("--svn-url", action="append", default=[],
                        help="Subversion URL to profile, e.g. https://host/svn/game/trunk (repeatable; http, https, svn, "
                        "svn+ssh, file). The password is read from SVN_PASSWORD and given to svn on stdin; "
                        "SVN_TRUST_SERVER_CERT=1 accepts a server certificate you have verified.")
    parser.add_argument("--svn-user", default="", help="Subversion user name (only with SVN_PASSWORD)")
    parser.add_argument("--svn-local-root", default="",
                        help="Folder of already-updated working copies named after each URL's path (slug "
                        "'svn-game-trunk'): measured in place instead of exported")
    parser.add_argument("--svn-local-dir", action="append", default=[], metavar="URL=DIR",
                        help="Measure this URL from an existing working copy (repeatable)")
    parser.add_argument("--plastic-server", default="",
                        help="Plastic SCM / Unity Version Control server (host:8087 or org@cloud). The password is read "
                        "from PLASTIC_PASSWORD; without one your own configured `cm` client is used.")
    parser.add_argument("--plastic-user", default="", help="Plastic user name (only with PLASTIC_PASSWORD)")
    parser.add_argument("--plastic-repo", action="append", default=[], help="Plastic repository to profile (repeatable)")
    parser.add_argument("--plastic-local-root", default="",
                        help="Folder of already-updated workspaces named after the repositories: measured in place "
                        "instead of downloaded")
    parser.add_argument("--plastic-local-dir", action="append", default=[], metavar="REPO=DIR",
                        help="Measure this repository from an existing workspace (repeatable)")
    parser.add_argument("--p4-port", default="",
                        help="Perforce server (P4PORT), e.g. ssl:perforce.example.com:1666. The password is read from "
                        "P4_PASSWORD and given to p4 in the environment only; it becomes a ticket with `p4 login -p`.")
    parser.add_argument("--p4-user", default="", help="Perforce user name")
    parser.add_argument("--p4-path", action="append", default=[],
                        help="Depot path or stream whose files are measured, e.g. //depot/Game/Main or //Game/main "
                        "(repeatable). Commits come from the history path: the folder above a branch folder (Main, Dev, "
                        "Release…), or the streams linked to this one by parent and child")
    parser.add_argument("--p4-history-path", action="append", default=[], metavar="[PATH=]HISTORY",
                        help="Count commits under this depot path instead (for all paths, or PATH=HISTORY for one)")
    parser.add_argument("--p4-changelist", type=int, default=0,
                        help="Measure as of this submitted changelist (default: the newest when the run starts)")
    parser.add_argument("--p4-local-root", default="",
                        help="Folder of synced workspaces (ROOT/<path under the depot>): measured in place, never changed")
    parser.add_argument("--p4-local-dir", action="append", default=[], metavar="PATH=DIR",
                        help="Measure this depot path from an existing workspace folder (repeatable)")
    parser.add_argument("--p4-workspace", action="append", default=[], metavar="[PATH=]NAME",
                        help="The workspace (client) name of the local folder: every file's revision is compared with "
                        "the pinned changelist. Read only; the workspace is never used or changed")
    parser.add_argument("--p4-fingerprint", default="", help="SSL fingerprint of the server, verified with its admin")
    parser.add_argument("--p4-client-prefix", default="",
                        help="Put in front of the temporary download client's name (lh2-profiler-<random>)")
    parser.add_argument("--p4-full-download", action="store_true",
                        help="Download every file, binary assets included, instead of leaving empty placeholders")
    parser.add_argument("--hg-repo", action="append", default=[], metavar="DIR",
                        help="Local Mercurial repository to profile (its top folder, with .hg; repeatable). Read only: "
                        "it is read through a temporary view, its working copy is never read, and nothing is downloaded")
    parser.add_argument("--hg-root", default="", help="Profile every Mercurial repository right below this folder")
    parser.add_argument("--hg-branch", action="append", default=[], metavar="[DIR=]NAME",
                        help="Branch or bookmark whose files are measured (default: default). Of several open heads, the "
                        "one with the @ bookmark, then main, master, trunk or default, else the newest, with a warning")
    parser.add_argument("--hg-rev", action="append", default=[], metavar="[DIR=]REV",
                        help="Measure the files of this commit (hash, revision number, tag or bookmark); its full hash is "
                        "saved in hg_source.json")
    parser.add_argument("--hg-heads", action="append", default=[], metavar="[DIR=]NODE,NODE",
                        help="Count the commits that are ancestors of these heads: the heads saved in hg_source.json, to "
                        "repeat a run exactly on any clone that has them")
    parser.add_argument("--ui", action="store_true", help="Open the local browser interface")
    parser.add_argument("--ui-host", default="127.0.0.1")
    parser.add_argument("--ui-port", type=int, default=config.integer("UI_PORT", 8766, maximum=65535))
    args = parser.parse_args()
    try:
        settings = openai_loc.Settings.load()
        # VCS clients and other subprocesses do not need the API key.
        os.environ.pop("OPENAI_API_KEY", None)
        if args.ui and args.openai:
            parser.error("Select OpenAI in the runner or set LLM_MODE=required.")
        if args.ui:
            from game_ui import serve

            serve(host=args.ui_host, port=args.ui_port, settings=settings)
            return 0
        key = settings.select_key(args.openai)
    except ValueError as exc:
        parser.error(str(exc))
    args.data_analysis = analysis = settings.model if key else "local"

    if args.workers < 1 or args.end_retry_passes < 0:
        raise SystemExit("--workers must be at least 1 and --end-retry-passes at least 0")
    if sum(map(bool, (args.svn_url, args.plastic_server, args.p4_port or args.p4_path, args.hg_repo or args.hg_root))) > 1:
        raise SystemExit("--svn-url, --plastic-server, --p4-port and --hg-repo are different version-control systems; "
                         "pick one")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if args.resume:
        run_dir = args.resume.expanduser().resolve()
        if not run_dir.is_dir():
            raise SystemExit(f"--resume directory not found: {run_dir}")
        all_targets = load_targets_from_repos_json(run_dir / "repos.json")
        stamp = run_dir.name.rsplit("-", 1)[-1]
    else:
        if args.svn_url:
            all_targets = build_svn_targets(args.svn_url, args.svn_user, args.svn_local_root, args.svn_local_dir)
        elif args.plastic_server:
            all_targets = build_plastic_targets(
                args.plastic_server, args.plastic_user, args.plastic_repo, args.plastic_local_root, args.plastic_local_dir
            )
        elif args.p4_port or args.p4_path:
            all_targets = build_p4_targets(
                args.p4_port, args.p4_user, args.p4_path, history_paths=args.p4_history_path,
                changelist=args.p4_changelist, local_root=args.p4_local_root, local_dirs=args.p4_local_dir,
                workspaces=args.p4_workspace, fingerprint=args.p4_fingerprint, client_prefix=args.p4_client_prefix,
                full_download=args.p4_full_download,
            )
        elif args.hg_repo or args.hg_root:
            all_targets = build_hg_targets(args.hg_repo, args.hg_root, branches=args.hg_branch, revs=args.hg_rev,
                                           heads=args.hg_heads)
        else:
            raise SystemExit("Nothing to profile: give --svn-url, --plastic-server, --p4-port, --hg-repo, --resume or --ui")
        run_dir = args.output_dir / f"raw-extract-{safe_name(all_targets[0].org)}-{stamp}"

    vcs = all_targets[0].vcs
    if vcs == "svn" and not svn_metrics.svn_available():
        raise SystemExit("The `svn` command is missing. Close the profiler and start it with run.bat, run.sh or run.command, "
                         "which set it up.")
    if vcs == "plastic" and not plastic_metrics.cm_available():
        raise SystemExit("The `cm` command (Plastic client) is missing. Start run.bat, run.sh or run.command with "
                         "SETUP_PLASTIC=1 to install it "
                         "(https://docs.unity.com/en-us/unity-version-control/uvcs-cli/version-control-cli).")
    if vcs == "p4" and not p4_metrics.p4_available():
        raise SystemExit("The `p4` command (Perforce client) is missing. Close the profiler and start it with run.bat, run.sh "
                         "or run.command, which set it up (https://www.perforce.com/downloads/helix-command-line-client-p4).")
    if vcs == "hg" and not hg_metrics.hg_available():
        raise SystemExit("Mercurial is missing. Close the profiler and start it with run.bat, run.sh or run.command, which "
                         "set it up (or: python -m pip install --require-hashes -r requirements-hg.txt).")
    if not shutil.which("scc"):
        raise SystemExit("The `scc` command is not on PATH (https://github.com/boyter/scc).")

    clones_dir = run_dir / "clones"
    logs_dir = run_dir / "logs"
    clones_dir.mkdir(parents=True, exist_ok=True)
    log = setup_logger(logs_dir / "extract.log")
    # Emit early so the UI can offer partial downloads while the run is active.
    print(f"JOB_DIR={run_dir}", flush=True)

    checkpoint = JobCheckpoint.load_or_create(run_dir, total=len(all_targets), data_analysis=analysis)
    targets, skipped_ok, skipped_failed = filter_targets_for_resume(
        all_targets, checkpoint, retry_failed=bool(args.resume), retry_all_failed=True
    )
    if args.resume:
        log.info("Resume: %s pending, %s done, %s failed earlier", len(targets), skipped_ok, skipped_failed)
    log.info("Extracting %s repos → %s", len(all_targets), run_dir)
    log_runtime_diagnostics(log, args)

    write_json(run_dir / "repos.json", serialize_targets(all_targets))
    checkpoint.total = len(all_targets)
    checkpoint.persist()
    checkpoint.write_summary()
    run_passes(
        targets, checkpoint, workers=args.workers, retry_passes=args.end_retry_passes, log=log, retry_pool=all_targets,
        process_kwargs=dict(run_dir=run_dir, clones_dir=clones_dir, log=log, openai_key=key, openai_model=settings.model),
    )

    rows = checkpoint.rows()
    summary_path = checkpoint.summary_path
    try:
        summary_xlsx.write_workbook(summary_path)
    except Exception:
        # The workbook is a convenience copy of summary.csv; it must not stop failures.json and the zip.
        log.exception("summary.xlsx could not be written; summary.csv is unaffected")
    failures = [{k: row.get(k) for k in ("org", "repo", "error", "error_class")} for row in rows if row.get("error")]
    write_json(logs_dir / "failures.json", failures)
    if failures:
        log.error("%d failed project(s). See logs/failures.json for the stage and reason.", len(failures))
    resume_option = " --openai" if key else ""
    (logs_dir / "SUPPORT.txt").write_text(
        "If you need help with this run, send logs/extract.log, logs/failures.json, job.json and manifest.json.\n\n"
        f'To continue an interrupted or partial run:\n  python game_profiler.py{resume_option} --resume "{run_dir}"\n',
        encoding="utf-8",
    )
    hg_metrics.remove_tree(clones_dir)  # a view a killed run left there is unlinked first, never deleted through

    progress = checkpoint.progress_snapshot()
    manifest = {
        "created_at": stamp,
        "vcs": VCS_NAMES.get(vcs, vcs),
        "repos": len(all_targets),
        "ok": progress["ok"],
        "failed": progress["failed"],
        "error_classes": progress["error_classes"],
        "summary_csv": str(summary_path),
        "data_analysis": analysis,
        "loc_rules_version": game_metrics.RULES_VERSION,
        "ai_rules_version": ai_evidence.RULES_VERSION,
        "ai_tools_since": ai_evidence.AI_TOOLS_SINCE.date().isoformat(),
        "vibe_check_since": ai_evidence.CHECK_SINCE.date().isoformat(),
        "field_sources": FIELD_SOURCES,
    }
    write_json(run_dir / "manifest.json", manifest)

    zip_path = zip_run_dir(run_dir)
    log.info("Done. summary=%s", summary_path)
    log.info("Zip=%s", zip_path)
    print(json.dumps({"run_dir": str(run_dir), "zip": str(zip_path), **manifest}))
    return 0 if manifest["failed"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
