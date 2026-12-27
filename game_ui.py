#!/usr/bin/env python3
"""Local, dependency-free browser UI for game_profiler.py."""

from __future__ import annotations

import html
import json
import html
import logging
import os
import platform
import re
import time
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import webbrowser
import zipfile
from csv import DictReader, reader
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse


import openai_loc
import profiler_config as config

ROOT = Path(__file__).resolve().parent
EXTRACTOR = ROOT / "game_profiler.py"
DEFAULT_OUTPUT = ROOT / "outputs" / "raw-extracts"
SUPPORT_LOG_DIR = DEFAULT_OUTPUT / "support-logs"
UI_LOG_PATH = SUPPORT_LOG_DIR / "ui.log"
STATE_FILE = DEFAULT_OUTPUT / ".ui_state.json"
LOGO_PATH = ROOT / "LH2-DataLabs.svg"
CSRF_TOKEN = secrets.token_urlsafe(32)
UI_LOG_LOCK = threading.Lock()
# Serializes building/reading the download archive so concurrent /download/zip
# requests can't rebuild the same path on top of each other, or read it
# half-written (U2).
ZIP_LOCK = threading.Lock()

import hg_metrics  # noqa: E402
import p4_metrics  # noqa: E402
import plastic_metrics  # noqa: E402
import summary_xlsx  # noqa: E402
import svn_metrics  # noqa: E402
from game_profiler import redact_secrets, zip_path_for, zip_run_dir  # noqa: E402

STATE: dict[str, Any] = {
    "phase": "idle",
    "running": False,
    "command": [],
    "log": [],
    "returncode": None,
    "summary_path": None,
    "run_dir": None,
    "zip_path": None,
    "xlsx_path": None,
    "output_dir": None,
    "started_at": None,
    "finished_at": None,
    "repos_ok": None,
    "repos_failed": None,
    "form_settings": None,
    "last_error": None,
}
LOCK = threading.Lock()


