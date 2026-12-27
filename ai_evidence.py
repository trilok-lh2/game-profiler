"""Decides by fixed rules whether handwritten code looks AI-written ("vibe-coded"): Yes or No, with the reason. No LLM.

Code is judged in *chunks*: the lines of one file that came from one commit (found with blame). A chunk is flagged by

  one direct trace    the commit is signed by an AI tool, the file header credits one, or pasted chat text is in the code
  or two signals of different kinds (setup, style, history), for example AI tool files in the repository together with
  far more comments than the project's older code

A project with a flagged chunk, an AI-signed commit or its own AI tool file (CLAUDE.md, .cursor) is "Yes". The file alone
flags no lines, because it does not say which code the tool wrote. Code from before AI coding tools (AI_TOOLS_SINCE) is never
flagged, and a project whose last commit is older than CHECK_SINCE is not checked at all. Two signals of the same kind are not enough, because they usually have one cause: games from before AI tools
would be flagged for heavy comments alone. "No" means no rule matched, not that a person wrote the code.

Blame costs one server call per file, so it runs on the largest files up to MAJOR_SHARE of the lines, plus every file
with a direct trace or touched by an AI-signed commit. Other files are judged whole. ``blame_coverage_pct`` says how
much was really judged line by line.

Results hold counts, paths, commit ids and rule names. No source text or commit message is ever returned.
"""
from __future__ import annotations

import bisect
import logging
import os
import re
import statistics
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import game_metrics
import profiler_config as config

RULES_VERSION = "ai-2.3"

# GitHub Copilot's technical preview, the first widely available AI coding tool.
AI_TOOLS_SINCE = datetime(2021, 6, 29, tzinfo=timezone.utc)

# A project whose last commit is older than this is not checked at all.
CHECK_SINCE = datetime(2024, 1, 1, tzinfo=timezone.utc)

SIGNAL_KINDS_NEEDED = 2

MAJOR_SHARE = 0.80
BLAME_WORKERS = 6
BLAME_MAX_FILES = config.integer("GAME_BLAME_MAX_FILES", 5000, minimum=0)
BLAME_BUDGET_SECONDS = config.integer("GAME_BLAME_TIMEOUT", 1800, minimum=0)

# Style is not judged on fewer lines than this.
MIN_STYLE_LINES = 20
# Lines of pre-AI code needed before the project's own habits replace the defaults below.
MIN_BASELINE_LINES = 2_000
DEFAULT_COMMENT_RATIO = 0.12
DEFAULT_CHECK_RATE = 0.04

BULK_FILES = 50  # a commit touching more source files is an import or a reformat, not someone's typing
INITIAL_COMMITS = 5  # the first commits of a repository are often an import of older work
COMPLETE_FILE_LINES = 300
JUMP_MIN_LINES = 1_000
JUMP_FACTOR = 5
MIN_AUTHOR_HISTORY = 20

RULES = {
    # rule: (kind, what it means); the meaning is what vibe_reason shows
    "commit_signature": ("direct", "commit signed by an AI coding tool"),
    "header_credit": ("direct", "file header credits an AI tool"),
    "chat_leftover": ("direct", "chat text pasted along with the code"),
    "tool_files": ("setup", "AI tool files were already in the repository"),
    "tool_ignores": ("setup", "an ignore file names an AI tool"),
    "comment_density": ("style", "far more comments than the project's older code"),
    "restating_comments": ("style", "comments that repeat the next line"),
    "step_comments": ("style", "tutorial-style step comments"),
    "unusual_symbols": ("style", "emoji, arrows or long dashes in comments"),
    "foreign_indentation": ("style", "indentation unlike the rest of the project"),
    "excess_checks": ("style", "null checks or try/catch far above the project's rate"),
    "arrived_complete": ("history", "a large file that arrived complete in one commit"),
    "output_jump": ("history", "the author's daily output jumped far above their own normal"),
    "message_shift": ("history", "the author's commit message is suddenly long and structured"),
    "signed_commit_touched": ("history", "an AI-signed commit changed this file, lines unknown"),
}

# ── direct traces ───────────────────────────────────────────────────────────
# Claude and Devin are also people's names, cursor and gemini are ordinary words, and "AI" in a game usually means
# enemy behaviour. Each of those only counts next to something that can only be the tool.

