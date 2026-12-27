"""`summary.xlsx`: a convenience workbook copy of summary.csv (one "summary" sheet).

Numbers are written as numbers, text that a spreadsheet would run as a formula is stored as plain text, and control
characters are stripped (openpyxl rejects them). summary.csv stays the source of truth.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path

_NUMBER = re.compile(r"^-?(0|[1-9]\d{0,14})(\.\d{1,10})?$")
_TEXT_COLUMNS = {"org", "repo", "vibe_reason", "warnings", "error", "error_class"}
VIBE_COLOR = "C8E6C9"
# Hover notes on the header cells: a CSV has nowhere to explain a column.
HEADER_NOTES = {
    "vibe_coded": "Yes = one direct trace or tool file of an AI tool, or two signals of different kinds, in some handwritten code. "
    "See vibe_reason for what and how much. No does not prove that a person wrote it. Projects whose last commit is before 2024 are not checked.",
    "open_source_loc_pct": "Share of code under an open-source licence (licence files, SPDX tags, package-manager folders). "
    "A licence in the project's top folder gives 100. Overlaps the line counts: it says how code is licensed, not who wrote it.",
    "merge_count (recorded merges)": "Recorded merges on any branch: Subversion and Plastic merges, Perforce "
    "integrations, Mercurial commits with two parents. Not the same as pull requests: bringing a branch up to "
    "date is a merge too, and work committed straight to trunk has none.",
    "review_count (Plastic code reviews)": "Plastic's closest match to pull requests. Empty for Subversion and Mercurial, "
    "which have no reviews, and for Perforce, whose reviews are in Swarm, which is not read.",
    "total_loc": "Handwritten + data + third-party + generated LOC.",
    "data_loc": "Standalone data, configuration and documentation plus embedded data in first-party source.",
    "handwritten_loc": "The project's own source. Can include AI-written code.",
}
_FORMULA_START = ("=", "+", "-", "@")


def _cell(sheet, value: str, text_only: bool):
    """Spreadsheet cell: control characters stripped (openpyxl rejects them), numbers as numbers, and text that
    a spreadsheet would execute as a formula stored as plain text."""
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    value = ILLEGAL_CHARACTERS_RE.sub("", value)
    if not text_only and _NUMBER.match(value):
        return float(value) if "." in value else int(value)
    cell = WriteOnlyCell(sheet, value=value)
    if value.startswith(_FORMULA_START):
        cell.data_type = "s"
    return cell


def _fill_cell(sheet, cell, color: str):
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import PatternFill

    if isinstance(cell, (int, float, str)):
        cell = WriteOnlyCell(sheet, value=cell)
    cell.fill = PatternFill(start_color=color, end_color=color, fill_type="solid")
    return cell


def _header_cell(sheet, name: str):
    """Summary header cell, with a hover note when HEADER_NOTES has one."""
    from openpyxl.cell import WriteOnlyCell

    value = _cell(sheet, name, True)
    if name not in HEADER_NOTES:
        return value
    from openpyxl.comments import Comment

    comment = Comment(HEADER_NOTES[name], "game-profiler")
    comment.width, comment.height = 360, 140
    # text_only: _cell gives a plain string, or an already-built cell when the name looks like a formula
    cell = WriteOnlyCell(sheet, value=value) if isinstance(value, str) else value
    cell.comment = comment
    return cell


def _append_csv(sheet, path: Path, fills=None) -> None:
    """``fills(header, line)`` -> {column index: hex colour}, to colour individual cells."""
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        header = next(reader, [])
        sheet.append([_header_cell(sheet, h) for h in header])
        text_cols = {i for i, h in enumerate(header) if h in _TEXT_COLUMNS}
        for line in reader:
            cells = [_cell(sheet, v, i in text_cols) for i, v in enumerate(line)]
            if fills is not None:
                for i, color in fills(header, line).items():
                    if i < len(cells):
                        cells[i] = _fill_cell(sheet, cells[i], color)
            sheet.append(cells)


def _vibe_fill(header: list[str], line: list[str]) -> dict[int, str]:
    """Colours the vibe_coded cell of vibe-coded projects."""
    return {i: VIBE_COLOR for i, (h, v) in enumerate(zip(header, line)) if h == "vibe_coded" and v == "Yes"}


def write_workbook(summary_csv: Path) -> Path | None:
    """summary.xlsx = sheet "summary" (summary.csv).

    Raises on failure: the caller logs it, so a spreadsheet problem cannot abort the run."""
    try:
        import openpyxl
    except ImportError:
        return None
    workbook = openpyxl.Workbook(write_only=True)  # streams rows, so a big summary stays out of memory
    _append_csv(workbook.create_sheet("summary"), summary_csv, fills=_vibe_fill)
    xlsx_path = summary_csv.with_suffix(".xlsx")
    workbook.save(xlsx_path)
    return xlsx_path