def ui_log(message: str, *, exc: BaseException | None = None) -> None:
    """Append a support-safe line to the persistent UI log file."""
    SUPPORT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [f"{stamp} {message.rstrip()}"]
    if exc is not None:
        lines.append("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip())
    payload = redact_secrets("\n".join(lines)) + "\n"
    with UI_LOG_LOCK:
        with UI_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(payload)


def log_ui_startup() -> None:
    ui_log("=== UI server start ===")
    ui_log(f"python={sys.version.replace(chr(10), ' ')}")
    ui_log(f"platform={platform.platform()}")
    ui_log(f"cwd={Path.cwd()}")
    ui_log(f"root={ROOT}")
    ui_log(f"output_dir={DEFAULT_OUTPUT.resolve()}")
    ui_log(f"ui_log={UI_LOG_PATH.resolve()}")
    ui_log(f"docker_mode={is_docker_mode()}")
    ui_log(f"EXTRACT_UI_DOCKER={os.environ.get('EXTRACT_UI_DOCKER', '')!r}")
    ui_log("=== End UI startup ===")


def redact_command_for_logs(command: list[str]) -> list[str]:
    """Keep command shape for support logs without leaking secret values."""
    redacted: list[str] = []
    hide_next = False
    secret_flags = {"--password"}
    for part in command:
        if hide_next:
            redacted.append("***")
            hide_next = False
            continue
        if part in secret_flags:
            redacted.append(part)
            hide_next = True
            continue
        redacted.append(part)
    return redacted


def safe_form_settings_for_logs(settings: dict[str, Any] | None) -> dict[str, Any]:
    if not settings:
        return {}
    blocked = {"openai_api_key", "password", "svn_password", "plastic_password", P4_PASSWORD_FIELD}
    return {
        key: value
        for key, value in settings.items()
        if key.lower() not in blocked
    }


def build_support_bundle() -> Path:
    """Create a zip of UI + latest run logs for support (no passwords)."""
    SUPPORT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bundle_path = SUPPORT_LOG_DIR / f"support-logs-{stamp}.zip"

    with LOCK:
        state_snapshot = {
            key: value
            for key, value in STATE.items()
            if key not in {"command"}
        }
        state_snapshot["form_settings"] = safe_form_settings_for_logs(
            STATE.get("form_settings") if isinstance(STATE.get("form_settings"), dict) else None
        )
        run_dir_value = STATE.get("run_dir")
        log_tail = list(STATE.get("log") or [])[-300:]

    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        readme = (
            "Game Profiler support bundle\n"
            "============================\n"
            "Send this zip when asking for help.\n"
            "It does not include any password.\n\n"
            f"Created: {stamp}\n"
            f"UI log: {UI_LOG_PATH}\n"
        )
        archive.writestr("README.txt", readme)
        # Every text in the bundle is redacted on the way in, whatever wrote it: a log from an older build, a
        # traceback or a child process line can still carry a URL with credentials in it.
        archive.writestr(
            "ui-state.json",
            redact_secrets(json.dumps(state_snapshot, indent=2, ensure_ascii=False)),
        )
        archive.writestr(
            "ui-console-tail.log", redact_secrets("\n".join(log_tail) + ("\n" if log_tail else ""))
        )
        if UI_LOG_PATH.is_file():
            archive.writestr("ui.log", redact_secrets(UI_LOG_PATH.read_text(encoding="utf-8", errors="replace")))

        run_dir = Path(run_dir_value) if run_dir_value else None
        if run_dir and run_dir.is_dir() and is_under_archive(run_dir):
            for relative in (
                "logs/extract.log",
                "logs/failures.json",
                "logs/SUPPORT.txt",
                "manifest.json",
                "job.json",
                "repos.json",
                "summary.csv",
            ):
                candidate = run_dir / relative
                if candidate.is_file():
                    archive.writestr(
                        f"run/{relative}",
                        redact_secrets(candidate.read_text(encoding="utf-8", errors="replace")),
                    )
    ui_log(f"Created support bundle: {bundle_path}")
    return bundle_path


def _empty_state() -> dict[str, Any]:
    return {
        "phase": "idle",
        "running": False,
        "command": [],
        "log": [],
        "returncode": None,
        "summary_path": None,
        "run_dir": None,
        "zip_path": None,
        "xlsx_path": None,
        "output_dir": str(DEFAULT_OUTPUT.resolve()),
        "started_at": None,
        "finished_at": None,
        "repos_ok": None,
        "repos_failed": None,
        "form_settings": None,
        "last_error": None,
    }


def extract_selected_repos(fields: dict[str, list[str]]) -> list[str]:
    return [value.strip() for value in fields.get("selected_repos", []) if value.strip()]


def merge_repo_selectors(*groups: list[str]) -> list[str]:
    """Merge repo selectors preserving order and dropping duplicates."""
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            key = item.strip()
            if not key:
                continue
            lowered = key.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            merged.append(key)
    return merged


def extract_form_settings(fields: dict[str, list[str]]) -> dict[str, Any]:
    def text(name: str) -> str:
        return fields.get(name, [""])[0].strip()

    return {
        "mode": text("mode") or "svn",
        "svn_url": text("svn_url"),
        "svn_user": text("svn_user"),
        "svn_tree_source": "local" if text("svn_tree_source") == "local" else "export",
        "plastic_server": text("plastic_server"),
        "plastic_user": text("plastic_user"),
        "plastic_tree_source": "local" if text("plastic_tree_source") == "local" else "download",
        "workers": text("workers") or str(config.WORKERS),
        "resume_run_dir": text("resume_run_dir"),
        "selected_repos": "\n".join(extract_selected_repos(fields)),
        "manual_repos": "\n".join(parse_repo_selectors(text("manual_repos"))),
        **p4_form_settings(fields),
        **hg_form_settings(fields),
    }


def parse_repo_selectors(text: str | list[str]) -> list[str]:
    if isinstance(text, list):
        return [line.strip() for line in text if str(line).strip()]
    return [line.strip() for line in str(text).splitlines() if line.strip()]


def is_under_archive(path: Path) -> bool:
    archive_root = DEFAULT_OUTPUT.resolve()
    resolved = path.resolve()
    return resolved == archive_root or archive_root in resolved.parents


_STEP = re.compile(r"\[([^\]]+)\] step (\d+)/(\d+) (.+)")


def compute_progress(log_lines: list[str], run_dir: str | None = None) -> dict[str, Any]:
    total = 0
    completed = 0
    failed = 0
    current = ""
    error_classes: dict[str, int] = {}
    active: dict[str, tuple[int, int, str]] = {}  # project -> step, number of steps, what it says now
    for line in log_lines:
        if step := _STEP.search(line):
            active[step.group(1)] = (int(step.group(2)), int(step.group(3)), step.group(4).strip())
        match = re.search(r"Extracting (\d+) repos", line)
        if match:
            total = int(match.group(1))
        if " OK " in line:
            completed += 1
            current = line.split(" OK ", 1)[1].split(":", 1)[0].strip()
            active.pop(current, None)
        elif "FAIL " in line:
            failed += 1
            current = line.split("FAIL ", 1)[1].split(":", 1)[0].strip()
            active.pop(current.split(" [", 1)[0], None)
            class_match = re.search(r"FAIL \S+ \[([^\]]+)\]", line)
            if class_match:
                error_class = class_match.group(1)
                error_classes[error_class] = error_classes.get(error_class, 0) + 1
    # Prefer durable job.json progress when available (survives UI refresh).
    if run_dir:
        job_path = Path(run_dir) / "job.json"
        if job_path.is_file():
            try:
                payload = json.loads(job_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {}
            if isinstance(payload, dict):
                total = int(payload.get("total") or total or 0)
                progress = payload.get("progress") or {}
                if isinstance(progress, dict):
                    completed = int(progress.get("ok", completed))
                    failed = int(progress.get("failed", failed))
                repos = payload.get("repos") or {}
                if isinstance(repos, dict):
                    error_classes = {}
                    for meta in repos.values():
                        if not isinstance(meta, dict) or meta.get("status") != "failed":
                            continue
                        error_class = str(meta.get("error_class") or "unknown")
                        error_classes[error_class] = error_classes.get(error_class, 0) + 1
    done = completed + failed
    # A project under way counts for the steps behind it, so one large project does not sit at 0 % until it is done.
    under_way = sum((number - 1) / of for number, of, _ in active.values())
    percent = min(100, int((done + under_way) / total * 100)) if total else 0
    return {
        "total": total,
        "completed": completed,
        "failed": failed,
        "done": done,
        "percent": percent,
        "current": current,
        "steps": [{"project": name, "text": f"Step {number} of {of}: {text}"} for name, (number, of, text) in active.items()],
        "error_classes": error_classes,
    }


def find_resumable_runs(limit: int = 8) -> list[dict[str, Any]]:
    """List recent run folders that still have pending or failed repos."""
    if not DEFAULT_OUTPUT.is_dir():
        return []
    runs: list[dict[str, Any]] = []
    candidates = sorted(
        DEFAULT_OUTPUT.glob("raw-extract-*"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for run_dir in candidates:
        if not run_dir.is_dir():
            continue
        job_path = run_dir / "job.json"
        summary_path = run_dir / "summary.csv"
        repos_path = run_dir / "repos.json"
        if not repos_path.is_file():
            continue
        total = 0
        ok = 0
        failed = 0
        analysis = "local"
        if job_path.is_file():
            try:
                payload = json.loads(job_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {}
            if isinstance(payload, dict):
                analysis = payload.get("data_analysis", "local")
                total = int(payload.get("total") or 0)
                progress = payload.get("progress") or {}
                if isinstance(progress, dict):
                    ok = int(progress.get("ok") or 0)
                    failed = int(progress.get("failed") or 0)
        if total <= 0 and repos_path.is_file():
            try:
                repos = json.loads(repos_path.read_text(encoding="utf-8"))
                total = len(repos) if isinstance(repos, list) else 0
            except (OSError, json.JSONDecodeError):
                total = 0
        pending = max(total - ok - failed, 0)
        if pending == 0 and failed == 0:
            continue
        runs.append(
            {
                "run_dir": str(run_dir),
                "name": run_dir.name,
                "data_analysis": analysis,
                "total": total,
                "ok": ok,
                "failed": failed,
                "pending": pending,
                "has_summary": summary_path.is_file(),
                "mtime": run_dir.stat().st_mtime,
            }
        )
        if len(runs) >= limit:
            break
    return runs


def maybe_capture_job_dir(line: str) -> None:
    text = line.strip()
    if not text.startswith("JOB_DIR="):
        return
    run_dir = Path(text.split("=", 1)[1].strip())
    if not run_dir.is_dir() or not is_under_archive(run_dir):
        return
    summary = run_dir / "summary.csv"
    set_state(
        run_dir=str(run_dir),
        summary_path=str(summary) if summary.is_file() else STATE.get("summary_path"),
        output_dir=str(DEFAULT_OUTPUT.resolve()),
    )


def open_output_folder(output_dir: Path) -> dict[str, Any]:
    if is_docker_mode():
        host_hint = os.environ.get("HOST_OUTPUT_HINT", "./outputs/raw-extracts")
        return {
            "opened": False,
            "path": str(output_dir),
            "message": (
                f"In Docker, open {host_hint} on your computer, "
                "or use the Download buttons below."
            ),
        }
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(output_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"opened": True, "path": str(output_dir), "message": "Opened output folder."}
    if sys.platform.startswith("win"):
        subprocess.Popen(
            ["explorer", os.path.normpath(str(output_dir))],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"opened": True, "path": str(output_dir), "message": "Opened output folder."}
    if shutil.which("xdg-open"):
        subprocess.Popen(
            ["xdg-open", str(output_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"opened": True, "path": str(output_dir), "message": "Opened output folder."}
    return {
        "opened": False,
        "path": str(output_dir),
        "message": f"No desktop file manager found. Open this folder manually: {output_dir}",
    }


def load_persisted_state() -> None:
    global STATE
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            STATE.update(data)
            STATE["running"] = False
            if STATE.get("phase") == "running":
                STATE["phase"] = "failed"
    except (OSError, json.JSONDecodeError):
        pass


def persist_state() -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    snapshot = {key: value for key, value in STATE.items() if key != "command"}
    STATE_FILE.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")


def set_state(**updates: Any) -> None:
    with LOCK:
        STATE.update(updates)
        persist_state()


def parse_manifest_from_log(log_lines: list[str]) -> dict[str, Any]:
    for line in reversed(log_lines):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "run_dir" in data:
            return data
    return {}


def count_summary_outcomes(summary_path: Path | None) -> tuple[int | None, int | None]:
    """Ground-truth (ok, failed) from the produced summary.csv itself.

    A row with a non-empty ``error`` column is a failure; everything else is a
    success. This reflects what is actually in the deliverable, independent of the
    extractor's own progress counters.
    """
    if not summary_path or not summary_path.is_file():
        return None, None
    try:
        ok = 0
        failed = 0
        with summary_path.open(newline="", encoding="utf-8") as handle:
            for row in DictReader(handle):
                if str(row.get("error") or "").strip():
                    failed += 1
                else:
                    ok += 1
        return ok, failed
    except OSError:
        return None, None


def finalize_run_state(log_lines: list[str], returncode: int) -> None:
    summary_path: Path | None = None
    zip_path: Path | None = None
    run_dir: Path | None = None
    manifest = parse_manifest_from_log(log_lines)

    for line in reversed(log_lines):
        if "Done. summary=" in line:
            candidate = Path(line.split("Done. summary=", 1)[1].strip()).resolve()
            if candidate.is_file() and DEFAULT_OUTPUT.resolve() in candidate.parents:
                summary_path = candidate
                run_dir = candidate.parent
            break
    for line in reversed(log_lines):
        if "Zip=" not in line:
            continue
        candidate = Path(line.split("Zip=", 1)[1].strip()).resolve()
        if candidate.is_file() and DEFAULT_OUTPUT.resolve() in candidate.parents:
            zip_path = candidate
            break

    if manifest.get("run_dir"):
        run_dir = Path(manifest["run_dir"])
    if manifest.get("zip"):
        zip_path = Path(manifest["zip"])

    if run_dir and not summary_path:
        candidate = Path(run_dir) / "summary.csv"
        if candidate.is_file():
            summary_path = candidate
    xlsx_path = summary_xlsx.write_workbook(summary_path) if summary_path else None
    csv_ok, csv_failed = count_summary_outcomes(summary_path)
    # Exit code 2 means some repos failed — still a usable partial/complete extract.
    if returncode == 0:
        phase = "completed"
    elif summary_path and returncode == 2:
        phase = "completed"
    else:
        phase = "failed"

    set_state(
        phase=phase,
        running=False,
        returncode=returncode,
        summary_path=str(summary_path) if summary_path else None,
        run_dir=str(run_dir) if run_dir else None,
        zip_path=str(zip_path) if zip_path else None,
        xlsx_path=str(xlsx_path) if xlsx_path else None,
        output_dir=str(DEFAULT_OUTPUT.resolve()),
        finished_at=datetime.now(timezone.utc).isoformat(),
        repos_ok=csv_ok if csv_ok is not None else manifest.get("ok"),
        repos_failed=csv_failed if csv_failed is not None else manifest.get("failed"),
        log=log_lines[-500:],
    )


LAST_LINE = [time.monotonic()]  # when the run last said something


def add_log(line: str) -> None:
    LAST_LINE[0] = time.monotonic()
    with LOCK:
        STATE["log"].append(redact_secrets(line.rstrip()))
        STATE["log"] = STATE["log"][-500:]
        persist_state()


def run_extraction(command: list[str], env_overrides: dict[str, str] | None = None) -> None:
    try:
        set_state(
            phase="running",
            running=True,
            command=command,
            log=[],
            returncode=None,
            summary_path=None,
            run_dir=None,
            zip_path=None,
            xlsx_path=None,
            output_dir=str(DEFAULT_OUTPUT.resolve()),
            started_at=datetime.now(timezone.utc).isoformat(),
            finished_at=None,
            repos_ok=None,
            repos_failed=None,
            last_error=None,
        )
        add_log("Starting analysis…")
        ui_log(f"Starting extraction command={redact_command_for_logs(command)}")
        add_log(
            f"Support logs: {UI_LOG_PATH} "
            "(use Download support logs if this run fails)"
        )
        proc = subprocess.Popen(
            command,
            cwd=str(ROOT),
            env={**os.environ, **(env_overrides or {})},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            add_log(line)
            maybe_capture_job_dir(line)
        returncode = proc.wait()
        with LOCK:
            log_lines = list(STATE["log"])
        finalize_run_state(log_lines, returncode)
        add_log(f"Finished with exit code {returncode}.")
        with LOCK:
            run_dir = STATE.get("run_dir")
            repos_failed = STATE.get("repos_failed")
        ui_log(
            f"Extraction finished exit_code={returncode} "
            f"run_dir={run_dir!r} repos_failed={repos_failed!r}"
        )
        if returncode != 0:
            reason = next((line.split("FAIL ", 1)[1] for line in reversed(log_lines) if "FAIL " in line), "")
            if not reason and log_lines:
                reason = log_lines[-1][:500]
            set_state(last_error=reason or "Analysis failed. Check the run log.")
    except Exception as exc:
        ui_log("Unable to start extraction", exc=exc)
        set_state(
            phase="failed",
            running=False,
            returncode=1,
            finished_at=datetime.now(timezone.utc).isoformat(),
            last_error=f"Unable to start extraction: {exc}",
        )
        add_log(f"Unable to start extraction: {exc}")
        add_log(f"Support log written to {UI_LOG_PATH}")


def is_docker_mode() -> bool:
    return os.environ.get("EXTRACT_UI_DOCKER", "").strip().lower() in {"1", "true", "yes"}


def hg_repos_dir() -> str:
    return hg_default_repos_dir(is_docker_mode(), ROOT)


def default_plastic_workspaces_dir() -> str:
    """Folder of already-updated Plastic workspaces named after their repositories, used instead of downloading."""
    return os.environ.get(
        "DEFAULT_PLASTIC_WORKSPACES_DIR",
        "/data/plastic-workspaces" if is_docker_mode() else str((ROOT / config.get("LOCAL_PLASTIC_WORKSPACES_DIR", "plastic-workspaces")).resolve()),
    )


def default_svn_workingcopies_dir() -> str:
    """Folder of already-updated Subversion working copies (mounted read-only in Docker), used instead of exporting."""
    return os.environ.get(
        "DEFAULT_SVN_WORKINGCOPIES_DIR",
        "/data/svn-workingcopies" if is_docker_mode() else str((ROOT / config.get("LOCAL_SVN_WORKINGCOPIES_DIR", "svn-workingcopies")).resolve()),
    )


def _form_text(fields: dict[str, list[str]], name: str) -> str:
    return fields.get(name, [""])[0].strip()


def _form_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


# ── Perforce ────────────────────────────────────────────────────────────────
# The Perforce mode of the browser UI: its form, its browser script and its server handlers.
#
# The password reaches the server only in the request that needs it (browse, history preview, start); it is given
# to ``p4`` in the environment, never saved in the form settings, the UI state, the browser's storage or a log line.

P4_PASSWORD_FIELD = "p4_password"
P4_TREE_SOURCES = ("download", "full", "local")
# Form fields kept between visits (in the browser and in the UI state). Never the password.
P4_SETTINGS = ("p4_port", "p4_user", "p4_fingerprint", "p4_paths", "p4_history", "p4_changelist", "p4_tree_source",
            "p4_local_dir", "p4_workspace", "p4_client_prefix")


def p4_default_workspaces_dir(docker: bool, root: Path) -> str:
    """Folder of synced Perforce workspaces (mounted read-only in Docker), used instead of downloading."""
    return os.environ.get("DEFAULT_P4_WORKSPACES_DIR",
                          "/data/p4-workspaces" if docker else str((root / "p4-workspaces").resolve()))


def p4_form_settings(fields: dict[str, list[str]]) -> dict[str, str]:
    out = {name: _form_text(fields, name) for name in P4_SETTINGS}
    out["p4_tree_source"] = out["p4_tree_source"] if out["p4_tree_source"] in P4_TREE_SOURCES else "download"
    return out


def _p4_histories(text: str) -> dict[str, str]:
    """``PATH=HISTORY`` lines -> ``{normalized path: normalized history}``. Raises ValueError."""
    out = {}
    for line in _form_lines(text):
        path, sep, history = line.rpartition("=")
        if not sep:
            raise ValueError(f"history path line without PATH=: {line!r}")
        out[p4_metrics.normalize_depot_path(path)] = p4_metrics.normalize_depot_path(history)
    return out


def _p4_connect(fields: dict[str, list[str]]) -> p4_metrics.P4Conn:
    port, user = _form_text(fields, "p4_port"), _form_text(fields, "p4_user")
    if not port or not user:
        raise ValueError("Enter the Perforce server and user first.")
    conn = p4_metrics.P4Conn(port=port, user=user, password=fields.get(P4_PASSWORD_FIELD, [""])[0])
    p4_metrics.connect(conn, fingerprint=_form_text(fields, "p4_fingerprint"))
    return conn


def _p4_respond_error(log: Callable[..., None], what: str, fields: dict[str, list[str]], exc: Exception,
                   ) -> tuple[int, dict[str, Any]]:
    log(f"{what} failed port={_form_text(fields, 'p4_port')!r} user={_form_text(fields, 'p4_user')!r}: {str(exc)[:300]}")
    return HTTPStatus.BAD_REQUEST, {"error": str(exc)[:500]}


def p4_discover(fields: dict[str, list[str]], log: Callable[..., None]) -> tuple[int, dict[str, Any]]:
    """What is below ``p4_browse``: the depots ("" ), a stream depot's streams, or a folder's sub-folders.

    Each item: ``{path, label, open (has something below), add (can be measured)}``."""
    where = _form_text(fields, "p4_browse").rstrip("/")
    try:
        conn = _p4_connect(fields)
        if not where:
            items = [{"path": f"//{d['name']}", "label": f"//{d['name']}  ({d['type']} depot)", "open": True,
                      "add": d["type"] != "stream"} for d in p4_metrics.list_depots(conn)]
        else:
            if not where.startswith("//") or any(ch in where for ch in "@#*") or "..." in where:
                raise ValueError(f"not a depot folder: {where!r}")
            depot = where[2:].split("/", 1)[0]
            types = {d["name"]: d["type"] for d in p4_metrics.list_depots(conn)}
            if "/" not in where[2:] and types.get(depot) == "stream":
                items = [{"path": s["stream"], "label": f"{s['stream']}  ({s['type']}"
                          + (f", parent {s['parent']}" if s["parent"] != "none" else "") + ")", "open": True, "add": True}
                         for s in sorted(p4_metrics.list_streams(conn, depot), key=lambda s: s["stream"].lower())]
            else:
                items = [{"path": d["dir"], "label": d["dir"], "open": True, "add": True}
                         for d in p4_metrics.run_marshal(conn, "dirs", f"{where}/*", timeout=120) if d.get("dir")]
        log(f"Discover p4 ok port={conn.port!r} user={conn.user!r} at={where or '//'!r} count={len(items)}")
    except Exception as exc:  # noqa: BLE001 - P4Error messages carry no credentials (scrubbed)
        return _p4_respond_error(log, "Discover p4", fields, exc)
    return HTTPStatus.OK, {"at": where, "items": items}


def p4_preview(fields: dict[str, list[str]], log: Callable[..., None]) -> tuple[int, dict[str, Any]]:
    """For each lines path: where its commits are counted from, as the run will do it, so the user sees and can
    change it before starting. A row with an error blocks the start."""
    try:
        paths = _form_lines(fields.get("p4_paths", [""])[0])
        if not paths:
            raise ValueError("Add at least one depot path or stream.")
        given = _p4_histories(fields.get("p4_history", [""])[0])
        conn = _p4_connect(fields)
    except Exception as exc:  # noqa: BLE001
        return _p4_respond_error(log, "Preview p4", fields, exc)
    rows = []
    for raw in paths:
        row: dict[str, Any] = {"input": raw}
        try:
            path = p4_metrics.normalize_depot_path(raw)
            row["path"] = path
            suggested = p4_metrics.resolve_scope(conn, path)
            scope = p4_metrics.resolve_scope(conn, path, given.get(path, "")) if path in given else suggested
            row.update(
                stream=scope.stream, history=[p + "..." for p in scope.history],
                suggested=[p + "..." for p in suggested.history], override=given.get(path, ""),
                warnings=scope.warnings)
        except Exception as exc:  # noqa: BLE001
            row["error"] = str(exc)[:300]
        rows.append(row)
    log(f"Preview p4 ok port={conn.port!r} user={conn.user!r} paths={len(rows)}")
    return HTTPStatus.OK, {"rows": rows}


def p4_add_to_command(fields: dict[str, list[str]], command: list[str], env: dict[str, str], *, resume: bool,
                   workspaces_dir: str) -> str:
    """Append the Perforce options to the profiler command; "" when fine, else the error to show."""
    password = fields.get(P4_PASSWORD_FIELD, [""])[0]
    if password:
        env["P4_PASSWORD"] = password  # the environment only: never argv, never a file
    if resume:
        return ""  # the targets come from the run's repos.json
    port, user = _form_text(fields, "p4_port"), _form_text(fields, "p4_user")
    paths = _form_lines(fields.get("p4_paths", [""])[0])
    if not (port and user and paths):
        return "Enter the Perforce server and user, and choose at least one depot path or stream."
    try:
        normalized = [p4_metrics.normalize_depot_path(p) for p in paths]
        histories = _p4_histories(fields.get("p4_history", [""])[0])
    except ValueError as exc:
        return str(exc)
    command.extend(["--p4-port", port, "--p4-user", user])
    for path in normalized:
        command.extend(["--p4-path", path])
    for path, history in histories.items():
        if path in normalized:
            command.extend(["--p4-history-path", f"{path}={history}"])
    changelist = _form_text(fields, "p4_changelist")
    if changelist:
        if not changelist.isdigit() or int(changelist) < 1:
            return "The changelist must be a submitted changelist number, or empty for the newest."
        command.extend(["--p4-changelist", str(int(changelist))])
    for flag, name in (("--p4-fingerprint", "p4_fingerprint"), ("--p4-client-prefix", "p4_client_prefix")):
        if _form_text(fields, name):
            command.extend([flag, _form_text(fields, name)])
    source = _form_text(fields, "p4_tree_source")
    if source == "full":
        command.append("--p4-full-download")
    elif source == "local":
        root = Path(workspaces_dir)
        if not root.is_dir():
            return ("Workspaces folder not found. Put your synced Perforce workspaces in ./p4-workspaces "
                    "(or set DEFAULT_P4_WORKSPACES_DIR), or choose to download from the server.")
        sub = _form_text(fields, "p4_local_dir").strip("/\\")
        if sub:
            if len(normalized) != 1:
                return "A workspace folder can be given for one depot path at a time."
            folder = (root / sub).resolve()
            if root.resolve() != folder and root.resolve() not in folder.parents:
                return "The workspace folder must be inside the workspaces folder."
            command.extend(["--p4-local-dir", f"{normalized[0]}={folder}"])
        else:
            command.extend(["--p4-local-root", str(root)])
        if _form_text(fields, "p4_workspace"):
            command.extend(["--p4-workspace", _form_text(fields, "p4_workspace")])
    return ""


P4_CHOICE_HTML = """
  <label class="choice"><input type="radio" name="mode" value="p4"> <strong>Perforce (server)</strong><span class="small">Depot paths and streams on a Perforce (Helix Core) server. Read-only; needs <code>p4</code> on the machine running this UI (the Docker image has it).</span></label>"""

P4_FIELDS_HTML = """
  <div id="p4-fields" class="hidden">
    <label class="field">Server<span class="req">*</span> <span class="small">(P4PORT)</span></label><input name="p4_port" id="p4-port" placeholder="ssl:perforce.example.com:1666" autocomplete="off" spellcheck="false">
    <label class="field">User<span class="req">*</span></label><input name="p4_user" id="p4-user" autocomplete="off" spellcheck="false">
    <label class="field">Password <span class="small">(held in memory for this run only; given to p4 in its environment)</span></label><input name="p4_password" id="p4-password" type="password" autocomplete="off" spellcheck="false">
    <label class="field">SSL fingerprint <span class="small">(only for an <code>ssl:</code> server: the fingerprint your Perforce admin confirmed; it is never accepted automatically)</span></label><input name="p4_fingerprint" id="p4-fingerprint" autocomplete="off" spellcheck="false">
    <label class="field">Where do the files come from?</label>
    <select name="p4_tree_source" id="p4-tree-source"><option value="download">Download the changelist: code and the files the rules read (binary assets stay empty placeholders)</option><option value="full">Download every file of the changelist, binary assets included</option><option value="local">Use a workspace I already synced on this computer</option></select>
    <div id="p4-local-fields" class="hidden">
      <p class="notice"><strong>Synced workspace:</strong> put it in the workspaces folder (default <code>./p4-workspaces</code>, or <code>DEFAULT_P4_WORKSPACES_DIR</code>; read-only in Docker). It is read in place and never changed: no <code>p4</code> command runs in it.</p>
      <label class="field">Folder inside the workspaces folder <span class="small">(empty: found as <code>&lt;path under the depot&gt;</code> or <code>&lt;depot&gt;/&lt;path&gt;</code>; one depot path only when given)</span></label><input name="p4_local_dir" id="p4-local-dir" placeholder="studio-ws" autocomplete="off" spellcheck="false">
      <label class="field">Workspace name <span class="small">(recommended: every file's revision is compared with the changelist; without it only names and sizes are)</span></label><input name="p4_workspace" id="p4-workspace" autocomplete="off" spellcheck="false">
    </div>
    <div class="inline-actions"><button type="button" id="p4-browse-root" class="secondary">Load depots and streams</button><span class="small" id="p4-browse-at"></span></div>
    <div id="p4-browser" class="repo-picker hidden"></div>
    <p class="notice"><strong>Perforce:</strong> each path becomes one row. Load depots and streams lists the depots, streams and folders: Open goes into one, Add puts it in the list below. Lines are counted on that path (one branch or stream) at the pinned changelist; commits on its history path, which Show history paths shows before the run and you can change. Nothing on the server is changed: only reading commands run, and a download goes through a temporary client that is deleted at the end. Reading file lists and line counts of the history has its own time limit (<code>P4_DETAIL_TIMEOUT</code>); what does not fit is left out with a warning. The password is never written to disk, logs or the archive: <code>p4 login -p</code> turns it into a ticket for the run only.</p>
    <label class="field">Depot paths or streams<span class="req">*</span></label>
    <textarea name="p4_paths" id="p4-paths" placeholder="//depot/Game/Main&#10;//GameStreams/main"></textarea>
    <p class="notice">One depot path or stream per line. Add them from the list above, or type them.</p>
    <div class="inline-actions"><button type="button" id="p4-preview" class="secondary">Show history paths</button><span class="small" id="p4-preview-state"></span></div>
    <div id="p4-preview-box"></div>
    <textarea name="p4_history" id="p4-history" hidden></textarea>
    <label class="field">Changelist <span class="small">(empty: the newest submitted one when the run starts; files and history both stop there)</span></label><input name="p4_changelist" id="p4-changelist" type="number" min="1" autocomplete="off">
    <label class="field">Temporary client name prefix <span class="small">(optional, for servers whose triggers require a name pattern; the client is <code>&lt;prefix&gt;lh2-profiler-&lt;random&gt;</code> and is deleted at the end)</span></label><input name="p4_client_prefix" id="p4-client-prefix" autocomplete="off" spellcheck="false">
  </div>"""

P4_SCRIPT = r"""<script>
(function(){
const $=s=>document.querySelector(s);
const val=n=>(($('[name='+n+']')||{}).value||'').trim();
let userHistory={};   // normalized path -> history path the user typed
let previewedKey=null, previewRows=[];
function conn(){ return {p4_port:val('p4_port'), p4_user:val('p4_user'), p4_password:($('#p4-password')||{}).value||'', p4_fingerprint:val('p4_fingerprint')}; }
function paths(){ return val('p4_paths').split(/\n+/).map(s=>s.trim()).filter(Boolean); }
function historyLines(){ return Object.entries(userHistory).filter(([,v])=>v).map(([p,v])=>p+'='+v); }
function syncHistory(){ $('#p4-history').value=historyLines().join('\n'); }
function key(){ return JSON.stringify([conn().p4_port, conn().p4_user, paths(), historyLines()]); }
function showState(){
  const el=$('#p4-preview-state');
  if (!paths().length) { el.textContent=''; return; }
  el.textContent = previewedKey===key() ? 'History paths checked.' : 'Press Show history paths to check where commits are counted from.';
  el.className='small '+(previewedKey===key() ? 'success-text' : 'warning-text');
}
function addPath(path){
  const list=paths(); if (!list.includes(path)) list.push(path);
  $('#p4-paths').value=list.join('\n'); showState(); preview();
}
async function browse(where){
  showFormError('');
  const box=$('#p4-browser'); const button=$('#p4-browse-root');
  setButtonLoading(button, true, 'Load depots and streams');
  box.innerHTML='<p class="picker-loading">Reading depots and streams from the Perforce server…</p>'; box.classList.remove('hidden');
  try {
    const payload=await postDiscover('/discover/p4', {...conn(), p4_browse:where||''});
    $('#p4-browse-at').textContent=payload.at ? 'In '+payload.at : 'Depots';
    box.innerHTML='';
    if (payload.at) {
      const up=payload.at.lastIndexOf('/')>1 ? payload.at.slice(0, payload.at.lastIndexOf('/')) : '';
      const row=document.createElement('div'); row.className='repo-option';
      const b=document.createElement('button'); b.type='button'; b.className='secondary'; b.textContent='Up'; b.onclick=()=>browse(up);
      row.appendChild(b); box.appendChild(row);
    }
    if (!payload.items.length) { const p=document.createElement('p'); p.className='picker-empty'; p.textContent='Nothing below this folder.'; box.appendChild(p); }
    payload.items.forEach(item=>{
      const row=document.createElement('div'); row.className='repo-option';
      const name=document.createElement('span'); name.textContent=item.label; name.style.flex='1';
      row.appendChild(name);
      if (item.open) { const b=document.createElement('button'); b.type='button'; b.className='secondary'; b.textContent='Open'; b.onclick=()=>browse(item.path); row.appendChild(b); }
      if (item.add) { const b=document.createElement('button'); b.type='button'; b.className='secondary'; b.textContent='Add'; b.onclick=()=>addPath(item.path); row.appendChild(b); }
      box.appendChild(row);
    });
  } catch (error) {
    box.classList.add('hidden'); showFormError(error.message);
  } finally { setButtonLoading(button, false); }
}
function cell(tr, text, mono){ const td=document.createElement('td'); td.textContent=text; if (mono) td.style.fontFamily='var(--mono)'; tr.appendChild(td); return td; }
function renderPreview(rows){
  const box=$('#p4-preview-box'); box.innerHTML='';
  const table=document.createElement('table');
  const head=document.createElement('tr'); ['Lines from','Commits counted from','Change it to'].forEach(t=>{ const th=document.createElement('th'); th.textContent=t; head.appendChild(th); });
  table.appendChild(head);
  rows.forEach(row=>{
    const tr=document.createElement('tr');
    cell(tr, (row.path||row.input)+(row.stream ? '  (stream '+row.stream+')' : ''), true);
    if (row.error) { const td=cell(tr, row.error); td.className='bad'; td.colSpan=2; table.appendChild(tr); return; }
    const td=cell(tr, row.history.join(', '), true);
    if (row.override) td.appendChild(Object.assign(document.createElement('div'), {className:'small', textContent:'suggested: '+row.suggested.join(', ')}));
    (row.warnings||[]).forEach(w=>td.appendChild(Object.assign(document.createElement('div'), {className:'small warning-text', textContent:w})));
    const inputCell=document.createElement('td');
    const input=document.createElement('input'); input.dataset.path=row.path; input.value=userHistory[row.path]||''; input.placeholder='e.g. //depot/Game'; input.spellcheck=false;
    input.addEventListener('input', ()=>{ userHistory[row.path]=input.value.trim(); syncHistory(); showState(); persistFormSettings(readFormSettings()); });
    inputCell.appendChild(input); tr.appendChild(inputCell); table.appendChild(tr);
  });
  box.appendChild(table);
}
async function preview(){
  showFormError('');
  if (!paths().length) { $('#p4-preview-box').innerHTML=''; showState(); return false; }
  const button=$('#p4-preview'); setButtonLoading(button, true, 'Show history paths');
  const asked=key();
  try {
    syncHistory();
    const payload=await postDiscover('/preview/p4', {...conn(), p4_paths:paths().join('\n'), p4_history:historyLines().join('\n')});
    previewRows=payload.rows; renderPreview(previewRows);
    previewedKey = previewRows.some(r=>r.error) ? null : asked;
    return previewedKey!==null;
  } catch (error) { previewedKey=null; showFormError(error.message); return false; }
  finally { setButtonLoading(button, false); showState(); }
}
function chooseSource(){ $('#p4-local-fields').classList.toggle('hidden', val('p4_tree_source')!=='local'); }
window.p4ReadSettings=function(data){
  syncHistory();
  const out={};
  ['p4_port','p4_user','p4_fingerprint','p4_paths','p4_history','p4_changelist','p4_tree_source','p4_local_dir','p4_workspace','p4_client_prefix'].forEach(n=>out[n]=data.get(n)||'');
  return out;   // never the password
};
window.p4RestoreSettings=function(settings){
  ['p4_port','p4_user','p4_fingerprint','p4_paths','p4_history','p4_changelist','p4_local_dir','p4_workspace','p4_client_prefix'].forEach(n=>{ const el=$('[name='+n+']'); if (el && settings[n]!=null) el.value=settings[n]; });
  if (settings.p4_tree_source) $('#p4-tree-source').value=settings.p4_tree_source;
  userHistory={};
  (settings.p4_history||'').split(/\n+/).filter(Boolean).forEach(line=>{ const i=line.lastIndexOf('='); if (i>0) userHistory[line.slice(0,i)]=line.slice(i+1); });
  chooseSource(); showState();
};
// The start is refused until the history paths of exactly these paths were shown: the run counts commits there.
window.p4Validate=function(errors){
  if (!val('p4_port')) errors.push(['p4-port','Enter the Perforce server (P4PORT).']);
  if (!val('p4_user')) errors.push(['p4-user','Enter the Perforce user.']);
  if (!paths().length) errors.push(['p4-paths','Load depots and streams and add some, or type depot paths.']);
  else if (previewedKey!==key()) {
    errors.push(['p4-paths','Check where commits are counted from (below), then press Create output again.']);
    if (val('p4_port') && val('p4_user')) preview();
  }
};
document.addEventListener('DOMContentLoaded', ()=>{
  $('#p4-browse-root').addEventListener('click', ()=>browse(''));
  $('#p4-preview').addEventListener('click', preview);
  $('#p4-tree-source').addEventListener('change', chooseSource);
  $('#p4-paths').addEventListener('input', showState);
  ['p4_port','p4_user'].forEach(n=>$('[name='+n+']').addEventListener('input', showState));
  chooseSource();
});
})();
</script>"""


# ── Mercurial ───────────────────────────────────────────────────────────────
# The Mercurial mode of the browser UI: its form, its browser script and its server handlers.
#
# The repositories are folders in the repositories folder (``./hg-repos``, ``DEFAULT_HG_REPOS_DIR``; read-only in
# Docker). Before a run the UI shows every open head of each repository and the one that will be measured; the user
# can pick another. A head chosen only for being the newest has to be confirmed (or another picked) before the run
# starts: the server checks that too.

# Form fields kept between visits (in the browser and in the UI state).
HG_SETTINGS = ("hg_repos", "hg_branch", "hg_rev", "hg_heads", "hg_picks")
HG_MAX_HEADS_SHOWN = 50  # open heads listed (with a file count each) per repository
HG_MISSING = ("Mercurial is missing. Close the profiler and start it with run.bat, run.sh or run.command, which set it up "
           "(or: python -m pip install --require-hashes -r requirements-hg.txt).")
HG_NO_FOLDER = "Repositories folder not found. Put your Mercurial repositories in ./hg-repos (or set DEFAULT_HG_REPOS_DIR)."

# What the last hg_preview showed for each set of inputs: (folder, branch, rev, heads) -> measured node, or "" when that
# head was chosen only for being the newest (it must be confirmed by picking it).
_HG_PREVIEWED: dict[tuple[str, str, str, str], str] = {}
_HG_LOCK = threading.Lock()


def hg_default_repos_dir(docker: bool, root: Path) -> str:
    """Folder of local Mercurial repositories, one per sub-folder (mounted read-only in Docker)."""
    return os.environ.get("DEFAULT_HG_REPOS_DIR", "/data/hg-repos" if docker else str((root / "hg-repos").resolve()))


def hg_form_settings(fields: dict[str, list[str]]) -> dict[str, str]:
    return {name: _form_text(fields, name) for name in HG_SETTINGS}


def _hg_names(fields: dict[str, list[str]]) -> list[str]:
    out: list[str] = []
    for name in _form_lines(fields.get("hg_repos", [""])[0]):
        name = name.strip("/\\")
        if name and name not in out:
            out.append(name)
    return out


def _hg_folder(root: Path, name: str) -> Path:
    """The repository folder ``name`` inside the repositories folder. Raises ValueError."""
    folder = (root / name).resolve()
    base = root.resolve()
    if folder == base or base not in folder.parents:
        raise ValueError(f"{name}: the repository must be a folder inside the repositories folder")
    if not (folder / ".hg").is_dir():
        raise ValueError(f"{name}: not a Mercurial repository (no .hg folder) in the repositories folder")
    return folder


def _hg_per_name(text: str, names: list[str], what: str, *, shared: bool) -> dict[str, str]:
    """``NAME=VALUE`` lines, or one bare ``VALUE`` for every repository (``shared``) or for the only one.

    Raises ValueError."""
    out: dict[str, str] = {}
    bare = ""
    for line in _form_lines(text):
        key, sep, value = line.rpartition("=")
        if sep and key.strip().strip("/\\") in names:
            out[key.strip().strip("/\\")] = value.strip()
        elif sep and key.strip():
            raise ValueError(f"{what}: {key.strip()} is not one of the repositories chosen")
        elif bare:
            raise ValueError(f"{what}: give one value, or NAME=VALUE lines, one per repository")
        else:
            bare = line
    if bare:
        if not shared and len(names) > 1:
            raise ValueError(f"{what} names commits of one repository: with several, write NAME=VALUE lines")
        for name in names:
            out.setdefault(name, bare)
    return out


def _hg_heads(text: str, what: str) -> str:
    nodes = [n.lower() for n in re.split(r"[\s,]+", text) if n]
    bad = [n for n in nodes if not re.fullmatch(r"[0-9a-f]{40}", n)]
    if bad:
        raise ValueError(f"{what}: saved heads are full 40-character hashes (from hg_source.json), not {bad[0]!r}")
    return ",".join(nodes)


def _hg_inputs(fields: dict[str, list[str]], root: Path) -> list[dict[str, Any]]:
    """One entry per chosen repository: folder, branch, rev (the head picked in the hg_preview first), heads, picked.

    Raises ValueError."""
    names = _hg_names(fields)
    if not names:
        raise ValueError("Choose at least one repository from the repositories folder.")
    branches = _hg_per_name(fields.get("hg_branch", [""])[0], names, "Branch or bookmark", shared=True)
    revs = _hg_per_name(fields.get("hg_rev", [""])[0], names, "Commit", shared=False)
    heads = _hg_per_name(fields.get("hg_heads", [""])[0], names, "Saved heads", shared=False)
    picks = _hg_per_name(fields.get("hg_picks", [""])[0], names, "Picked head", shared=False)
    out = []
    for name in names:
        pick = picks.get(name, "").lower()
        if pick and not re.fullmatch(r"[0-9a-f]{40}", pick):
            raise ValueError(f"{name}: the picked head is not a full hash")
        out.append({"name": name, "folder": _hg_folder(root, name), "branch": "" if pick else branches.get(name, ""),
                    "rev": pick or revs.get(name, ""), "heads": _hg_heads(heads.get(name, ""), f"{name} saved heads"),
                    "picked": bool(pick)})
    return out


def _hg_key(entry: dict[str, Any]) -> tuple[str, str, str, str]:
    return (str(entry["folder"]), entry["branch"], entry["rev"], entry["heads"])


def hg_discover(fields: dict[str, list[str]], log: Callable[..., None], repos_dir: str) -> tuple[int, dict[str, Any]]:
    """The Mercurial repositories in the repositories folder: each sub-folder with a ``.hg`` folder."""
    root = Path(repos_dir)
    if not root.is_dir():
        return HTTPStatus.BAD_REQUEST, {"error": HG_NO_FOLDER}
    items = [{"path": d.name, "label": d.name, "add": True}
             for d in sorted(root.iterdir(), key=lambda d: d.name.lower()) if d.is_dir() and (d / ".hg").is_dir()]
    log(f"Discover hg ok count={len(items)}")
    return HTTPStatus.OK, {"at": str(root), "items": items}


def _hg_head_row(h: hg_metrics.HgRepo, c: hg_metrics.Commit, measured: hg_metrics.Commit) -> dict[str, Any]:
    return {"rev": c.rev, "node": c.node, "branch": c.branch, "bookmarks": c.bookmarks, "date": c.date,
            "closed": c.closes, "files": len(hg_metrics.manifest(h, c.rev)), "measured": c.rev == measured.rev}


def _hg_preview_one(entry: dict[str, Any], log: logging.Logger) -> dict[str, Any]:
    tmp = Path(tempfile.mkdtemp(prefix="lh2-hg-preview-"))
    try:
        h = hg_metrics.open_repo(entry["folder"], tmp / "work", log)
        try:
            pin_rev, pin_node = hg_metrics.tip(h)
            if pin_rev < 0:
                raise hg_metrics.HgError(f"{entry['name']} has no commits")
            commits = hg_metrics.read_commits(h, f"0:{pin_rev}", 600)
            sel = hg_metrics.select(h, commits, name=entry["name"], given_rev=entry["rev"],
                                    given_heads=[n for n in entry["heads"].split(",") if n],
                                    given_branch=entry["branch"])
            heads = [_hg_head_row(h, c, sel.chosen) for c in sel.open_heads[:HG_MAX_HEADS_SHOWN]]
            measured = next((r for r in heads if r["measured"]), None) or _hg_head_row(h, sel.chosen, sel.chosen)
        finally:
            hg_metrics.close_repo(h)
    finally:
        hg_metrics.remove_tree(tmp)
    return {"pin": {"rev": pin_rev, "node": pin_node}, "commits": len(sel.history), "rule": sel.rule,
            "heads": heads, "more_heads": max(0, len(sel.open_heads) - HG_MAX_HEADS_SHOWN), "measured": measured,
            "chosen_by": sel.chosen_by, "needs_confirm": sel.chosen_by == "newest head", "warnings": sel.warnings}


def hg_preview(fields: dict[str, list[str]], log: Callable[..., None], repos_dir: str) -> tuple[int, dict[str, Any]]:
    """For each repository: every open head, the one that will be measured and why, as the run will choose it."""
    if not hg_metrics.hg_available():
        return HTTPStatus.BAD_REQUEST, {"error": HG_MISSING}
    try:
        entries = _hg_inputs(fields, Path(repos_dir))
    except ValueError as exc:
        return HTTPStatus.BAD_REQUEST, {"error": str(exc)[:500]}
    quiet = logging.getLogger("hg-ui-preview")
    rows = []
    for entry in entries:
        row: dict[str, Any] = {"name": entry["name"], "picked": entry["picked"]}
        try:
            row.update(_hg_preview_one(entry, quiet))
            with _HG_LOCK:
                _HG_PREVIEWED[_hg_key(entry)] = "" if row["needs_confirm"] else row["measured"]["node"]
        except (hg_metrics.HgError, OSError, ValueError) as exc:
            row["error"] = str(exc)[:300]
        rows.append(row)
    log(f"Preview hg repos={len(rows)} errors={sum(1 for r in rows if 'error' in r)} "
        f"to_confirm={sum(1 for r in rows if r.get('needs_confirm'))}")
    return HTTPStatus.OK, {"rows": rows}


def hg_add_to_command(fields: dict[str, list[str]], command: list[str], *, resume: bool, repos_dir: str) -> str:
    """Append the Mercurial options to the profiler command; "" when fine, else the error to show."""
    if resume:
        return ""  # the targets come from the run's repos.json
    if not hg_metrics.hg_available():
        return HG_MISSING
    root = Path(repos_dir)
    if not root.is_dir():
        return HG_NO_FOLDER
    try:
        entries = _hg_inputs(fields, root)
    except ValueError as exc:
        return str(exc)
    for entry in entries:
        if entry["picked"]:
            continue  # the user picked this head in the hg_preview: it is measured
        with _HG_LOCK:
            seen = _HG_PREVIEWED.get(_hg_key(entry))
        if seen is None:
            return f"{entry['name']}: press Show heads first to see which head will be measured."
        if not seen:
            return (f"{entry['name']}: the head to measure was chosen only for being the newest. Confirm it, or pick "
                    "another head, under Show heads.")
    for entry in entries:
        folder = str(entry["folder"])
        command.extend(["--hg-repo", folder])
        for flag, value in (("--hg-branch", entry["branch"]), ("--hg-rev", entry["rev"]), ("--hg-heads", entry["heads"])):
            if value:
                command.extend([flag, f"{folder}={value}"])
    return ""


HG_CHOICE_HTML = """
  <label class="choice"><input type="radio" name="mode" value="hg"> <strong>Mercurial (local)</strong><span class="small">Mercurial repositories in a folder on this computer. Read-only: read through a temporary view, never changed; nothing is downloaded.</span></label>"""

HG_FIELDS_HTML = """
  <div id="hg-fields" class="hidden">
    <p class="notice"><strong>Repositories folder:</strong> put each repository (a folder with <code>.hg</code>) in <code>__HG_REPOS_DIR__</code> (default <code>./hg-repos</code>, or <code>DEFAULT_HG_REPOS_DIR</code>; read-only in Docker).</p>
    <div class="inline-actions"><button type="button" id="hg-list" class="secondary">Load repositories</button><span class="small" id="hg-list-at"></span></div>
    <div id="hg-browser" class="repo-picker hidden"></div>
    <p class="notice"><strong>Mercurial:</strong> each repository becomes one row. Load repositories lists the folders with <code>.hg</code> in the repositories folder: Add puts one in the list below. The newest commit is pinned when the run starts. Commits are counted on every branch, merges and closed branches included (secret ones are left out); lines on one branch: of several open heads, the one with the <code>@</code> bookmark, then <code>main</code>, <code>master</code>, <code>trunk</code> or <code>default</code>, else the newest, which you must confirm. Largefiles and LFS files are never downloaded.</p>
    <label class="field">Repository folders<span class="req">*</span></label>
    <textarea name="hg_repos" id="hg-repos" placeholder="my-game&#10;my-tools"></textarea>
    <p class="notice">One folder name per line, as in the repositories folder. Add them from the list above, or type them.</p>
    <label class="field">Branch or bookmark <span class="small">(empty: <code>default</code>; with several repositories also <code>NAME=branch</code> lines)</span></label><input name="hg_branch" id="hg-branch" placeholder="default" autocomplete="off" spellcheck="false">
    <label class="field">Commit <span class="small">(optional: a hash, revision number, tag or bookmark whose files are measured; one repository, or <code>NAME=commit</code> lines)</span></label><input name="hg_rev" id="hg-rev" autocomplete="off" spellcheck="false">
    <label class="field">Saved heads <span class="small">(optional: the <code>heads</code> of an earlier run's <code>hg_source.json</code>, to repeat it exactly; one repository, or <code>NAME=hash,hash</code> lines)</span></label><textarea name="hg_heads" id="hg-heads" spellcheck="false"></textarea>
    <div class="inline-actions"><button type="button" id="hg-preview" class="secondary">Show heads</button><span class="small" id="hg-preview-state"></span></div>
    <div id="hg-preview-box"></div>
    <textarea name="hg_picks" id="hg-picks" hidden></textarea>
  </div>"""

HG_SCRIPT = r"""<script>
(function(){
const $=s=>document.querySelector(s);
const val=n=>(($('[name='+n+']')||{}).value||'').trim();
let picks={};   // repository name -> full hash of the head the user picked
let previewedKey=null, previewRows=[];
function repos(){ return [...new Set(val('hg_repos').split(/\n+/).map(s=>s.trim().replace(/^[\\/]+|[\\/]+$/g,'')).filter(Boolean))]; }
function pickLines(){ const names=repos(); return Object.entries(picks).filter(([n,v])=>v && names.includes(n)).map(([n,v])=>n+'='+v); }
function syncPicks(){ $('#hg-picks').value=pickLines().join('\n'); }
function key(){ return JSON.stringify([repos(), val('hg_branch'), val('hg_rev'), val('hg_heads'), pickLines()]); }
function showState(){
  const el=$('#hg-preview-state');
  if (!repos().length) { el.textContent=''; return; }
  const checked=previewedKey===key();
  const open=checked && previewRows.some(r=>r.needs_confirm);
  el.textContent = !checked ? 'Press Show heads to see which head of each repository will be measured.' : open ? 'Confirm the head marked below, or pick another.' : 'Heads checked.';
  el.className='small '+(checked && !open ? 'success-text' : 'warning-text');
}
function addRepo(name){
  const list=repos(); if (!list.includes(name)) list.push(name);
  $('#hg-repos').value=list.join('\n'); showState(); preview();
}
async function listRepos(){
  showFormError('');
  const box=$('#hg-browser'); const button=$('#hg-list');
  setButtonLoading(button, true, 'Load repositories');
  box.innerHTML='<p class="picker-loading">Reading repositories from the repositories folder…</p>'; box.classList.remove('hidden');
  try {
    const payload=await postDiscover('/discover/hg', {});
    $('#hg-list-at').textContent='In '+payload.at;
    box.innerHTML='';
    if (!payload.items.length) { const p=document.createElement('p'); p.className='picker-empty'; p.textContent='No folder with .hg in the repositories folder.'; box.appendChild(p); }
    payload.items.forEach(item=>{
      const row=document.createElement('div'); row.className='repo-option';
      const name=document.createElement('span'); name.textContent=item.label; name.style.flex='1'; row.appendChild(name);
      const b=document.createElement('button'); b.type='button'; b.className='secondary'; b.textContent='Add'; b.onclick=()=>addRepo(item.path); row.appendChild(b);
      box.appendChild(row);
    });
  } catch (error) { box.classList.add('hidden'); showFormError(error.message); }
  finally { setButtonLoading(button, false); }
}
function cell(tr, text, mono){ const td=document.createElement('td'); td.textContent=text; if (mono) td.style.fontFamily='var(--mono)'; tr.appendChild(td); return td; }
function note(parent, text, cls){ parent.appendChild(Object.assign(document.createElement('div'), {className:'small '+(cls||''), textContent:text})); }
function pick(name, node){ if (node) picks[name]=node; else delete picks[name]; syncPicks(); persistFormSettings(readFormSettings()); preview(); }
function headName(h){ return h.branch+(h.bookmarks.length ? '  ['+h.bookmarks.join(', ')+']' : '')+(h.closed ? '  (closed)' : ''); }
function renderPreview(rows){
  const box=$('#hg-preview-box'); box.innerHTML='';
  rows.forEach(row=>{
    const card=document.createElement('div'); card.className='notice'; card.dataset.repo=row.name;
    const title=document.createElement('strong'); title.textContent=row.name; card.appendChild(title);
    if (row.error) { note(card, row.error, 'bad'); box.appendChild(card); return; }
    note(card, row.commits.toLocaleString()+' commits counted ('+row.rule+'); newest commit r'+row.pin.rev+' '+row.pin.node.slice(0,12)+', pinned again when the run starts.');
    const table=document.createElement('table');
    const head=document.createElement('tr'); ['Measure','Branch [bookmarks]','Commit','Date (UTC)','Files'].forEach(t=>{ const th=document.createElement('th'); th.textContent=t; head.appendChild(th); });
    table.appendChild(head);
    const list=row.heads.some(h=>h.measured) ? row.heads : [row.measured, ...row.heads];
    list.forEach(h=>{
      const tr=document.createElement('tr'); if (h.measured) tr.className='measured';
      const radioCell=document.createElement('td');
      const radio=document.createElement('input'); radio.type='radio'; radio.name='hg-head-'+row.name; radio.value=h.node; radio.checked=h.measured;
      radio.addEventListener('change', ()=>pick(row.name, h.node)); radioCell.appendChild(radio); tr.appendChild(radioCell);
      cell(tr, headName(h));
      cell(tr, 'r'+h.rev+' '+h.node.slice(0,12), true);
      cell(tr, (h.date||'no date').replace('T',' ').slice(0,16));
      cell(tr, h.files.toLocaleString());
      table.appendChild(tr);
    });
    card.appendChild(table);
    if (row.more_heads) note(card, row.more_heads+' more open heads are not listed.');
    const why={'head given':'the head you picked or gave','commit given':'the commit you gave','only head':'the only open head of the branch','newest head':'only the newest of the open heads: no @, main, master, trunk or default bookmark marks one','newest closed head':'the newest head of a closed branch'}[row.chosen_by] || (/^bookmark .* given$/.test(row.chosen_by) ? 'the bookmark you gave, '+row.chosen_by.slice(9,-6) : /^bookmark /.test(row.chosen_by) ? 'the open head with the bookmark '+row.chosen_by.slice(9) : row.chosen_by);
    note(card, 'Measured: r'+row.measured.rev+' '+row.measured.node.slice(0,12)+' ('+why+').', row.needs_confirm ? 'warning-text' : '');
    (row.warnings||[]).forEach(w=>note(card, w, 'warning-text'));
    const actions=document.createElement('div'); actions.className='inline-actions';
    if (row.needs_confirm) {
      const b=document.createElement('button'); b.type='button'; b.textContent='Confirm: measure this newest head'; b.className='secondary'; b.dataset.confirm=row.name;
      b.onclick=()=>pick(row.name, row.measured.node); actions.appendChild(b);
    }
    if (row.picked) {
      const b=document.createElement('button'); b.type='button'; b.textContent='Use the automatic choice'; b.className='secondary';
      b.onclick=()=>pick(row.name, ''); actions.appendChild(b);
    }
    if (actions.children.length) card.appendChild(actions);
    box.appendChild(card);
  });
}
async function preview(){
  showFormError('');
  if (!repos().length) { $('#hg-preview-box').innerHTML=''; previewRows=[]; showState(); return false; }
  const button=$('#hg-preview'); setButtonLoading(button, true, 'Show heads');
  syncPicks();
  const asked=key();
  try {
    const payload=await postDiscover('/preview/hg', {hg_repos:repos().join('\n'), hg_branch:val('hg_branch'), hg_rev:val('hg_rev'), hg_heads:val('hg_heads'), hg_picks:pickLines().join('\n')});
    previewRows=payload.rows; renderPreview(previewRows);
    previewedKey = previewRows.some(r=>r.error) ? null : asked;
    return previewedKey!==null;
  } catch (error) { previewedKey=null; previewRows=[]; $('#hg-preview-box').innerHTML=''; showFormError(error.message); return false; }
  finally { setButtonLoading(button, false); showState(); }
}
window.hgReadSettings=function(data){
  syncPicks();
  const out={};
  ['hg_repos','hg_branch','hg_rev','hg_heads','hg_picks'].forEach(n=>out[n]=data.get(n)||'');
  return out;
};
window.hgRestoreSettings=function(settings){
  ['hg_repos','hg_branch','hg_rev','hg_heads','hg_picks'].forEach(n=>{ const el=$('[name='+n+']'); if (el && settings[n]!=null) el.value=settings[n]; });
  picks={};
  (settings.hg_picks||'').split(/\n+/).filter(Boolean).forEach(line=>{ const i=line.lastIndexOf('='); if (i>0) picks[line.slice(0,i)]=line.slice(i+1); });
  showState();
};
// The start is refused until the heads of exactly these inputs were shown, and no head is measured only for being
// the newest without the user confirming it.
window.hgValidate=function(errors){
  if (!repos().length) { errors.push(['hg-repos','Load repositories and add some, or type repository folder names.']); return; }
  if (previewedKey!==key()) {
    errors.push(['hg-repos','Check which head of each repository will be measured (Show heads), then press Create output again.']);
    preview(); return;
  }
  const open=previewRows.filter(r=>r.needs_confirm).map(r=>r.name);
  if (open.length) errors.push(['hg-repos','Confirm the head measured in '+open.join(', ')+', or pick another (below).']);
};
document.addEventListener('DOMContentLoaded', ()=>{
  $('#hg-list').addEventListener('click', listRepos);
  $('#hg-preview').addEventListener('click', preview);
  ['hg_repos','hg_branch','hg_rev','hg_heads'].forEach(n=>$('[name='+n+']').addEventListener('input', showState));
});
})();
</script>"""


def live_log_path() -> Path | None:
    """The running (or last) run's full ``logs/extract.log``, readable while the run is still going."""
    with LOCK:
        run_dir_value = STATE.get("run_dir")
    if not run_dir_value:
        return None
    candidate = Path(str(run_dir_value)) / "logs" / "extract.log"
    return candidate if candidate.is_file() and is_under_archive(candidate) else None


def analysis_fields(settings: openai_loc.Settings) -> str:
    if settings.mode == "disabled":
        return '<p class="notice">Local analysis only. OpenAI is disabled in configuration.</p>'
    choice = ""
    if settings.mode == "required":
        note = "OpenAI analysis is required. " + ("A key is configured." if settings.key else "Enter a key below.")
    elif settings.key:
        note = "Leave unchecked and blank for local analysis. Entering a key overrides the configured key and enables OpenAI."
        choice = '<label><input type="checkbox" name="use_openai" value="1" autocomplete="off"> Use the configured OpenAI key for this run</label>'
    else:
        note = "Leave blank to run locally. Enter a key to use OpenAI."
    return f"""<label class="field" for="openai-key">OpenAI API key · {settings.mode} analysis</label>
    {choice}
    <input id="openai-key" name="openai_api_key" type="password" autocomplete="off" spellcheck="false" aria-describedby="openai-note">
    <p class="notice" id="openai-note">{note} OpenAI analysis sends first-party source to {html.escape(settings.model)}
    to separate data from handwritten code. API charges apply. Use only with permission to share the code.</p>"""


def page(settings: openai_loc.Settings | None = None) -> str:
    docker_notice = ""
    if is_docker_mode():
        docker_notice = '<p class="notice"><strong>Docker mode:</strong> results are written to <code>./outputs/raw-extracts</code>.</p>'
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Game Profiler</title>
<link rel="icon" href="/logo.svg" type="image/svg+xml">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=Inter:wght@400;500;600&family=Instrument+Serif:ital@0;1&display=swap" rel="stylesheet">
<style>
  /* LH2 AI Labs look: near-monochrome, hairlines, mono eyebrows, pill buttons.
     Tokens mirror lh2.ai (see ../design/lh2-dashboard-design-system.md). */
  :root{
    color-scheme:dark light;
    --bg:#000; --panel:#212121; --panel-2:#282828; --line:rgba(255,255,255,.16);
    --fg:#fff; --muted:#a1a1a1; --dim:#737373;
    --accent:#f2c14b; --accent-fg:#000; --btn:#fff; --btn-fg:#000;
    --ok:#57c98a; --warn:#f2c14b; --bad:#ff6b6b; --glow:rgba(255,255,255,.22);
    --disp:"Inter","Helvetica Neue",Arial,sans-serif;
    --serif:"Instrument Serif",Georgia,serif;
    --mono:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
    --r-card:14px; --r-panel:12px; --r-input:8px;
    --ease:cubic-bezier(.2,.7,.2,1);
    --pad:28px;
    --logo-filter:brightness(0) invert(1);
  }
  @media (prefers-color-scheme:light){
    :root{ --bg:#fff; --panel:#fff; --panel-2:#f5f5f5; --line:#e5e5e5;
           --fg:#0a0a0a; --muted:#5c5c5c; --dim:#737373;
           --accent:#8a5d00; --accent-fg:#fff; --btn:#0a0a0a; --btn-fg:#fff;
           --ok:#1a7f4b; --warn:#8a5d00; --bad:#c62828; --glow:rgba(0,0,0,.18);
           --logo-filter:brightness(0); }
  }
  *{box-sizing:border-box}
  html,body{max-width:100%;overflow-x:hidden}
  body{margin:0;background:var(--bg);color:var(--fg);
    font:15px/1.55 var(--disp);-webkit-text-size-adjust:100%;-webkit-font-smoothing:antialiased}
  header.brand{padding:18px var(--pad);border-bottom:1px solid var(--line);
    display:flex;align-items:center;gap:16px;flex-wrap:wrap;
    position:sticky;top:0;background:var(--bg);z-index:5}
  .brand-logo{height:28px;width:auto;flex-shrink:0;filter:var(--logo-filter)}
  .brand-name{font-family:var(--mono);font-size:12px;font-weight:500;letter-spacing:.16em;
    text-transform:uppercase;color:var(--fg);padding-right:16px;
    border-right:1px solid var(--line);white-space:nowrap}
  h1{font-size:20px;margin:0;font-weight:500;letter-spacing:-.01em;color:var(--fg)}
  h1 em{font-family:var(--serif);font-style:italic;font-weight:400;font-size:1.15em}
  header .sub{color:var(--muted);font-family:var(--mono);font-size:11px;
    letter-spacing:.06em;text-transform:uppercase}
  main{max-width:900px;margin:0 auto;padding:24px var(--pad) 54px;min-width:0}
  @media (max-width:900px){
    :root{--pad:16px}
    header.brand{position:static}
    .brand-name{border-right:0;padding-right:0}
    .scroll table,.csv-scroll table{min-width:560px}
    pre{font-size:12px;max-height:44vh}
  }
  @media (max-width:420px){ .scroll table,.csv-scroll table{min-width:480px} }
  @media (prefers-reduced-motion:reduce){ *{transition:none !important} }
  .lead{color:var(--muted);margin:0 0 20px}
  .req{color:var(--bad);margin-left:3px}
  input.invalid,select.invalid,textarea.invalid{border-color:var(--bad);box-shadow:0 0 0 3px color-mix(in srgb,var(--bad) 25%,transparent)}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-card);padding:22px;margin:16px 0;min-width:0}
  .card > strong:first-child,.card > span.status{font-family:var(--mono);font-size:11px;font-weight:500;letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
  .card > strong:first-child{display:block;margin:-22px -22px 16px;padding:14px 22px;border-bottom:1px solid var(--line)}
  .choices{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:10px;margin-top:12px}
  label.choice{border:1px solid var(--line);border-radius:var(--r-panel);padding:13px;display:block;cursor:pointer;background:transparent;transition:all .2s}
  label.choice:hover{border-color:var(--fg)}
  label.choice:has(input:checked){border-color:var(--accent);background:color-mix(in srgb,var(--accent) 12%,transparent)}
  .small{font-size:13px;color:var(--muted);display:block;margin-top:5px;font-weight:400}
  label.field{display:block;font-family:var(--mono);font-size:10.5px;font-weight:500;letter-spacing:.14em;text-transform:uppercase;margin:16px 0 6px;color:var(--muted)}
  label.field .small{display:inline;text-transform:none;letter-spacing:0;font-family:var(--disp)}
  input,select{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:var(--r-input);font:inherit;background:transparent;color:var(--fg);min-height:44px;transition:border-color .2s}
  input:focus,select:focus,textarea:focus{outline:0;border-color:var(--fg);box-shadow:0 0 0 3px var(--glow)}
  button:focus-visible,a:focus-visible,summary:focus-visible{outline:2px solid var(--fg);outline-offset:2px}
  input::placeholder,textarea::placeholder{color:var(--dim)}
  option{background:var(--panel);color:var(--fg)}
  input[type="checkbox"],input[type="radio"]{width:auto;min-height:0;padding:0;margin:0 7px 0 0;vertical-align:middle;accent-color:var(--btn)}
  .hidden{display:none}
  button{border:1px solid var(--btn);border-radius:100px;background:var(--btn);color:var(--btn-fg);font:inherit;font-weight:500;padding:11px 22px;min-height:46px;cursor:pointer;margin-top:18px;transition:all .2s}
  button:hover:not(:disabled){box-shadow:0 0 0 4px var(--glow)}
  button:disabled{background:transparent;border-color:var(--line);color:var(--dim);cursor:not-allowed;opacity:.6}
  .notice{color:var(--muted);font-size:14px}
  .notice code,.paths code{background:var(--panel-2);padding:1px 5px;border-radius:3px;font-family:var(--mono);font-size:11.5px}
  pre{white-space:pre-wrap;word-break:break-word;background:var(--panel);color:var(--fg);font-family:var(--mono);font-size:12.5px;border:1px solid var(--line);border-radius:var(--r-panel);padding:18px;min-height:160px;max-height:min(50vh,520px);overflow:auto}
  .status{font-weight:500}
  .good{color:var(--ok)}
  .bad{color:var(--bad)}
  .pill{display:inline-block;padding:2px 10px;border-radius:100px;font-family:var(--mono);font-size:10.5px;letter-spacing:.08em;text-transform:uppercase;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
  .pill.ok{color:var(--ok);border-color:var(--ok)}
  .pill.bad{color:var(--bad);border-color:var(--bad)}
  .pill.warn{color:var(--warn);border-color:var(--warn)}
  .banner{background:var(--panel-2);border:1px solid var(--warn);border-radius:var(--r-panel);padding:12px 16px;font-size:13.5px}
  .warning{color:var(--bad);font-weight:600;font-size:14px;margin-top:10px}
  .scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
  .csv-scroll{max-height:560px;overflow:auto;-webkit-overflow-scrolling:touch;margin-top:12px;border:1px solid var(--line);border-radius:var(--r-panel);background:var(--panel)}
  table{width:100%;border-collapse:collapse;font-size:13.5px}
  th,td{text-align:left;padding:12px 18px;border-bottom:1px solid var(--line);vertical-align:middle}
  th{color:var(--muted);font-family:var(--mono);font-weight:500;font-size:10.5px;text-transform:uppercase;letter-spacing:.14em;white-space:nowrap}
  tbody tr:hover{background:var(--panel-2)}
  tr:last-child td{border-bottom:0}
  .csv-scroll table{margin:0 !important;min-width:max-content;color:var(--fg);font-size:13px}
  .csv-scroll th{position:sticky;top:0;background:var(--panel-2)}
  .csv-scroll td,.csv-scroll th{border-color:var(--line) !important}
  .actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:12px}
  .actions button{margin-top:0}
  button.secondary,a.button-link{background:transparent;color:var(--fg);border:1px solid var(--line);border-radius:100px;padding:7px 14px;font:inherit;font-size:13px;font-weight:400;min-height:34px;cursor:pointer;white-space:nowrap;text-decoration:none;display:inline-flex;align-items:center;gap:6px;transition:all .2s}
  button.secondary:hover:not(:disabled),a.button-link:hover{border-color:var(--fg);box-shadow:none}
  a.button-link.disabled{pointer-events:none;opacity:.4}
  .paths{font-size:13px;color:var(--muted);margin-top:10px;line-height:1.5}
  .paths code{font-size:12px;word-break:break-all}
  .form-error{color:var(--bad);font-weight:500;font-size:14px;margin-top:10px}
  .run-meta{font-family:var(--mono);font-size:12px;color:var(--muted);margin-top:6px}
  .progress-wrap{margin-top:12px;height:6px;background:var(--panel-2);border-radius:100px;overflow:hidden}
  #progress-bar{height:100%;width:0%;background:var(--ok);transition:width 1.1s var(--ease)}
  #progress-label{font-family:var(--mono);font-size:12px;color:var(--muted);margin-top:6px}
  textarea{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:var(--r-input);font:inherit;font-family:var(--mono);font-size:13px;background:transparent;color:var(--fg);min-height:104px;resize:vertical;transition:border-color .2s}
  .inline-actions{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:8px 0 12px}
  .inline-actions button{margin-top:0}
  .repo-picker{max-height:240px;overflow:auto;border:1px solid var(--line);border-radius:var(--r-panel);padding:10px;background:transparent}
  .repo-option{display:flex;align-items:flex-start;gap:8px;padding:6px 4px;font-size:14px;font-family:var(--mono)}
  .repo-option input{margin-top:3px}
  .repo-option.hidden{display:none}
  .picker-empty{color:var(--muted);font-size:14px;padding:8px 4px}
  .picker-loading{color:var(--accent);font-size:14px;padding:8px 4px;font-weight:500}
  button.is-loading{opacity:.8;cursor:wait}
  a{color:var(--fg);text-underline-offset:3px}
  #toast-tray{position:fixed;top:16px;right:16px;display:flex;flex-direction:column;gap:10px;z-index:9999;max-width:360px}
  .toast{background:var(--panel-2);border:1px solid var(--line);border-left-width:4px;border-radius:var(--r-panel);padding:11px 14px;color:var(--fg);font-size:13.5px;line-height:1.45;opacity:0;transform:translateX(12px);transition:opacity .18s ease,transform .18s ease;cursor:pointer}
  .toast.show{opacity:1;transform:none}
  .toast.error{border-left-color:var(--bad)}
  .toast.info{border-left-color:var(--accent)}
  .toast.success{border-left-color:var(--ok)}
  .toast .tt{font-weight:600;margin-bottom:2px}
  .token-feedback{font-size:13px;margin-top:5px;min-height:18px}
  .success-text{color:var(--ok);font-weight:500}
  .warning-text{color:var(--warn);font-weight:500}
  .info-text{color:var(--muted);font-style:italic}
  [hidden]{display:none!important}
  #p4-browser .repo-option,#hg-browser .repo-option{align-items:center;gap:8px}
  #p4-browser button,#hg-browser button{margin-top:0}
  #p4-preview-box input{min-height:36px}
  #hg-preview-box table{margin-top:8px}
  #hg-preview-box td,#hg-preview-box th{vertical-align:top}
  #hg-preview-box .measured td{font-weight:600}
</style></head><body><div id="toast-tray"></div>
<header class="brand">
  <img src="/logo.svg" alt="LH2 AI Labs" class="brand-logo">
  <span class="brand-name">LH2 AI Labs</span>
  <h1>Game <em>Profiler</em></h1>
  <span class="sub">metadata archive &middot; local by default</span>
</header>
<main>
<p class="lead">Counts total, handwritten, data, third-party and generated lines, commits, contributors and the development period of a game project, and looks for signs of AI-written code with fixed rules. Local analysis is the default. The archive contains commit metadata and reports, with source files excluded.</p>
__DOCKER_NOTICE__
<form id="extract-form" method="post" action="/start">
<input type="hidden" name="csrf_token" value="__CSRF_TOKEN__">
<div class="card"><strong>Where is the game project?</strong>
<div class="choices">
  <label class="choice"><input type="radio" name="mode" value="plastic"> <strong>Plastic SCM (server)</strong><span class="small">Repositories on a Plastic SCM / Unity Version Control server. Read-only; needs <code>cm</code> on the machine running this UI (the Docker image has it on Intel/AMD computers).</span></label>
  <label class="choice"><input type="radio" name="mode" value="svn" checked> <strong>Subversion (URL)</strong><span class="small">Repository URLs (http, https, svn, svn+ssh, file). Read-only; needs <code>svn</code> on the machine running this UI.</span></label>__P4_CHOICE____HG_CHOICE__
</div></div>
<div class="card">
  <div id="svn-fields">
    <label class="field">Repository URL<span class="req">*</span></label><input name="svn_url" id="svn-url" placeholder="https://svn.example.com/repos/project" autocomplete="off" spellcheck="false">
    <label class="field">User <span class="small">(leave empty for anonymous, or when your own svn config holds the login)</span></label><input name="svn_user" id="svn-user" autocomplete="off" spellcheck="false">
    <label class="field">Password <span class="small">(held in memory for this run only; given to svn on stdin)</span></label><input name="svn_password" type="password" autocomplete="off" spellcheck="false">
    <label class="field">Where do the files come from?</label>
    <select name="svn_tree_source" id="svn-tree-source"><option value="export">Export the head revision from the repository</option><option value="local">Use working copies I already have on this computer</option></select>
    <p id="svn-local-note" class="notice hidden"><strong>Working copies:</strong> put updated working copies in the folder (default <code>./svn-workingcopies</code>, or <code>DEFAULT_SVN_WORKINGCOPIES_DIR</code>), one per URL named after its path with <code>/</code> as <code>-</code> (<code>https://host/svn/repo/trunk</code> is <code>svn-repo-trunk</code>). Nothing is exported or deleted; a URL with no folder fails. The run warns when the copy is behind the URL or has local modifications.</p>
    <div class="inline-actions"><button type="button" id="load-svn-paths" class="secondary">Load folders</button></div>
    <p class="notice"><strong>Subversion:</strong> each URL becomes one row. Load folders lists the sub-folders of the URL to pick from; with none picked the URL itself is profiled. Code is measured on that branch (trunk, when you give a project root), history on all branches of the project. For an untrusted HTTPS certificate verify the server, then start the UI with <code>SVN_TRUST_SERVER_CERT=1</code>.</p>
  </div>
  <div id="plastic-fields" class="hidden">
    <label class="field">Server<span class="req">*</span></label><input name="plastic_server" id="plastic-server" placeholder="plastic.example.com:8087  or  myorg@cloud" autocomplete="off" spellcheck="false">
    <label class="field">User <span class="small">(only when you enter a password; otherwise your own configured <code>cm</code> client is used)</span></label><input name="plastic_user" id="plastic-user" autocomplete="off" spellcheck="false">
    <label class="field">Password <span class="small">(held in memory for this run only)</span></label><input name="plastic_password" type="password" autocomplete="off" spellcheck="false">
    <label class="field">Where do the files come from?</label>
    <select name="plastic_tree_source" id="plastic-tree-source"><option value="download">Download the main branch head from the server</option><option value="local">Use workspaces I already have on this computer</option></select>
    <p id="plastic-local-note" class="notice hidden"><strong>Local workspaces:</strong> put the updated workspaces in the workspaces folder (default <code>./plastic-workspaces</code>, or <code>DEFAULT_PLASTIC_WORKSPACES_DIR</code>), one folder per repository named after it. Nothing is downloaded or deleted; a repository with no folder fails. The folder is not compared with the server, so update it to the latest changeset first.</p>
    <div class="inline-actions"><button type="button" id="load-plastic-repos" class="secondary">Load repositories</button></div>
    <p class="notice"><strong>Plastic SCM:</strong> each repository becomes one row. Code is measured on the main branch, history on every branch. The password is never written to disk, logs or the archive, but <code>cm configure</code> briefly shows it on a local command line.</p>
  </div>__P4_FIELDS____HG_FIELDS__
  <div id="manual-repos-wrap">
    <label class="field" id="manual-repos-label">Manual repository list</label>
    <textarea name="manual_repos" id="manual-repos" ></textarea>
    <p class="notice" id="manual-repos-help"></p>
  </div>
  <div id="repo-picker-wrap" class="hidden">
    <label class="field" id="repo-selection-label">Repositories to include</label>
    <div class="inline-actions"><input type="search" id="repo-search" placeholder="Search repositories (space = all words)" autocomplete="off" spellcheck="false" style="flex:1;min-width:180px"><button type="button" id="search-repos" class="secondary">Search</button><button type="button" id="reset-repo-search" class="secondary">Show all</button></div>
    <div class="inline-actions"><button type="button" id="select-all-repos" class="secondary">Select all</button><button type="button" id="clear-repos" class="secondary">Clear</button><span class="small" id="repo-search-count"></span></div>
    <div id="repo-picker" class="repo-picker"><p class="picker-empty">Load repositories to choose which ones to include.</p></div>
    <p class="notice" id="repo-selection-help"></p>
  </div>
  __ANALYSIS_FIELDS__
  <label class="field">Parallel workers</label><input name="workers" type="number" value="__WORKERS__" min="1" max="20">
  <div id="resume-card" style="margin-top:18px">
    <label class="field">Resume previous run</label>
    <select name="resume_run_dir" id="resume-run-dir"><option value="">Start a new run</option></select>
    <div class="inline-actions"><button type="button" id="refresh-resumable" class="secondary">Refresh resumable runs</button></div>
    <p class="notice">Interrupted runs save progress after every repository. Pick a run above to continue from where it left off. Repos that fail on a timeout or network error are retried automatically at the end of every run.</p>
  </div>
  <button id="start">Create output</button>
  <p id="form-error" class="form-error hidden"></p>
  <p class="notice">The browser interface only listens on this computer. Keep this page open while the analysis runs. You can download a partial summary or archive zip while a run is in progress. If something fails, use <strong>Download support logs</strong> and send that zip (it does not include passwords).</p>
</div></form>
<div class="card"><span id="status" class="status">Ready</span><p id="run-meta" class="run-meta hidden"></p><div id="progress-wrap" class="progress-wrap hidden"><div id="progress-bar"></div></div><p id="progress-label" class="progress-label hidden"></p><p id="activity" class="notice hidden" style="white-space:pre-line"></p><pre id="log">No analysis has started.</pre>
<div class="actions" style="margin-top:12px">
  <a id="download-partial-summary" class="button-link secondary disabled" href="#">Download partial summary</a>
  <a id="download-partial-zip" class="button-link secondary disabled" href="#">Download partial archive zip</a>
  <a id="download-live-log" class="button-link secondary disabled" href="#">Download live log</a>
  <a id="download-support-logs" class="button-link secondary disabled" href="#">Download support logs</a>
</div>
<p class="notice"><strong>Download live log</strong> saves the full log of the current run as it is right now, while it is still running. <strong>Download support logs</strong> bundles it with the UI log for sending to support. Support logs are written under <code>outputs/raw-extracts/support-logs/</code> and each run’s <code>logs/</code> folder.</p>
</div>
<div id="results" class="card hidden"><strong>Results</strong>
<div class="actions">
  <a id="download-summary" class="button-link secondary" href="#">Download summary</a>
  <a id="download-zip" class="button-link secondary" href="#">Download archive zip</a>
</div>
<p id="artifact-paths" class="paths hidden"></p>
<div class="csv-scroll"><div id="csv-preview" class="notice">Loading summary…</div></div></div>
__P4_SCRIPT__
__HG_SCRIPT__
<script>
const FORM_STORAGE_KEY='game-ui-form-v1';
const forms = {plastic:document.querySelector('#plastic-fields'), svn:document.querySelector('#svn-fields'), p4:document.querySelector('#p4-fields'), hg:document.querySelector('#hg-fields')};
let savedRepoChecks=new Set();
function updateRepoPickerCopy(){
  const svn=document.querySelector('input[name=mode]:checked').value==='svn';
  const text=(id,value)=>{ document.querySelector(id).textContent=value; };
  document.querySelector('#manual-repos').placeholder = svn ? 'https://host/svn/project/trunk' : 'repository-one\\nrepository-two';
  text('#repo-selection-label', svn ? 'Folders to include' : 'Repositories to include');
  text('#repo-selection-help', svn ? 'Select folders to profile, or type full URLs above. With nothing selected the repository URL itself is profiled.' : 'Select the repositories to profile, or type their names above. Nothing is profiled until at least one is chosen.');
  text('#manual-repos-label', svn ? 'Repository URLs' : 'Repository names');
  text('#manual-repos-help', svn ? 'Optional. One full URL per line, e.g. https://host/svn/project/trunk.' : 'One repository name per line, as listed on the server.');
}
function choosePlasticSource(){ const el=document.querySelector('#plastic-tree-source'); const note=document.querySelector('#plastic-local-note'); if (el && note) note.classList.toggle('hidden', el.value!=='local'); }
function chooseSvnSource(){ const el=document.querySelector('#svn-tree-source'); const note=document.querySelector('#svn-local-note'); if (el && note) note.classList.toggle('hidden', el.value!=='local'); }
function choose(){ choosePlasticSource(); chooseSvnSource(); const mode=document.querySelector('input[name=mode]:checked').value; Object.entries(forms).forEach(([k,e])=>e.classList.toggle('hidden', k!==mode)); document.querySelector('#manual-repos-wrap').classList.toggle('hidden', mode==='p4' || mode==='hg'); updateRepoPickerCopy(); }
function changeMode(){ savedRepoChecks=new Set(); document.querySelector('#repo-picker').innerHTML=''; document.querySelector('#repo-picker-wrap').classList.add('hidden'); choose(); }
function getSelectedRepos(){ return [...document.querySelectorAll('input[name="selected_repos"]:checked')].map(el=>el.value); }
function getManualRepos(){
  const el=document.querySelector('#manual-repos');
  if (!el) return [];
  return el.value.split(/\\n+/).map(s=>s.trim()).filter(Boolean);
}
function rememberRepoChecks(){ savedRepoChecks=new Set(getSelectedRepos()); }
function setButtonLoading(button, loading, idleText){
  if (!button) return;
  if (!button.dataset.idleText) button.dataset.idleText=idleText||button.textContent;
  button.disabled=loading;
  button.textContent=loading ? 'Loading…' : button.dataset.idleText;
  button.classList.toggle('is-loading', loading);
}
function setRepoPickerControlsEnabled(enabled){
  document.querySelector('#select-all-repos').disabled=!enabled;
  document.querySelector('#clear-repos').disabled=!enabled;
  document.querySelector('#search-repos').disabled=!enabled;
  document.querySelector('#reset-repo-search').disabled=!enabled;
  document.querySelector('#repo-search').disabled=!enabled;
}
function applyRepoSearch(){
  const terms=document.querySelector('#repo-search').value.toLowerCase().split(' ').filter(Boolean);
  const opts=[...document.querySelectorAll('#repo-picker .repo-option')];
  let shown=0;
  opts.forEach(o=>{
    const t=o.textContent.toLowerCase();
    const hit=terms.every(w=>t.includes(w));
    o.classList.toggle('hidden', !hit);
    if (hit) shown++;
  });
  const count=document.querySelector('#repo-search-count');
  count.textContent=opts.length ? (terms.length ? shown+' of '+opts.length+' shown' : '') : '';
  const picker=document.querySelector('#repo-picker');
  let none=picker.querySelector('.picker-nomatch');
  if (opts.length && !shown) {
    if (!none) { none=document.createElement('p'); none.className='picker-empty picker-nomatch'; none.textContent='No repositories match this search.'; picker.appendChild(none); }
  } else if (none) none.remove();
}
function visibleRepoBoxes(){ return [...document.querySelectorAll('#repo-picker .repo-option:not(.hidden) input[name="selected_repos"]')]; }
function showRepoPickerLoading(message){
  const wrap=document.querySelector('#repo-picker-wrap');
  const picker=document.querySelector('#repo-picker');
  picker.innerHTML='<p class="picker-loading">'+(message||'Loading repositories…')+'</p>';
  wrap.classList.remove('hidden');
  setRepoPickerControlsEnabled(false);
}
function renderRepoPicker(items, emptyMessage){
  const wrap=document.querySelector('#repo-picker-wrap');
  const picker=document.querySelector('#repo-picker');
  setRepoPickerControlsEnabled(true);
  if (!items.length) {
    picker.innerHTML='<p class="picker-empty">'+(emptyMessage||'No repositories found.')+'</p>';
    wrap.classList.remove('hidden');
    return;
  }
  picker.innerHTML='';
  items.forEach(item=>{
    const label=document.createElement('label');
    label.className='repo-option';
    const box=document.createElement('input');
    box.type='checkbox';
    box.name='selected_repos';
    box.value=item.id;
    if (savedRepoChecks.has(item.id)) box.checked=true;
    const text=document.createElement('span');
    text.textContent=item.archived ? item.name+' (archived)' : item.name;
    label.appendChild(box); label.appendChild(text); picker.appendChild(label);
  });
  document.querySelector('#repo-search').value='';
  applyRepoSearch();
  wrap.classList.remove('hidden');
}
async function postDiscover(path, extra){
  const body=new URLSearchParams({csrf_token:'__CSRF_TOKEN__', ...extra});
  const response=await fetch(path, {method:'POST', headers:{'Content-Type':'application/x-www-form-urlencoded'}, body});
  const payload=await response.json().catch(async()=>({error:await response.text()}));
  if (!response.ok) throw new Error(payload.error||'Discovery failed.');
  return payload;
}
async function loadSvnPaths(){
  showFormError('');
  const button=document.querySelector('#load-svn-paths');
  setButtonLoading(button, true, 'Load folders');
  showRepoPickerLoading('Reading folders from the repository…');
  try {
    const val=n=>(document.querySelector('[name='+n+']')?.value||'').trim();
    const payload=await postDiscover('/discover/svn', {svn_url:val('svn_url'), svn_user:val('svn_user'), svn_password:val('svn_password')});
    rememberRepoChecks();
    renderRepoPicker(payload.items, 'No sub-folders under this URL; it will be profiled as it is.');
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    showFormError(error.message);
  } finally {
    setButtonLoading(button, false);
  }
}
async function loadPlasticRepos(){
  showFormError('');
  const button=document.querySelector('#load-plastic-repos');
  setButtonLoading(button, true, 'Load repositories');
  showRepoPickerLoading('Reading repositories from the Plastic server…');
  try {
    const val=n=>(document.querySelector('[name='+n+']')?.value||'').trim();
    const payload=await postDiscover('/discover/plastic', {plastic_server:val('plastic_server'), plastic_user:val('plastic_user'), plastic_password:val('plastic_password')});
    rememberRepoChecks();
    renderRepoPicker(payload.items, 'No repositories visible to this user.');
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    showFormError(error.message);
  } finally {
    setButtonLoading(button, false);
  }
}
function clearInvalid(){ document.querySelectorAll('.invalid').forEach(el=>el.classList.remove('invalid')); }
function markInvalid(name){ const el=document.querySelector('[name="'+name+'"],#'+name); if (el) el.classList.add('invalid'); }
function validateForm(){
  clearInvalid();
  const data=readFormSettings();
  const errors=[];
  const isResume=!!(data.resume_run_dir||'').trim();
  if (data.mode==='svn' && !isResume) {
    if (!data.svn_url.trim() && !getManualRepos().length) errors.push(['svn-url','Enter the repository URL.']);
  }
  if (data.mode==='plastic' && !isResume) {
    if (!data.plastic_server.trim()) errors.push(['plastic-server','Enter the Plastic server (host:port or org@cloud).']);
    if (!getSelectedRepos().length && !getManualRepos().length) errors.push(['manual-repos','Load repositories and select some, or type repository names.']);
  }
  if (data.mode==='p4' && !isResume && window.p4Validate) p4Validate(errors);
  if (data.mode==='hg' && !isResume && window.hgValidate) hgValidate(errors);
  if (!errors.length) return true;
  showFormError(errors[0][1]);
  errors.forEach(([name])=>markInvalid(name));
  document.querySelector('[name="'+errors[0][0]+'"],#'+errors[0][0])?.scrollIntoView({behavior:'smooth', block:'center'});
  return false;
}
function readFormSettings(){
  const form=document.querySelector('#extract-form');
  const data=new FormData(form);
  return {
    mode:data.get('mode')||'svn',
    svn_url:data.get('svn_url')||'',
    svn_user:data.get('svn_user')||'',
    svn_tree_source:data.get('svn_tree_source')||'export',
    plastic_server:data.get('plastic_server')||'',
    plastic_user:data.get('plastic_user')||'',
    plastic_tree_source:data.get('plastic_tree_source')||'download',
    workers:data.get('workers')||'__WORKERS__',
    resume_run_dir:data.get('resume_run_dir')||'',
    selected_repos:getSelectedRepos().join('\\n'),
    manual_repos:getManualRepos().join('\\n'),
    ...(window.p4ReadSettings ? p4ReadSettings(data) : {}),
    ...(window.hgReadSettings ? hgReadSettings(data) : {}),
  };
}
function restoreFormSettings(settings){
  if (!settings) return;
  const modeInput=document.querySelector('input[name=mode][value="'+(settings.mode||'svn')+'"]');
  if (modeInput) modeInput.checked=true;
  const setValue=(name,value)=>{ const el=document.querySelector('[name="'+name+'"]'); if (el && value!=null) el.value=value; };
  setValue('svn_url', settings.svn_url||'');
  setValue('svn_user', settings.svn_user||'');
  setValue('svn_tree_source', settings.svn_tree_source||'export');
  setValue('plastic_server', settings.plastic_server||'');
  setValue('plastic_user', settings.plastic_user||'');
  setValue('plastic_tree_source', settings.plastic_tree_source||'download');
  if (!__WORKERS_CONFIGURED__) setValue('workers', settings.workers||'__WORKERS__');
  setValue('manual_repos', settings.manual_repos||'');
  savedRepoChecks=new Set((settings.selected_repos||'').split(/\\n+/).filter(Boolean));
  if (window.p4RestoreSettings) p4RestoreSettings(settings);
  if (window.hgRestoreSettings) hgRestoreSettings(settings);
  choose();
  if (settings.resume_run_dir) {
    const resumeSelect=document.querySelector('#resume-run-dir');
    if (resumeSelect && ![...resumeSelect.options].some(o=>o.value===settings.resume_run_dir)) {
      const opt=document.createElement('option');
      opt.value=settings.resume_run_dir;
      opt.textContent=settings.resume_run_dir.split('/').pop()+' (saved)';
      resumeSelect.appendChild(opt);
    }
    setValue('resume_run_dir', settings.resume_run_dir);
  }
}
async function loadResumableRuns(){
  const select=document.querySelector('#resume-run-dir');
  if (!select) return;
  const current=select.value;
  try {
    const payload=await fetch('/resumable').then(r=>r.json());
    const runs=payload.runs||[];
    select.innerHTML='<option value="">Start a new run</option>';
    runs.forEach(run=>{
      const opt=document.createElement('option');
      opt.value=run.run_dir;
      opt.textContent=run.name+' · '+(run.data_analysis||'local')+' · ok '+run.ok+' · failed '+run.failed+' · pending '+run.pending;
      select.appendChild(opt);
    });
    if (current && [...select.options].some(o=>o.value===current)) select.value=current;
  } catch (_) {}
}
function persistFormSettings(settings){ try { localStorage.setItem(FORM_STORAGE_KEY, JSON.stringify(settings)); } catch (_) {} }
function loadStoredFormSettings(){ try { const raw=localStorage.getItem(FORM_STORAGE_KEY); return raw ? JSON.parse(raw) : null; } catch (_) { return null; } }
function showFormError(message){ const el=document.querySelector('#form-error'); if (!message) { el.textContent=''; el.classList.add('hidden'); return; } el.textContent=message; el.classList.remove('hidden'); }
function toast(message, type, title){
  const tray=document.querySelector('#toast-tray'); if(!tray) return;
  const el=document.createElement('div'); el.className='toast '+(type||'info');
  if(title){ const t=document.createElement('div'); t.className='tt'; t.textContent=title; el.appendChild(t); }
  const b=document.createElement('div'); b.textContent=message||''; el.appendChild(b);
  tray.appendChild(el);
  requestAnimationFrame(()=>el.classList.add('show'));
  const kill=()=>{ el.classList.remove('show'); setTimeout(()=>el.remove(),200); };
  el.addEventListener('click', kill);
  setTimeout(kill, type==='error' ? 7000 : 4500);
}
document.querySelectorAll('input[name=mode]').forEach(e=>e.addEventListener('change',changeMode));
document.querySelector('#load-plastic-repos').addEventListener('click', loadPlasticRepos);
document.querySelector('#load-svn-paths').addEventListener('click', loadSvnPaths);
document.querySelector('#svn-tree-source').addEventListener('change', chooseSvnSource);
document.querySelector('#plastic-tree-source').addEventListener('change', choosePlasticSource);
document.querySelector('#select-all-repos').addEventListener('click', ()=>visibleRepoBoxes().forEach(el=>el.checked=true));
document.querySelector('#clear-repos').addEventListener('click', ()=>visibleRepoBoxes().forEach(el=>el.checked=false));
document.querySelector('#search-repos').addEventListener('click', applyRepoSearch);
document.querySelector('#repo-search').addEventListener('input', applyRepoSearch);
document.querySelector('#repo-search').addEventListener('keydown', e=>{ if (e.key==='Enter') { e.preventDefault(); applyRepoSearch(); } });
document.querySelector('#reset-repo-search').addEventListener('click', ()=>{ document.querySelector('#repo-search').value=''; applyRepoSearch(); });
document.querySelector('#refresh-resumable').addEventListener('click', loadResumableRuns);
document.querySelector('#extract-form').addEventListener('input', ()=>{ persistFormSettings(readFormSettings()); clearInvalid(); });
document.querySelector('#extract-form').addEventListener('change', ()=>persistFormSettings(readFormSettings()));
document.querySelector('#extract-form').addEventListener('submit', async (event)=>{
  event.preventDefault();
  showFormError('');
  if (!validateForm()) return;
  // Client-side double-submit guard: block a second request while one is in
  // flight (complements the server's atomic run-slot claim).
  if (window.startInFlight) return;
  window.startInFlight=true;
  const startBtn=document.querySelector('#start'); if (startBtn) startBtn.disabled=true;
  const form=event.target;
  const body=new URLSearchParams(new FormData(form));
  try {
    const response=await fetch('/start', {method:'POST', headers:{'Content-Type':'application/x-www-form-urlencoded'}, body});
    const text=await response.text();
    if (!response.ok) { showFormError(text || 'Unable to start analysis.'); toast(text || 'Unable to start analysis.', 'error', 'Could not start'); if (startBtn) startBtn.disabled=false; return; }
    if (form.elements.openai_api_key) form.elements.openai_api_key.value='';
    if (form.elements.use_openai) form.elements.use_openai.checked=false;
    persistFormSettings(readFormSettings());
    window.loadedSummary=false;
  } catch (err) {
    showFormError('Unable to start analysis.'); toast(String(err&&err.message||err), 'error', 'Could not start');
    if (startBtn) startBtn.disabled=false;
  } finally {
    window.startInFlight=false;
  }
});
async function refresh(){
  const data=await fetch('/status').then(r=>r.json());
  if (data.form_settings && !window.formRestoredFromServer) {
    restoreFormSettings(data.form_settings);
    persistFormSettings(data.form_settings);
    window.formRestoredFromServer=true;
  }
  let label;
  const isDone = !data.running && (data.phase==='completed' || data.phase==='failed' || data.returncode===0 || data.returncode===2);
  if (data.running) {
    label='Analysis running…';
  } else if (isDone && data.repos_ok!=null) {
    const ok=data.repos_ok, failed=data.repos_failed||0;
    const s = ok===1 ? '' : 's';
    label = failed>0
      ? ('Completed — '+ok+' successful run'+s+', '+failed+' failed')
      : ('Completed — '+ok+' successful run'+s);
  } else if (data.phase==='completed' || data.returncode===0 || data.returncode===2) {
    label='Completed';
  } else if (data.returncode===null && data.phase!=='failed') {
    label='Ready';
  } else {
    label='Finished with errors';
  }
  let statusClass;
  if (data.running || (data.returncode===null && data.phase!=='failed')) {
    statusClass='';  // running or idle
  } else {
    const ok=data.repos_ok||0, failed=data.repos_failed||0;
    const totalFailure = data.phase==='failed'
      || (data.returncode!=null && data.returncode!==0 && data.returncode!==2)
      || (ok===0 && failed>0);
    statusClass = totalFailure || failed>0 ? 'bad' : 'good';
  }
  const status=document.querySelector('#status'); status.textContent=label; status.className='status '+statusClass;
  const meta=document.querySelector('#run-meta');
  const metaParts=[];
  if (data.started_at) metaParts.push('Started: '+new Date(data.started_at).toLocaleString());
  if (data.finished_at) metaParts.push('Finished: '+new Date(data.finished_at).toLocaleString());
  if (data.repos_ok!=null) metaParts.push('Repos OK: '+data.repos_ok);
  if (data.repos_failed!=null && data.repos_failed>0) metaParts.push('Repos failed: '+data.repos_failed);
  if (metaParts.length) { meta.textContent=metaParts.join(' · '); meta.classList.remove('hidden'); }
  else { meta.textContent=''; meta.classList.add('hidden'); }
  const progress=data.progress||{};
  const progressWrap=document.querySelector('#progress-wrap');
  const progressBar=document.querySelector('#progress-bar');
  const progressLabel=document.querySelector('#progress-label');
  const errored=data.phase==='failed' || progress.failed>0 || data.repos_failed>0 || (data.returncode!=null && data.returncode!==0);
  const showProgress=data.running || data.phase==='completed' || errored;
  progressBar.style.backgroundColor=errored ? 'var(--bad)' : 'var(--ok)';
  progressWrap.classList.toggle('hidden', !showProgress);
  progressLabel.classList.toggle('hidden', !showProgress);
  if (showProgress) {
    progressBar.style.width=(!data.running && errored ? 100 : Math.max(data.running ? 2 : 0, progress.percent||0))+'%';
    const current=progress.current ? ' · last finished: '+progress.current : '';
    const classes=progress.error_classes && Object.keys(progress.error_classes).length
      ? ' · errors: '+Object.entries(progress.error_classes).map(([k,v])=>k+'='+v).join(', ')
      : '';
    progressLabel.textContent=progress.total ? (progress.done||0)+' / '+progress.total+' repositories'+current+classes
      : (errored ? 'Analysis stopped. See the error below.' : 'Preparing analysis…');
  }
  const activity=document.querySelector('#activity');
  activity.classList.toggle('hidden', !data.running);
  if (data.running) {
    const span=s=>s>=60 ? Math.floor(s/60)+' min '+(s%60)+' s' : s+' s';
    const ran=data.started_at ? Math.max(0, Math.floor((Date.now()-new Date(data.started_at))/1000)) : 0;
    const steps=progress.steps||[];
    activity.textContent=['Running for '+span(ran)+' · last update '+span(data.quiet_seconds||0)+' ago',
      ...steps.map(s=>(steps.length>1 ? s.project+' · ' : '')+s.text)].join('\\n');
  }
  const logBox=document.querySelector('#log');
  const visibleLog=(data.log||[]).filter(line=>!line.startsWith('{"run_dir":') && !line.startsWith('JOB_DIR='));
  const logText=visibleLog.join('\\n') || 'No analysis has started.';
  if (logBox.textContent!==logText) {
    const follow=logBox.scrollHeight-logBox.scrollTop-logBox.clientHeight<40;  // stay put when the reader scrolled up
    logBox.textContent=logText;
    if (follow) logBox.scrollTop=logBox.scrollHeight;
  }
  document.querySelector('#start').disabled=data.running;
  showFormError(data.last_error||'');
  const token='csrf_token=__CSRF_TOKEN__';
  const supportEnabled=data.phase==='failed' || data.phase==='completed' || !!(data.log&&data.log.length);
  const supportLink=document.querySelector('#download-support-logs');
  if (supportLink) {
    if (supportEnabled) {
      supportLink.href='/download/support-logs?'+token;
      supportLink.classList.remove('disabled');
    } else {
      supportLink.href='#';
      supportLink.classList.add('disabled');
    }
  }
  const liveLink=document.querySelector('#download-live-log');
  if (liveLink) {
    if (data.run_dir) {
      liveLink.href='/download/live-log?'+token;
      liveLink.classList.remove('disabled');
    } else {
      liveLink.href='#';
      liveLink.classList.add('disabled');
    }
  }
  const canDownloadPartial=!!(data.summary_path || data.run_dir);
  const partialSummary=document.querySelector('#download-partial-summary');
  if (partialSummary) {
    if (canDownloadPartial) {
      partialSummary.href='/download/summary?'+token;
      partialSummary.classList.remove('disabled');
    } else {
      partialSummary.href='#';
      partialSummary.classList.add('disabled');
    }
  }
  const partialZip=document.querySelector('#download-partial-zip');
  if (partialZip) {
    if (canDownloadPartial) {
      partialZip.href='/download/zip?'+token;
      partialZip.classList.remove('disabled');
    } else {
      partialZip.href='#';
      partialZip.classList.add('disabled');
    }
  }
  const results=document.querySelector('#results');
  const showCompleted=data.phase==='completed' && data.summary_path;
  const showFailed=data.phase==='failed';
  const showPartial=data.running && !!data.summary_path;
  results.classList.toggle('hidden', !(showCompleted || showFailed || showPartial));
  const paths=document.querySelector('#artifact-paths');
  if (showCompleted || showPartial) {
    const parts=[];
    if (showPartial) parts.push('<strong>Partial results available</strong> — summary and archive update after each repository.');
    if (data.xlsx_path) parts.push('<strong>Summary (Excel):</strong> <code>'+data.xlsx_path+'</code>');
    else if (data.summary_path) parts.push('<strong>Summary (CSV):</strong> <code>'+data.summary_path+'</code>');
    if (data.zip_path) parts.push('<strong>Archive zip:</strong> <code>'+data.zip_path+'</code>');
    if (data.run_dir) parts.push('<strong>Run folder:</strong> <code>'+data.run_dir+'</code>');
    if (data.host_output_hint) parts.push('<strong>Host folder:</strong> <code>'+data.host_output_hint+'</code>');
    if (data.repos_failed>0) parts.push('Some repositories failed even after the automatic retry (not found, no permission, or still timing out). See <strong>failures.json</strong> in the support logs.');
    paths.innerHTML=parts.join('<br>');
    paths.classList.toggle('hidden', parts.length===0);
    const summaryLink=document.querySelector('#download-summary');
    const zipLink=document.querySelector('#download-zip');
    summaryLink.href='/download/summary?'+token;
    summaryLink.classList.remove('disabled');
    zipLink.href='/download/zip?'+token;
    zipLink.classList.remove('disabled');
  } else if (data.phase==='failed') {
    paths.innerHTML='<strong>Run failed.</strong> Download support logs and send that zip for help.' + (data.run_dir ? '<br><strong>Run folder:</strong> <code>'+data.run_dir+'</code><br>You can resume from this folder after fixing the issue.' : '');
    paths.classList.remove('hidden');
    const summaryLink=document.querySelector('#download-summary');
    const zipLink=document.querySelector('#download-zip');
    if (data.summary_path || data.run_dir) {
      summaryLink.href='/download/summary?'+token;
      summaryLink.classList.remove('disabled');
      zipLink.href='/download/zip?'+token;
      zipLink.classList.remove('disabled');
    }
  } else {
    paths.classList.add('hidden');
  }
  if (data.summary_path && data.phase==='completed' && window.loadedSummaryFor!==data.summary_path) {
    window.loadedSummaryFor=data.summary_path;
    const csv=await fetch('/summary').then(r=>r.json());
    const table=document.createElement('table');
    table.style.cssText='border-collapse:collapse;width:100%;font-size:12px;margin-top:12px';
    csv.rows.forEach((row,index)=>{ const tr=document.createElement('tr'); row.forEach(cell=>{ const td=document.createElement(index?'td':'th'); td.textContent=cell; td.style.cssText='padding:7px 10px;border:1px solid var(--line);text-align:left;vertical-align:top'; tr.appendChild(td); }); table.appendChild(tr); });
    const target=document.querySelector('#csv-preview'); target.textContent=''; target.appendChild(table);
  }
  if (!data.summary_path || data.phase!=='completed') window.loadedSummaryFor=null;
}
restoreFormSettings(loadStoredFormSettings());
choose();
loadResumableRuns();
setInterval(refresh,1200); refresh();
</script></main></body></html>""".replace("__P4_CHOICE__", P4_CHOICE_HTML).replace("__P4_FIELDS__", P4_FIELDS_HTML).replace(
        "__P4_SCRIPT__", P4_SCRIPT).replace("__HG_CHOICE__", HG_CHOICE_HTML).replace(
        "__HG_FIELDS__", HG_FIELDS_HTML.replace("__HG_REPOS_DIR__", html.escape(hg_repos_dir()))).replace(
        "__HG_SCRIPT__", HG_SCRIPT).replace("__CSRF_TOKEN__", CSRF_TOKEN).replace(
        "__DOCKER_NOTICE__", docker_notice
    ).replace("__WORKERS__", str(config.WORKERS)).replace(
        "__WORKERS_CONFIGURED__", json.dumps(bool(config.get("EXTRACT_WORKERS")))
    ).replace("__ANALYSIS_FIELDS__", analysis_fields(settings or openai_loc.Settings.load()))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format: str, *_args: Any) -> None:
        """Avoid noisy HTTP request logging in the extractor terminal."""

    def respond(self, status: int, content_type: str, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def respond_file(
        self,
        file_path: Path,
        download_name: str,
        content_type: str,
        *,
        attachment: bool = True,
    ) -> None:
        with file_path.open("rb") as handle:
            payload = handle.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        disposition = "attachment" if attachment else "inline"
        self.send_header("Content-Disposition", f'{disposition}; filename="{download_name}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        query = parse_qs(urlparse(self.path).query)
        if path == "/logo.svg":
            if not LOGO_PATH.is_file():
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Logo unavailable.")
                return
            self.respond_file(LOGO_PATH, "LH2-DataLabs.svg", "image/svg+xml", attachment=False)
            return
        if path == "/status":
            with LOCK:
                safe_state = {
                    key: value
                    for key, value in STATE.items()
                    if key != "command"
                }
                run_dir_value = safe_state.get("run_dir")
                # Keep summary_path fresh while a run is writing incrementally.
                if run_dir_value:
                    live_summary = Path(str(run_dir_value)) / "summary.csv"
                    if live_summary.is_file():
                        safe_state["summary_path"] = str(live_summary)
                safe_state["progress"] = compute_progress(
                    safe_state.get("log") or [],
                    run_dir=str(run_dir_value) if run_dir_value else None,
                )
                safe_state["quiet_seconds"] = int(time.monotonic() - LAST_LINE[0])
                if is_docker_mode():
                    safe_state["host_output_hint"] = os.environ.get(
                        "HOST_OUTPUT_HINT", "./outputs/raw-extracts"
                    )
            self.respond(HTTPStatus.OK, "application/json", json.dumps(safe_state))
            return
        if path == "/resumable":
            self.respond(
                HTTPStatus.OK,
                "application/json",
                json.dumps({"runs": find_resumable_runs()}),
            )
            return
        if path == "/download/summary":
            if not secrets.compare_digest(query.get("csrf_token", [""])[0], CSRF_TOKEN):
                self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
                return
            with LOCK:
                summary_value = STATE.get("xlsx_path") or STATE.get("summary_path")
                run_dir_value = STATE.get("run_dir")
            if not summary_value and run_dir_value:
                candidate = Path(str(run_dir_value)) / "summary.csv"
                if candidate.is_file():
                    summary_value = str(candidate)
            if not summary_value:
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "No summary is available yet.")
                return
            summary_path = Path(summary_value)
            if not summary_path.is_file() or not is_under_archive(summary_path):
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Summary file is unavailable.")
                return
            if summary_path.suffix.lower() == ".xlsx":
                self.respond_file(summary_path, "summary.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            else:
                self.respond_file(summary_path, "summary.csv", "text/csv; charset=utf-8")
            return
        if path == "/download/live-log":
            if not secrets.compare_digest(query.get("csrf_token", [""])[0], CSRF_TOKEN):
                self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
                return
            log_file = live_log_path()
            if log_file is None:
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "No run log is available yet.")
                return
            # the whole file as it is right now (the run keeps appending); a snapshot, not a stream
            self.respond_file(log_file, f"extract-live-{datetime.now(timezone.utc).strftime('%H%M%S')}.log",
                              "text/plain; charset=utf-8")
            return
        if path == "/download/support-logs":
            if not secrets.compare_digest(query.get("csrf_token", [""])[0], CSRF_TOKEN):
                self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
                return
            try:
                bundle_path = build_support_bundle()
            except Exception as exc:
                ui_log("Failed to build support bundle", exc=exc)
                self.respond(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "text/plain",
                    f"Unable to build support logs: {exc}",
                )
                return
            if not bundle_path.is_file():
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Support logs unavailable.")
                return
            self.respond_file(
                bundle_path,
                bundle_path.name,
                "application/zip",
            )
            return
        if path == "/download/zip":
            if not secrets.compare_digest(query.get("csrf_token", [""])[0], CSRF_TOKEN):
                self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
                return
            with LOCK:
                zip_value = STATE.get("zip_path")
                run_dir_value = STATE.get("run_dir")
                running = bool(STATE.get("running"))
            run_dir = Path(run_dir_value) if run_dir_value else None
            zip_path = Path(zip_value) if zip_value else (
                zip_path_for(run_dir) if run_dir else None
            )
            # Serialize build+read so two concurrent clicks can't rebuild the same
            # path on top of each other, and no request reads a half-written zip.
            payload: bytes | None = None
            served_name = "archive.zip"
            with ZIP_LOCK:
                # Only (re)build when a run is live (partial download must reflect
                # current progress) or when no final zip exists yet. A finished run
                # already has its archive — reuse it instead of re-zipping GBs per click.
                need_build = running or not (zip_path and zip_path.is_file())
                if need_build and run_dir and run_dir.is_dir() and is_under_archive(run_dir):
                    try:
                        zip_path = zip_run_dir(run_dir)
                        set_state(zip_path=str(zip_path), run_dir=str(run_dir))
                    except Exception as exc:
                        ui_log("Failed to build archive zip", exc=exc)
                        self.respond(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            "text/plain",
                            f"Unable to build archive zip: {exc}",
                        )
                        return
                if zip_path and zip_path.is_file() and is_under_archive(zip_path):
                    served_name = zip_path.name
                    with zip_path.open("rb") as handle:
                        payload = handle.read()
            if payload is None:
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "text/plain",
                    "No archive zip is available yet.",
                )
                return
            # Send outside the lock so the network transfer doesn't block other builds.
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{served_name}"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/summary":
            with LOCK:
                summary_value = STATE.get("summary_path")
            if not summary_value:
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "text/plain",
                    "No completed summary is available.",
                )
                return
            summary_path = Path(summary_value)
            try:
                with summary_path.open(newline="", encoding="utf-8") as handle:
                    rows = list(reader(handle))
            except OSError:
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "text/plain",
                    "Summary file is unavailable.",
                )
                return
            self.respond(
                HTTPStatus.OK,
                "application/json",
                json.dumps({"rows": rows[:501], "truncated": len(rows) > 501}),
            )
            return
        self.respond(HTTPStatus.OK, "text/html", page(self.server.settings))

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in {
            "/start",
            "/open-output",
            "/discover/plastic",
            "/discover/svn",
            "/discover/p4",
            "/preview/p4",
            "/discover/hg",
            "/preview/hg",
        }:
            self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Not found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Invalid form submission.")
            return
        if length <= 0 or length > 100_000:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Invalid form submission.")
            return
        fields = parse_qs(self.rfile.read(length).decode("utf-8"))
        submitted_token = fields.get("csrf_token", [""])[0]
        if not secrets.compare_digest(submitted_token, CSRF_TOKEN):
            self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
            return
        if path == "/open-output":
            with LOCK:
                output_value = STATE.get("run_dir") or STATE.get("output_dir")
            if not output_value:
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "application/json",
                    json.dumps({"opened": False, "message": "No completed output folder is available."}),
                )
                return
            output_dir = Path(output_value)
            if not output_dir.is_dir() or not is_under_archive(output_dir):
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "application/json",
                    json.dumps({"opened": False, "message": "Output folder is unavailable."}),
                )
                return
            result = open_output_folder(output_dir)
            self.respond(HTTPStatus.OK, "application/json", json.dumps(result))
            return
        if path in ("/discover/p4", "/preview/p4"):
            status, payload = (p4_discover if path == "/discover/p4" else p4_preview)(fields, ui_log)
            self.respond(status, "application/json", json.dumps(payload))
            return
        if path in ("/discover/hg", "/preview/hg"):
            status, payload = (hg_discover if path == "/discover/hg" else hg_preview)(fields, ui_log, hg_repos_dir())
            self.respond(status, "application/json", json.dumps(payload))
            return
        if path == "/discover/svn":
            try:
                base = svn_metrics.normalize_url(fields.get("svn_url", [""])[0])
            except ValueError as exc:
                self.respond(HTTPStatus.BAD_REQUEST, "application/json", json.dumps({"error": str(exc)}))
                return
            try:
                conn = svn_metrics.SvnConn(
                    user=fields.get("svn_user", [""])[0].strip(),
                    password=fields.get("svn_password", [""])[0],
                    trust_cert=config.get("SVN_TRUST_SERVER_CERT") == "1",
                )
                svn_metrics.connect(conn, base)
                items = [{"id": f"{base}/{d}", "name": d} for d in svn_metrics.list_children(conn, base)]
                ui_log(f"Discover svn ok url={base!r} count={len(items)}")
            except Exception as exc:  # noqa: BLE001 - svn errors are already credential-free
                ui_log(f"Discover svn failed url={base!r}", exc=exc)
                self.respond(HTTPStatus.BAD_REQUEST, "application/json", json.dumps({"error": str(exc)[:500]}))
                return
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        if path == "/discover/plastic":
            server = fields.get("plastic_server", [""])[0].strip()
            if not server:
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": "Enter the Plastic server first."}),
                )
                return
            conn = None
            try:
                conn = plastic_metrics.PlasticConn(
                    server=server,
                    user=fields.get("plastic_user", [""])[0].strip(),
                    password=fields.get("plastic_password", [""])[0],
                )
                plastic_metrics.connect(conn)
                items = [{"id": n, "name": n} for n in plastic_metrics.list_repositories(conn)]
                ui_log(f"Discover plastic ok server={server!r} count={len(items)}")
            except Exception as exc:  # noqa: BLE001 - plastic errors are already credential-free
                ui_log(f"Discover plastic failed server={server!r}", exc=exc)
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)[:500]}),
                )
                return
            finally:
                if conn is not None:
                    plastic_metrics.close(conn)
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        mode = fields.get("mode", [""])[0]
        form_settings = extract_form_settings(fields)

        selected_repos = extract_selected_repos(fields)
        manual_repos = parse_repo_selectors(fields.get("manual_repos", [""])[0])
        selected_repos = merge_repo_selectors(selected_repos, manual_repos)
        workers = fields.get("workers", [str(config.WORKERS)])[0].strip()
        resume_run_dir = fields.get("resume_run_dir", [""])[0].strip()
        try:
            workers_number = int(workers)
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Workers must be a whole number.")
            return
        if not 1 <= workers_number <= 20:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Workers must be between 1 and 20.")
            return
        if resume_run_dir:
            resume_path = Path(resume_run_dir)
            if not resume_path.is_dir() or not is_under_archive(resume_path):
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "text/plain",
                    "Resume run folder is missing or outside the output directory.",
                )
                return
        command = [
            sys.executable,
            str(EXTRACTOR),
            "--output-dir",
            str(DEFAULT_OUTPUT),
            "--workers",
            str(workers_number),
        ]
        if resume_run_dir:
            command.extend(["--resume", resume_run_dir])

        settings = self.server.settings
        # Pin the mode the user saw, even if the file is edited mid-session.
        env_overrides = {"LLM_MODE": settings.mode, "OPENAI_MODEL": settings.model}
        try:
            api_key = settings.select_key(
                fields.get("use_openai", [""])[0] == "1",
                fields.get("openai_api_key", [""])[0].strip(),
            )
        except ValueError as exc:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", str(exc))
            return
        if api_key:
            command.append("--openai")
            env_overrides["OPENAI_API_KEY"] = api_key

        if mode == "svn":
            sv_base = fields.get("svn_url", [""])[0].strip()
            sv_user = fields.get("svn_user", [""])[0].strip()
            sv_urls = merge_repo_selectors(selected_repos, manual_repos) or ([sv_base] if sv_base else [])
            if not resume_run_dir and not sv_urls:
                self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Enter the repository URL.")
                return
            if not resume_run_dir:
                try:
                    sv_urls = [svn_metrics.normalize_url(u) for u in sv_urls]
                except ValueError as exc:
                    self.respond(HTTPStatus.BAD_REQUEST, "text/plain", str(exc))
                    return
            sv_copies = ""
            if fields.get("svn_tree_source", [""])[0] == "local":
                sv_copies = default_svn_workingcopies_dir()
                if not resume_run_dir and not Path(sv_copies).is_dir():
                    self.respond(
                        HTTPStatus.BAD_REQUEST,
                        "text/plain",
                        "Working copies folder not found. Put your updated working copies in ./svn-workingcopies "
                        "(or set DEFAULT_SVN_WORKINGCOPIES_DIR), or choose to export from the repository.",
                    )
                    return
            if not resume_run_dir:
                for u in sv_urls:
                    command.extend(["--svn-url", u])
            if sv_copies and not resume_run_dir:
                command.extend(["--svn-local-root", sv_copies])
            if sv_user:
                command.extend(["--svn-user", sv_user])
            secret = fields.get("svn_password", [""])[0].strip()
            if secret:
                env_overrides["SVN_PASSWORD"] = secret
        elif mode == "plastic":
            pl_server = fields.get("plastic_server", [""])[0].strip()
            pl_user = fields.get("plastic_user", [""])[0].strip()
            pl_repos = merge_repo_selectors(selected_repos, manual_repos)
            if not resume_run_dir and not (pl_server and pl_repos):
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "text/plain",
                    "Enter the Plastic server, and choose at least one repository.",
                )
                return
            pl_workspaces = ""
            if fields.get("plastic_tree_source", [""])[0] == "local":
                pl_workspaces = default_plastic_workspaces_dir()
                if not resume_run_dir and not Path(pl_workspaces).is_dir():
                    self.respond(
                        HTTPStatus.BAD_REQUEST,
                        "text/plain",
                        "Workspaces folder not found. Put your updated Plastic workspaces in ./plastic-workspaces "
                        "(or set DEFAULT_PLASTIC_WORKSPACES_DIR), or choose to download from the server.",
                    )
                    return
            if not resume_run_dir:
                command.extend(["--plastic-server", pl_server])
            if pl_workspaces and not resume_run_dir:
                command.extend(["--plastic-local-root", pl_workspaces])
            if pl_user:
                command.extend(["--plastic-user", pl_user])
            if not resume_run_dir:
                for repo_name in pl_repos:
                    command.extend(["--plastic-repo", repo_name])
            secret = fields.get("plastic_password", [""])[0].strip()
            if secret:
                env_overrides["PLASTIC_PASSWORD"] = secret
        elif mode == "p4":
            error = p4_add_to_command(fields, command, env_overrides, resume=bool(resume_run_dir),
                                         workspaces_dir=p4_default_workspaces_dir(is_docker_mode(), ROOT))
            if error:
                self.respond(HTTPStatus.BAD_REQUEST, "text/plain", error)
                return
        elif mode == "hg":
            error = hg_add_to_command(fields, command, resume=bool(resume_run_dir), repos_dir=hg_repos_dir())
            if error:
                self.respond(HTTPStatus.BAD_REQUEST, "text/plain", error)
                return
        else:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Choose Subversion, Plastic SCM, Perforce or Mercurial.")
            return

        # Atomically claim the single run slot: check *and* set running under one
        # lock hold so two concurrent /start requests can't both pass the guard
        # (ThreadingHTTPServer handles each request on its own thread). set_state
        # re-acquires LOCK, so we mutate STATE directly here rather than call it.
        with LOCK:
            if STATE["running"]:
                self.respond(HTTPStatus.CONFLICT, "text/plain", "An extraction is already running.")
                return
            STATE["running"] = True
        ui_log(
            "Queued extraction "
            f"settings={json.dumps(safe_form_settings_for_logs(form_settings), ensure_ascii=False)} "
            f"command={redact_command_for_logs(command)}"
        )
        set_state(phase="running", running=True, form_settings=form_settings, last_error=None)
        threading.Thread(
            target=run_extraction,
            args=(command, env_overrides),
            daemon=True,
        ).start()
        self.respond(HTTPStatus.OK, "application/json", json.dumps({"ok": True}))


class LocalHTTPServer(ThreadingHTTPServer):
    """Permit a quick restart after the local UI is stopped."""

    allow_reuse_address = True

    def __init__(self, server_address, handler, *, settings: openai_loc.Settings | None = None) -> None:
        self.settings = settings or openai_loc.Settings.load()
        super().__init__(server_address, handler)


def serve(host: str = "127.0.0.1", port: int = 8766, settings: openai_loc.Settings | None = None) -> None:
    """Host the local UI and open it in the default browser."""
    docker_mode = is_docker_mode()
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    if docker_mode:
        allowed_hosts.add("0.0.0.0")
    if host not in allowed_hosts:
        raise ValueError("The UI may only bind to localhost for credential safety.")
    load_persisted_state()
    log_ui_startup()
    server = LocalHTTPServer((host, port), Handler, settings=settings)
    if host == "0.0.0.0":
        url = f"http://localhost:{port}"
    else:
        url = f"http://{host}:{port}"
    print(f"Game Profiler UI: {url}")
    print(f"Support log file: {UI_LOG_PATH}")
    if docker_mode:
        print("Docker mode: open the URL above in your browser on this computer.")
        print("On the host, support logs are under ./outputs/raw-extracts/support-logs/")
    elif host in {"127.0.0.1", "localhost"}:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        ui_log("UI stopped (KeyboardInterrupt)")
        print("\nUI stopped.")
    finally:
        server.server_close()