_TOOL = (
    r"(?:chat\s?gpt|gpt-?[345][\w.]*|openai codex|github copilot|copilot|claude code|claude[- ](?:opus|sonnet|haiku|fable)"
    r"|claude\.ai|anthropic|cursor ai|cursor agent|cursor\.com|cursor ide|windsurf|codeium|aider|devin ai|gemini cli"
    r"|google gemini|deepseek|tabnine|amazon q|codewhisperer|jetbrains junie)"
)
_COAUTHOR = re.compile(
    r"^\s*co-authored-by:\s*(?:"
    r"claude(?:\s+(?:code|opus|sonnet|haiku|fable)\b[^<\n]*)?\s*(?:\(.*?\)\s*)?<[^>\n]*anthropic\.com>"
    r"|[^\n]*<(?:[^>\n]*@(?:cursor\.com|openai\.com|aider\.chat|cognition\.(?:ai|com)|windsurf\.com|codeium\.com)"
    r"|[^>\n]*(?:copilot|devin-ai-integration\[bot\])[^>\n]*)>"
    r"|(?:github\s+)?copilot\b|cursor\s*(?:agent)?\s*<cursoragent|(?:openai\s+)?codex\b|aider\b|chatgpt\b"
    r")", re.I | re.M,
)
_CREDIT = re.compile(
    r"(?:\b(?:generated|written|created|coded|implemented|refactored|produced|authored|assisted|made)\s+"
    r"(?:entirely\s+|mostly\s+|partly\s+)?(?:with|by|using|via|from)\s+(?:the\s+help\s+of\s+)?\[?" + _TOOL + r"\b"
    r"|\bgenerated\s+(?:with|by)\s+\[?(?:claude|cursor|codex|gemini)\]?(?:\(http|\s*$|\s*\.\s*$)"
    r"|\b(?:chatgpt|copilot|claude|codex)[- ]generated\b"
    r"|\U0001F916\s*generated\b|^aider:\s)", re.I | re.M,
)
_NEGATED = re.compile(r"\b(?:not|never|without|no|isn't|wasn't)\s+(?:\w+\s+){0,2}$", re.I)
_AI_ACCOUNT = re.compile(
    r"copilot-swe-agent|\bcopilot\[bot\]|cursor[-_ ]?agent|devin-ai|\bclaude[-_ ]?(?:code|bot|agent)\b|claude\[bot\]"
    r"|noreply@anthropic\.com|openai-codex|\bcodex\[bot\]|chatgpt|\baider\b\s*\(|windsurf-bot", re.I,
)
_LEFTOVER = re.compile(
    r"(?://|#|/\*|--|<!--)\s*(?:\.\.\.|\u2026)\s*(?:\(?\s*)?(?:existing|rest of|remaining|previous|other existing|keep existing)\b"
    r"[^\n]{0,60}\b(?:code|methods?|functions?|implementation|logic|unchanged|same|class|fields?|variables?)\b"
    r"|(?://|#|/\*|--)\s*(?:the\s+)?rest of (?:the |your )?(?:code|class|file|script|methods?|implementation)\s+"
    r"(?:remains?|stays?|is)\s+(?:the same|unchanged)"
    r"|(?://|#|/\*|--)\s*(?:\.\.\.\s*)?(?:add |insert |put )?your existing (?:code|logic|implementation)\b"
    r"|\bas an ai (?:language )?model\b"
    r"|^\W*(?:certainly!|sure!|of course!)?\s*here(?:'s| is) (?:the|your|an?) (?:updated|revised|corrected|complete|modified"
    r"|improved|refactored|fixed)\s+(?:and \w+ )?(?:version of (?:the |your )?)?(?:c# |c\+\+ |unity |unreal )?"
    r"(?:script|code|class|version|implementation|file)\b"
    r"|^\s*```(?:csharp|cs|c\+\+|cpp|c|lua|gdscript|hlsl|glsl)?\s*$", re.I,
)
_HEADER_LINES = 30


def credits_ai(text: str) -> bool:
    """The text says an AI coding tool wrote or helped write something."""
    if _COAUTHOR.search(text):
        return True
    return any(not _NEGATED.search(text[max(0, m.start() - 40):m.start()]) for m in _CREDIT.finditer(text))


def is_ai_account(user: str) -> bool:
    return bool(_AI_ACCOUNT.search(user or ""))


# ── AI tool files ───────────────────────────────────────────────────────────

_TOOL_PATH = re.compile(
    r"(?:^|/)(?:claude(?:\.local)?\.md|agents\.md|gemini\.md|\.cursorrules|\.cursorignore|\.windsurfrules|\.clinerules"
    r"|\.roorules|\.aider[^/]*|\.github/copilot-instructions\.md|copilot-instructions\.md"
    r"|\.(?:claude|cursor|windsurf|cline|roo|gemini|codex|continue|junie|kiro|augment)(?:/.*)?)$", re.I,
)
_TOOL_IGNORE = re.compile(
    r"(?:^|[\s/*])(?:claude(?:\.local)?\.md|agents\.md|\.cursorrules|\.windsurfrules|\.clinerules|\.aider\S*"
    r"|\.(?:claude|cursor|windsurf|cline|roo|codex|kiro))(?=$|[\s/*])", re.I | re.M,
)
IGNORE_FILES = {".gitignore", "ignore.conf", ".p4ignore", ".cursorignore", "cloaked.conf", "hidden_changes.conf"}


def is_tool_path(path: str) -> bool:
    return bool(_TOOL_PATH.search(path))


# "We do not accept contributions generated by an LLM", "AI systems are not authorized to modify": OpenTTD and OpenRA
# use AGENTS.md to keep AI out.
_AI = r"(?:\bAI\b|\bLLMs?\b|\bagents?\b|\bagentic\b|\bautomated\b|\bautonomous\b|language models?)"
_REFUSAL = (r"(?:(?:do(?:es)?\s+not|don't|doesn't|will\s+not|won't|never|cannot)\s+(?:accept|allow|permit|merge)"
            r"|(?:is|are)\s+(?:not|never)\s+(?:accepted|allowed|permitted|authori[sz]ed|welcome)|(?:is|are)\s+(?:strictly\s+)?(?:forbidden|prohibited|banned))")
_AI_BAN = re.compile(
    rf"{_REFUSAL}\s+(?:any\s+)?(?:contributions?|code|patches|submissions|pull requests|participation)?[^.\n]{{0,40}}{_AI}"
    rf"|{_AI}[- ]?(?:generated|written|assisted)?\s+(?:\w+\s+){{0,5}}?{_REFUSAL}(?=\s*(?:\.|$|here|in this|to (?:modify|contribute|write|generate|edit)))",
    re.I | re.M)


def forbids_ai(text: str) -> bool:
    """An instruction file whose opening tells AI tools to stay out."""
    return bool(_AI_BAN.search(text[:1500]))


def own_tool_file(path: str, tree: game_metrics.Tree) -> bool:
    """An AI tool file that belongs to the project, not to a library copied into it.

    CLAUDE.md, AGENTS.md and GEMINI.md must be in capitals, as the tools write them: a game can have its own agents.md."""
    match = _TOOL_PATH.search(path)
    if not match:
        return False
    name = match.group(0).lstrip("/")
    if name.lower() in {"claude.md", "agents.md", "gemini.md"} and not name.startswith(name[:-3].upper()):
        return False
    folder = path[:match.start()].strip("/")
    names = {game_metrics._FOLDER_VERSION.sub("", d) for d in folder.lower().split("/")}
    if names & (game_metrics.THIRD_PARTY_DIRS | game_metrics.KNOWN_PACKAGE_DIRS | game_metrics.GENERAL_LIBRARY_DIRS):
        return False
    buckets = {f.bucket for f in tree.files if folder and f.path.startswith(folder + "/")}
    return buckets != {game_metrics.THIRD_PARTY}


# ── source parsing ──────────────────────────────────────────────────────────

_HASH_EXTS = {".py", ".gd", ".rb", ".sh", ".pl", ".ps1"}
_DASH_EXTS = {".lua", ".sql"}
_STRINGS = r'@"(?:""|[^"])*"|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\''
_TOKENS = {
    "slash": re.compile(_STRINGS + r"|(?P<c>//[^\n]*|/\*.*?(?:\*/|\Z))", re.S),
    "hash": re.compile(r'"""(?:.*?)"""|' + _STRINGS + r"|(?P<c>#[^\n]*)", re.S),
    "dash": re.compile(_STRINGS + r"|(?P<c>--\[\[.*?(?:\]\]|\Z)|--[^\n]*)", re.S),
    "squirrel": re.compile(_STRINGS + r"|(?P<c>#[^\n]*|//[^\n]*|/\*.*?(?:\*/|\Z))", re.S),
}


@dataclass
class Source:
    """One file split into lines, with the comment text and the code text of every line kept apart."""

    lines: list[str]
    code: list[str]
    comments: list[str]


def parse(text: str, ext: str) -> Source:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    comments = [""] * len(lines)
    kind = "squirrel" if ext == ".nut" else "hash" if ext in _HASH_EXTS else "dash" if ext in _DASH_EXTS else "slash"
    pattern = _TOKENS[kind]

    def strip(match: re.Match[str]) -> str:
        body = match.group("c")
        if body is None:
            return match.group(0)
        first = bisect.bisect_right(starts, match.start()) - 1
        for i, part in enumerate(body.split("\n")):
            if first + i < len(comments):
                comments[first + i] += part
        return "\n" * body.count("\n")

    code = pattern.sub(strip, text).split("\n")
    code = (code + [""] * len(lines))[: len(lines)]
    return Source(lines, code, comments)


def leftover_lines(src: Source) -> list[int]:
    return [
        i for i, (code, comment) in enumerate(zip(src.code, src.comments))
        if len(src.lines[i]) < 400 and (
            _LEFTOVER.search(comment) or _LEFTOVER.search(re.sub(_STRINGS, "", code))
        )
    ]


def header_credit(src: Source) -> bool:
    return credits_ai("\n".join(c for c in src.comments[:_HEADER_LINES] if c))


# ── style signals ───────────────────────────────────────────────────────────

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2705\u274c\u2728\u26a0\u27a1]")
_TYPOGRAPHY = re.compile("[\u2192\u21d2\u2014]")
_STEP = re.compile(r"^\W*step\s*\d+\s*[:.\-\u2014]", re.I)
_CHECK = re.compile(r"[!=]=\s*(?:null|nullptr|None|nil)\b|\bis (?:not )?null\b|\bIsValid\s*\(|\btry\b|\bcatch\b|\bexcept\b")
_WORD = re.compile(r"[A-Za-z]+|\d+")
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "if", "in", "into", "is", "it", "its", "of", "on",
    "or", "our", "so", "that", "the", "then", "this", "to", "we", "when", "with", "all", "each", "new",
    "add", "apply", "assign", "calculate", "call", "check", "create", "define", "destroy", "get", "handle",
    "initialize", "initialise", "loop", "make", "perform", "return", "set", "start", "store", "through", "update", "use",
}


def _stem(word: str) -> str:
    word = word.lower()
    for suffix in ("ing", "ies", "es", "ed", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _restates(comment: str, code: str) -> bool:
    words = _WORD.findall(comment)
    if not 2 <= len(words) <= 14:
        return False
    meaning = {_stem(w) for w in words if w.lower() not in _STOP}
    if not meaning:
        return False
    names = {_stem(p) for w in re.findall(r"\w+", code) for p in _CAMEL.findall(w)}
    return len(meaning & names) / len(meaning) >= 0.6


@dataclass
class Baseline:
    """The project's habits before AI tools, or defaults when it has too little older code."""

    comment_ratio: float = DEFAULT_COMMENT_RATIO
    check_rate: float = DEFAULT_CHECK_RATE
    uses_symbols: bool = False
    indent: str = ""  # "tab" | "space" | "" when the project is mixed
    from_project: bool = False
    lines: int = 0


def _indent_counts(lines: Iterable[str]) -> Counter[str]:
    return Counter("tab" if ln[0] == "\t" else "space" for ln in lines if ln[:1] == "\t" or ln[:2] == "  ")


def _dominant(counts: Counter[str], share: float) -> str:
    total = sum(counts.values())
    if total < 10:
        return ""
    name, n = counts.most_common(1)[0]
    return name if n / total >= share else ""


def _measure(src: Source, rows: list[int]) -> tuple[int, int, int, int]:
    """(code lines, comment lines, checks, typographic symbols) over some lines of a file."""
    code = comment = checks = symbols = 0
    for i in rows:
        if src.code[i].strip():
            code += 1
            checks += len(_CHECK.findall(src.code[i]))
        if src.comments[i]:
            comment += 1
            symbols += len(_EMOJI.findall(src.comments[i])) + len(_TYPOGRAPHY.findall(src.comments[i]))
    return code, comment, checks, symbols


def build_baseline(old: list[tuple[Source, list[int]]], everything: Iterable[Source]) -> Baseline:
    base = Baseline()
    totals = [0, 0, 0, 0]
    for src, rows in old:
        totals = [a + b for a, b in zip(totals, _measure(src, rows))]
    code, comment, checks, symbols = totals
    base.lines = code
    if code >= MIN_BASELINE_LINES:
        base.from_project = True
        base.comment_ratio = comment / (code + comment)
        base.check_rate = checks / code
        base.uses_symbols = symbols > code / 2_000
        indents: Counter[str] = Counter()
        for src, rows in old:
            indents.update(_indent_counts(src.lines[i] for i in rows))
    else:
        indents = Counter()
        for src in everything:
            indents.update(_indent_counts(src.lines))
    base.indent = _dominant(indents, 0.85)
    return base


def style_signals(src: Source, rows: list[int], base: Baseline) -> set[str]:
    """The style rules that match on these lines. Each needs several hits, so one odd line never counts."""
    code, comment, checks, _ = _measure(src, rows)
    out: set[str] = set()
    if code < MIN_STYLE_LINES:
        return out
    ratio = comment / (code + comment)
    if comment >= 10 and ratio >= max(0.30, 2.5 * base.comment_ratio):
        out.add("comment_density")

    inside = set(rows)
    single = restating = steps = emoji = typography = 0
    has_cjk = False
    for i in rows:
        text = src.comments[i].strip()
        if not text:
            continue
        has_cjk = has_cjk or bool(_CJK.search(text))
        emoji += len(_EMOJI.findall(text))
        typography += len(_TYPOGRAPHY.findall(text))
        body = text.lstrip("/#*-! \t")
        steps += bool(_STEP.match(body))
        if text.startswith("///") or not body or src.code[i].strip():
            continue
        single += 1
        nxt = i + 1
        if nxt in inside and src.code[nxt].strip():
            restating += _restates(body, src.code[nxt])
    if restating >= 5 and restating >= 0.35 * single:
        out.add("restating_comments")
    if steps >= 2:
        out.add("step_comments")
    # Arrows and long dashes are normal typography in Chinese, Japanese and Korean comments.
    if not base.uses_symbols and (emoji >= 2 or (not has_cjk and typography >= 3)):
        out.add("unusual_symbols")
    mine = _dominant(_indent_counts(src.lines[i] for i in rows), 0.95)
    if base.indent and mine and mine != base.indent:
        out.add("foreign_indentation")
    if checks >= 8 and checks / code >= max(0.12, 3 * base.check_rate):
        out.add("excess_checks")
    return out


# ── history signals ─────────────────────────────────────────────────────────


@dataclass
class Commit:
    change: int
    user: str
    date: datetime | None
    message: str = field(repr=False, default="")
    files: list[str] = field(default_factory=list)  # paths as recorded in history


def _date(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def load_commits(rows: Iterable[dict[str, Any]]) -> list[Commit]:
    """``{"change", "user", "date", "desc", "files"}`` rows, returned oldest first."""
    out = [Commit(int(r["change"]), r.get("user") or "", _date(r.get("date") or ""), r.get("desc") or "",
                  list(r.get("files") or [])) for r in rows]
    return sorted(out, key=lambda c: c.change)


def is_signed(commit: Commit) -> bool:
    return is_ai_account(commit.user) or credits_ai(commit.message)


def output_jumps(commits: list[Commit], added: dict[int, int]) -> set[int]:
    """Commits on days when their author added far more source lines than on their own usual working day."""
    days: dict[str, dict[Any, list[Commit]]] = defaultdict(lambda: defaultdict(list))
    for c in commits:
        if c.date and added.get(c.change):
            days[game_metrics.person_key(c.user)][c.date.date()].append(c)
    out: set[int] = set()
    for by_day in days.values():
        history: list[int] = []
        for day in sorted(by_day):
            total = sum(added[c.change] for c in by_day[day])
            if len(history) >= MIN_AUTHOR_HISTORY:
                usual = statistics.median(history[-100:])
                if total >= max(JUMP_MIN_LINES, JUMP_FACTOR * usual):
                    out.update(c.change for c in by_day[day])
                    continue  # an outlier must not raise the author's own normal
            history.append(total)
    return out


_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\d+\.)\s+\S", re.M)


def message_shifts(commits: list[Commit]) -> set[int]:
    lengths: dict[str, list[int]] = defaultdict(list)
    out: set[int] = set()
    for c in commits:
        past = lengths[game_metrics.person_key(c.user)]
        text = c.message.strip()
        if (len(past) >= MIN_AUTHOR_HISTORY and statistics.median(past[-100:]) <= 40
                and len(text) >= 200 and len(_BULLET.findall(text)) >= 3):
            out.add(c.change)
            continue
        past.append(len(text))
    return out


# ── putting it together ─────────────────────────────────────────────────────


@dataclass
class Chunk:
    path: str
    change: int | None
    rows: list[int]
    loc: int
    by_line: bool
    flagged: bool = False
    rules: list[str] = field(default_factory=list)


def decide(signals: Iterable[str]) -> bool:
    """Is a chunk flagged? One direct trace is enough, otherwise signals of two different kinds are needed."""
    kinds = {RULES[s][0] for s in signals}
    return "direct" in kinds or len(kinds) >= SIGNAL_KINDS_NEEDED


def split_loc(total: int, weights: list[int]) -> list[int]:
    """Share ``total`` in proportion to ``weights``, in whole lines that add up exactly."""
    whole = sum(weights)
    if not whole:
        return [total] + [0] * (len(weights) - 1) if weights else []
    parts = [total * w // whole for w in weights]
    order = sorted(range(len(weights)), key=lambda i: (-(total * weights[i] % whole), i))
    for i in order[: total - sum(parts)]:
        parts[i] += 1
    return parts


def analyse(
    tree: game_metrics.Tree,
    commits: list[Commit],
    *,
    churn: Iterable[dict[str, Any]],
    last_change: dict[str, dict[str, Any]],
    to_tree_path: Callable[[str], str],
    blame: Callable[[str], list[int]],
    ignore_text: str = "",
    log: logging.Logger | None = None,
    tick: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Judge every handwritten file and return the totals.

    ``churn``         commits.jsonl rows (lines added per file and commit)
    ``last_change``   who last changed each file: ``{path: {"change", "user", "date"}}``
    ``to_tree_path``  history path -> path in the measured tree
    ``blame``         path -> commit id of each line; may raise, the file is then judged whole
    """
    dates = [c.date for c in commits if c.date]
    if dates and max(dates) < CHECK_SINCE:
        return _report(tree, [], commits, set(), [], [], {}, 0, 0, log)

    files = {f.path: f for f in tree.handwritten() if f.loc > 0}
    other = {f.path for f in tree.files if f.bucket != game_metrics.HANDWRITTEN}
    by_id = {c.change: c for c in commits}
    initial = {c.change for c in commits[:INITIAL_COMMITS]}
    signed = {c.change for c in commits if is_signed(c)}
    touched = {to_tree_path(p) for c in commits if c.change in signed for p in c.files}

    added: dict[int, int] = {}
    created: dict[str, int] = {}
    bulk: set[int] = set()
    for row in churn:
        change = int(row["sha"])
        source = [(to_tree_path(f["path"]), int(f["additions"])) for f in row.get("files") or []
                  if os.path.splitext(f["path"])[1].lower() in game_metrics.SOURCE_EXTS]
        source = [(p, n) for p, n in source if p not in other]
        if len(source) > BULK_FILES:
            bulk.add(change)
        else:
            added[change] = sum(n for _, n in source)
        for path, _ in source:
            created[path] = min(change, created.get(path, change))
        if change in signed:
            touched.update(p for p, _ in source)
    # churn lists files for the newest commits only when it is capped; the commits themselves may know more.
    for c in commits:
        source = {p for p in map(to_tree_path, c.files)
                  if os.path.splitext(p)[1].lower() in game_metrics.SOURCE_EXTS and p not in other}
        if len(source) > BULK_FILES:
            bulk.add(c.change)
        for path in source:
            created[path] = min(c.change, created.get(path, c.change))
    jumps = output_jumps(commits, added)
    shifts = message_shifts(commits)

    # Setup: from when on does the repository show that an AI tool was in use?
    tool_since: datetime | None = None
    paths = [p for p in _tree_paths(tree.root) if own_tool_file(p, tree)]
    banned = {p for p in paths if p.lower().endswith((".md", "rules"))
              and forbids_ai(game_metrics.read_text(tree.root / p, limit=200_000))}
    tool_seen = any(p not in banned for p in paths)
    for c in commits:
        if any(p not in banned and own_tool_file(p, tree) for p in map(to_tree_path, c.files) if not p.startswith("\0")):
            tool_seen = True
            if c.date and (tool_since is None or c.date < tool_since):
                tool_since = c.date
    own_tools = {p for p in paths if p not in banned and own_tool_file(p, tree)
                 and not ((d := _date((last_change.get(p) or {}).get("date") or "")) and d < AI_TOOLS_SINCE)}
    for c in commits:
        if not (c.date and c.date < AI_TOOLS_SINCE):
            own_tools.update(p for p in map(to_tree_path, c.files) if not p.startswith("\0") and p not in banned and own_tool_file(p, tree))
    ignore_since: datetime | None = None
    ignore_seen = bool(_TOOL_IGNORE.search(ignore_text))
    for path, info in last_change.items():
        if path.rsplit("/", 1)[-1].lower() in IGNORE_FILES:
            if _TOOL_IGNORE.search(game_metrics.read_text(tree.root / path, limit=200_000)):
                ignore_seen = True
                when = _date(info.get("date") or "")
                if when and (ignore_since is None or when < ignore_since):
                    ignore_since = when

    # Read the files; anything last changed before AI tools existed needs no further checks.
    sources: dict[str, Source] = {}
    old_files: set[str] = set()
    headers: set[str] = set()
    leftovers: dict[str, list[int]] = {}
    for path in files:
        src = parse(game_metrics.read_text(tree.root / path), os.path.splitext(path)[1].lower())
        sources[path] = src
        when = _date((last_change.get(path) or {}).get("date") or "")
        if when and when < AI_TOOLS_SINCE:
            old_files.add(path)
            continue
        if header_credit(src):
            headers.add(path)
        if found := leftover_lines(src):
            leftovers[path] = found

    recent = [f for p, f in files.items() if p not in old_files]
    chosen = _blame_targets(recent, must=(touched | headers | set(leftovers)))
    blamed, failed, skipped = _run_blame(chosen, sources, blame, log, tick)

    chunks: list[Chunk] = []
    for path, item in sorted(files.items()):
        src = sources[path]
        ids = blamed.get(path)
        source_rows = [i for i in range(len(src.lines)) if i + 1 not in item.data_rows]
        if ids is None:
            change = (last_change.get(path) or {}).get("change")
            chunks.append(Chunk(path, change, source_rows, item.loc, False))
            continue
        rows_by_change: dict[int, list[int]] = defaultdict(list)
        for i in source_rows:
            rows_by_change[ids[i]].append(i)
        if not rows_by_change:
            chunks.append(Chunk(path, None, [], item.loc, False))
            continue
        ordered = sorted(rows_by_change.items())
        weights = [sum(1 for i in rows if src.code[i].strip()) for _, rows in ordered]
        for (change, rows), loc in zip(ordered, split_loc(item.loc, weights)):
            chunks.append(Chunk(path, change, rows, loc, True))

    def when_of(chunk: Chunk) -> datetime | None:
        commit = by_id.get(chunk.change) if chunk.change is not None else None
        if commit and commit.date:
            return commit.date
        return None if chunk.by_line else _date((last_change.get(chunk.path) or {}).get("date") or "")

    old_chunks = [c for c in chunks if (d := when_of(c)) is not None and d < AI_TOOLS_SINCE]
    base = build_baseline([(sources[c.path], c.rows) for c in old_chunks], sources.values())

    for chunk in chunks:
        when = when_of(chunk)
        if when is not None and when < AI_TOOLS_SINCE:
            continue
        direct = set()
        if chunk.by_line and chunk.change in signed:
            direct.add("commit_signature")
        if chunk.path in headers:
            direct.add("header_credit")
        if chunk.by_line and set(leftovers.get(chunk.path, ())) & set(chunk.rows):
            direct.add("chat_leftover")
        if direct:
            chunk.flagged, chunk.rules = True, sorted(direct)
            continue
        signals = style_signals(sources[chunk.path], chunk.rows, base)
        if tool_seen and (tool_since is None or (when is not None and when >= tool_since)):
            signals.add("tool_files")
        if ignore_seen and (ignore_since is None or (when is not None and when >= ignore_since)):
            signals.add("tool_ignores")
        if chunk.change in jumps:
            signals.add("output_jump")
        if chunk.change in shifts:
            signals.add("message_shift")
        if (chunk.by_line and chunk.loc >= COMPLETE_FILE_LINES and chunk.loc >= 0.9 * files[chunk.path].loc
                and created.get(chunk.path) == chunk.change and chunk.change not in bulk | initial):
            signals.add("arrived_complete")
        if not chunk.by_line and chunk.path in touched:
            signals.add("signed_commit_touched")
        if not chunk.by_line and chunk.path in leftovers:
            # Without blame the pasted lines cannot be told from the rest of the file, so the file is flagged whole.
            signals.add("chat_leftover")
        chunk.flagged, chunk.rules = decide(signals), sorted(signals)

    return _report(tree, chunks, commits, signed, sorted(own_tools, key=lambda p: (p.count("/"), p)), recent, blamed, failed,
                   skipped, log)


def _tree_paths(root: Path) -> Iterable[str]:
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in game_metrics.VCS_DIRS and d.lower() not in game_metrics.THIRD_PARTY_DIRS]
        rel = Path(folder).relative_to(root).as_posix()
        prefix = "" if rel == "." else rel + "/"
        for name in names:
            yield prefix + name


def _blame_targets(files: list[game_metrics.CodeFile], must: set[str]) -> list[str]:
    """Files with evidence first, then the largest ones until MAJOR_SHARE of the lines is covered."""
    ordered = sorted(files, key=lambda f: (-f.loc, f.path))
    goal = MAJOR_SHARE * sum(f.loc for f in files)
    chosen = [f for f in ordered if f.path in must]
    covered = sum(f.loc for f in chosen)
    for f in ordered:
        if covered >= goal:
            break
        if f.path not in must:
            chosen.append(f)
            covered += f.loc
    return [f.path for f in chosen]


def _run_blame(
    paths: list[str], sources: dict[str, Source], blame: Callable[[str], list[int]], log: logging.Logger | None,
    tick: Callable[[int, int, str], None] | None = None,
) -> tuple[dict[str, list[int]], int, int]:
    """``({path: commit id per line}, failed, skipped)``. A result that does not fit the file is not used."""
    todo = paths[:BLAME_MAX_FILES]
    skipped = len(paths) - len(todo)
    deadline = time.monotonic() + BLAME_BUDGET_SECONDS
    out: dict[str, list[int]] = {}
    failed = late = 0

    def one(path: str) -> list[int] | None:
        if time.monotonic() > deadline:
            return None
        return blame(path)

    with ThreadPoolExecutor(BLAME_WORKERS) as pool:
        futures = [(p, pool.submit(one, p)) for p in todo]
        for n, (path, future) in enumerate(futures):
            if tick is not None:
                tick(n, len(todo), "files")
            try:
                ids = future.result()
            except Exception as exc:  # noqa: BLE001 - one unreadable file must not stop the repository
                failed += 1
                if log is not None:
                    log.debug("blame failed for one file: %s", type(exc).__name__)
                continue
            if ids is None:
                late += 1
            elif len(ids) != len(sources[path].lines):
                failed += 1
            else:
                out[path] = ids
    if log is not None and (failed or late or skipped):
        log.warning("blame: %s files failed, %s not reached (time or file limit); they are judged whole",
                    failed, late + skipped)
    return out, failed, late + skipped


def explain(
    chunks: list[Chunk], signed: int, commits: int, tools: list[str], handwritten: int, last_commit: datetime | None,
) -> tuple[str, str]:
    """``("Yes" or "No", the reason in one line)`` for the whole project."""
    if last_commit is not None and last_commit < CHECK_SINCE:
        return "No", f"not checked: the last commit is before {CHECK_SINCE.year}"
    flagged = [c for c in chunks if c.flagged and c.loc]
    parts = [f"{signed:,} of {commits:,} commits signed by an AI coding tool"] if signed else []
    if tools and handwritten:
        parts.append(f"the project has an AI tool file ({tools[0]})")
    by_rules: Counter[tuple[str, ...]] = Counter()
    for c in flagged:
        # A direct trace explains itself; the commit signature is already in the first part.
        rules = tuple(r for r in c.rules if RULES[r][0] == "direct") or tuple(c.rules)
        if rules != ("commit_signature",) or not signed:
            by_rules[rules] += c.loc
    for rules, _ in sorted(by_rules.items(), key=lambda kv: (-kv[1], kv[0]))[:2]:
        parts.append(" + ".join(RULES[r][1] for r in rules))
    if parts and not flagged:
        return "Yes", f"{'; '.join(parts)}, no particular lines"
    if parts:
        return "Yes", f"{'; '.join(parts)} ({sum(c.loc for c in flagged):,} of {handwritten:,} handwritten lines)"
    if not handwritten:
        return "No", "no handwritten code to check"
    if any(c.rules for c in chunks):
        return "No", "only signals of one kind, not enough"
    return "No", "no signs found"


def _report(
    tree: game_metrics.Tree, chunks: list[Chunk], commits: list[Commit], signed: set[int], tools: list[str],
    recent: list[game_metrics.CodeFile], blamed: dict[str, list[int]], failed: int, skipped: int,
    log: logging.Logger | None,
) -> dict[str, Any]:
    dates = [c.date for c in commits if c.date]
    handwritten = tree.loc(game_metrics.HANDWRITTEN)
    answer, reason = explain(chunks, len(signed), len(commits), tools, handwritten, max(dates) if dates else None)
    findings = [{"path": c.path, "commit": c.change if c.by_line else None, "loc": c.loc, "rules": c.rules}
                for c in chunks if c.flagged and c.loc]
    findings.sort(key=lambda f: (-f["loc"], f["path"], f["commit"] or 0))
    signals: Counter[str] = Counter()
    for c in chunks:
        for rule in c.rules:
            signals[rule] += c.loc
    recent_loc = sum(f.loc for f in recent)
    covered = sum(f.loc for f in recent if f.path in blamed)
    result = {
        "rules_version": RULES_VERSION,
        "vibe_coded": answer,
        "vibe_reason": reason,
        "flagged_loc": sum(f["loc"] for f in findings),
        "handwritten_loc": handwritten,
        "ai_signed_commits": len(signed),
        "ai_tool_files": tools[:20],
        "signals": {r: {"kind": RULES[r][0], "meaning": RULES[r][1], "loc": signals[r]} for r in RULES if r in signals},
        "blame_coverage_pct": round(100 * covered / recent_loc, 1) if recent_loc else "",
        "blame_files": len(blamed), "blame_failed": failed, "blame_not_reached": skipped,
        "findings": findings[:500],
        "findings_total": len(findings),
    }
    if log is not None:
        log.info("vibe-coded: %s, %s; blame coverage %s%%", answer, reason, result["blame_coverage_pct"])
    return result
