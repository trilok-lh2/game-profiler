"""Recognise data payload rows in first-party game source, using one-based line numbers."""

import functools
import importlib
import re
from itertools import groupby

import tree_sitter as ts

GRAMMARS = {
    "c h": ("c", "initializer_list"),
    "cpp cc hpp cxx inl": ("cpp", "initializer_list"),
    "cs": ("c_sharp", "initializer_expression"),
    "java": ("java", "array_initializer"),
    "py": ("python", "list tuple"),
    "js": ("javascript", "array"),
    "ts": ("typescript", "array"),
    "lua": ("lua", "table_constructor"),
    "rs": ("rust", "array_expression"),
}
NUMBER = (
    rb"(?:0[xX][0-9a-fA-F]+|0[bB][01]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)[fFuUlL]*"
)
ROW = re.compile(NUMBER)
_DENSITY_NUMBER = re.compile(rb"(?<![\w.])[+-]?" + NUMBER + rb"(?![\w.])")
# Token order matters. Do not allow arithmetic between literals.
VALUE = re.compile(rb"(?:[+-]\s*)?" + NUMBER + rb"(?=\s*[,}\])]|\s*$)")
DIRECTIVE = re.compile(rb"(?m)^[ \t]*#(?:if|ifdef|ifndef|elif|else|endif)\b[^\n]*")
MASK = rb""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*' """
COMMENTS = {
    "py": rb"#[^\n]*",
    "gd": rb"#[^\n]*",
    "lua": rb"--\[(?P<lua_comment_level>=*)\[.*?(?:\](?P=lua_comment_level)\]|\Z)|--[^\n]*",
}
_QUOTED_ROW = re.compile(rb"""[ \t]*(?P<quote>["'])(?P<value>.*)(?P=quote)[ \t]*,?[ \t]*\r?$""")
_GRID_ROW = re.compile(rb"[A-Za-z0-9 #.@+_\-=~^|*/%]{8,256}")
_GRID_CONTEXT = re.compile(
    rb"\b(?:\w*(?:map|tiles|layout|grid|board|level|maze)(?:\w*)\s*"
    rb"(?:\[\s*\])?\s*[:=]\s*(?:[\[{]|$)|formatted_set_simple\s*\([^\n]*)\s*$", re.I
)
_GRID_PUNCTUATION = set(b"#.@+_-=~^|*/%")
_RECORD_CONTEXT = re.compile(
    rb"\b(?:\w*(?:spawn|objects|entities|waypoints|level|tiles|palette|vertices|coordinates|items|"
    rb"clouds|mountains|platforms|canyons|collectables|collectibles|pickups|enemies|decorations|trees)\w*)"
    rb"\s*(?:\[\s*[^\]\n]*\s*\])?\s*[:=]\s*(?:\w+(?:\[\])?\s*)?$", re.I
)
_NAMED_ARRAY = re.compile(
    rb"(?im)^[ \t]*(?:[a-z_][\w:*<>\[\] \t]*[ \t]+)?"
    rb"\w*(?:palette|vertices|tile_?map|waypoints|spawn_?points|uv_?coords)\w*"
    rb"[ \t]*(?:\[[\d \t]*\][ \t]*)*(?::|=)[ \t]*(?P<open>[\[{])"
    rb"(?P<values>[+\-.,\w{}\[\] \t\n]*?)(?P<close>[}\]])[ \t]*[,;]?[ \t]*$"
)
_RECORD_ROW = re.compile(rb"\s*\{\s*(?P<fields>.*?)\s*\}\s*,?\s*")
_FIELD = re.compile(
    rb"""\s*(?:(?P<key>\.?[a-zA-Z_]\w*|"(?:[A-Za-z_]\w*)")\s*[:=]\s*)?"""
    rb"""(?P<value>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[+-]?""" + NUMBER
    + rb"""|true|false|null|nil)\s*(?:,|$)"""
)
_COORD_EXPR = re.compile(
    rb"\s*(?P<key>[a-zA-Z_]\w*)\s*[:=]\s*"
    rb"(?P<value>[a-zA-Z_]\w*(?:\s*[+-]\s*" + NUMBER + rb")?)\s*(?:,|$)"
)
_COORD_KEYS = {b"x", b"y", b"z", b"pos_x", b"pos_y", b"pos_z", b"posx", b"posy", b"posz"}


def _record_shape(line: bytes) -> tuple | None:
    """Return the shape and whether a record has any computed coordinates."""
    match = _RECORD_ROW.fullmatch(line)
    if not match:
        return None
    block = match["fields"]
    cursor = 0
    shape = []
    computed = False
    while cursor < len(block):
        field = _FIELD.match(block, cursor)
        if not field:
            field = _COORD_EXPR.match(block, cursor)
            if not field or field["key"].lower() not in _COORD_KEYS:
                return None
            computed = True
        value = field["value"]
        shape.append((field["key"], "string" if value[:1] in (b'"', b"'") else "literal"))
        cursor = field.end()
    keys = {k for k, _ in shape if k is not None}
    # Plain numeric vectors belong to the existing numeric rule.
    if len(shape) >= 2 and (keys or any(kind == "string" for _, kind in shape)):
        return tuple(shape), computed
    return None


def _quoted_value(line: bytes) -> bytes | None:
    match = _QUOTED_ROW.fullmatch(line)
    if not match:
        return None
    value = match["value"]
    # Reject adjacent string tokens on a single physical line.
    return value if match["quote"] not in value else None


def _xpm_rows(lines: list[bytes]) -> set[int]:
    """Verify the XPM dimensions, palette and pixel width before claiming any rows."""
    for marker, line in enumerate(lines):
        if line.strip() != b"/* XPM */":
            continue
        for index in range(marker + 1, min(marker + 9, len(lines))):
            dimensions = re.fullmatch(rb"(\d{1,5}) (\d{1,5}) (\d{1,5}) (\d{1,3})",
                                      _quoted_value(lines[index]) or b"")
            if not dimensions:
                continue
            width, height, colors, cpp = map(int, dimensions.groups())
            end = index + 1 + colors + height
            if not (width and height and colors and cpp and end <= len(lines)):
                continue
            palette = [_quoted_value(line) or b"" for line in lines[index + 1:index + 1 + colors]]
            keys = {value[:cpp] for value in palette if value[cpp:cpp + 1].isspace()}
            if len(keys) != colors:
                continue
            pixels = (_quoted_value(line) or b"" for line in lines[index + 1 + colors:end])
            if all(len(row) == width * cpp and all(row[i:i + cpp] in keys for i in range(0, len(row), cpp))
                   for row in pixels):
                return set(range(index + 1, end + 1))
    return set()


def _grid_value(line: bytes) -> bytes | None:
    value = _quoted_value(line)
    if value is None:
        return None
    if value.endswith(rb"\n"):
        value = value[:-2]
    return value if _GRID_ROW.fullmatch(value) else None


def _grid_rows(lines: list[bytes]) -> set[int]:
    matched = set()
    for width, group in groupby(enumerate(lines), key=lambda item: len(_grid_value(item[1]) or b"")):
        if width == 0:
            continue
        run = list(group)
        first = run[0][0]
        if len(run) < 5 or first == 0 or not _GRID_CONTEXT.search(lines[first - 1]):
            continue
        values = b"".join(_grid_value(line) or b"" for _, line in run)
        symbols = set(values)
        terrain = sum(value in _GRID_PUNCTUATION for value in values)
        if 2 <= len(symbols) <= 22 and terrain >= len(values) / 5:
            matched.update(i + 1 for i, _ in run)
    return matched


def _record_rows(lines: list[bytes]) -> tuple[set[int], set[int]]:
    matched = set()
    review = set()
    for shape, group in groupby(enumerate(lines), key=lambda item: _record_shape(item[1])):
        if shape is None:
            continue
        run = list(group)
        first = run[0][0]
        if len(run) < 4 or first == 0:
            continue
        opener = lines[first - 1].rstrip()
        end = run[-1][0] + 1
        if opener[-1:] in (b"[", b"{") and _RECORD_CONTEXT.search(opener[:-1]) and end < len(lines):
            if re.fullmatch(rb"\s*[}\]]\s*[,;]?\s*", lines[end]):
                target = review if shape[1] else matched
                target.update(i + 1 for i, _ in run)
    return matched, review


_DRAW_RECORD = re.compile(
    rb"\s*glDrawElements\(\s*GL_[A-Z_0-9]+,\s*\d+,\s*GL_UNSIGNED_(?:INT|SHORT|BYTE),"
    rb"\s*&[A-Za-z_]\w*\[\s*\d+\s*\]\s*\);\s*"
)
_VISUAL_SECTION = re.compile(rb"(?m)^[ \t]*--[ \t]*<((?:TILES|SPRITES|MAP|FLAGS|SCREEN|PALETTE)[0-7]?)>[ \t]*\r?$")
_VISUAL_ROW = re.compile(rb"[ \t]*--[ \t]*\d{3}:[0-9a-fA-F]{8,}[ \t]*")
_PACKED_TILE = re.compile(rb"""\s*(?:local\s+)?\w+\s*=\s*hexdata\(\s*(?P<quote>["'])(?:[0-9a-fA-F]{2}){32,}(?P=quote)\s*\)\s*;?\s*""")
_IMAGE_URI = re.compile(
    rb"""\s*(?:(?:(?:const|let|var|local)\s+)?\w+\s*=\s*)?"""
    rb"""(?P<quote>["'])data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/]{48,}={0,2}(?P=quote)\s*[,;]?\s*"""
)


def cartridge_visual_rows(raw: bytes) -> set[int]:
    """TIC-80 text projects serialize visual assets in Lua comment lines SCC omits."""
    marker = _VISUAL_SECTION.search(raw)
    if not marker or not (
        re.search(rb"(?im)^--\s*script:\s*lua\s*$", raw[:2048])
        or not raw[:marker.start()].strip()
    ):
        return set()
    rows: set[int] = set()
    pending: set[int] = set()
    section = b""
    lines = raw.splitlines()
    last_code = max((n for n, line in enumerate(lines, 1)
                     if line.strip() and not line.lstrip().startswith(b"--")), default=0)
    for number, line in enumerate(lines[last_code:], last_code + 1):
        if start := _VISUAL_SECTION.fullmatch(line):
            section = start[1]
            pending.clear()
        elif section:
            if re.fullmatch(rb"\s*--\s*</" + section + rb">\s*", line):
                rows.update(pending)
                section = b""
            elif _VISUAL_ROW.fullmatch(line):
                pending.add(number)
            else:
                section = b""
    return rows


def _small_arrays(masked: bytes) -> set[int]:
    hits = set()
    for match in _NAMED_ARRAY.finditer(masked):
        if (match["open"], match["close"]) not in ((b"{", b"}"), (b"[", b"]")):
            continue
        values = match["values"]
        if not pure(values, 6) or not re.search(rb"[1-9a-eA-E]", values):
            continue
        first = match.start("values")
        base = masked.count(b"\n", 0, first) + 1
        for i, line in enumerate(values.split(b"\n"), base):
            if re.search(rb"\d", line):
                hits.add(i)
    return hits


def _numeric_density_rows(lines: list[bytes], masked: list[bytes]) -> set[int]:
    """Count rows where numeric literals and commas make up at least 75% of non-whitespace characters."""
    rows = set()
    for number, (line, code) in enumerate(zip(lines, masked), 1):
        literal_chars = sum(match.end() - match.start() for match in _DENSITY_NUMBER.finditer(code))
        if literal_chars:
            numeric_chars = literal_chars + code.count(b",")
            line_chars = sum(len(part) for part in line.decode("utf-8", "replace").split())
            if 4 * numeric_chars >= 3 * line_chars:
                rows.add(number)
    return rows


def payload_rows(raw: bytes, ext: str) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    """Return disjoint data rows by rule, and executable geometry rows for review."""
    raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    lines = raw.split(b"\n")
    comments = COMMENTS.get(ext, rb"//[^\n]*|/\*.*?(?:\*/|\Z)")
    if ext == "nut":
        comments += rb"|#[^\n]*"
    opaque = {
        "py": rb'"""[\s\S]*?"""|\x27\x27\x27[\s\S]*?\x27\x27\x27',
        "js": rb"`(?:\\.|[^`\\])*`",
        "ts": rb"`(?:\\.|[^`\\])*`",
        "lua": rb"\[(?P<lua_string_level>=*)\[.*?(?:\](?P=lua_string_level)\]|\Z)",
        "gd": rb'"""[\s\S]*?"""',
    }.get(ext, rb"R\"\([\s\S]*?\)\"")
    masked = re.sub(
        comments + rb"|(?:" + opaque + rb")|(?P<string>" + MASK.rstrip() + rb")",
        lambda m: m[0] if m["string"] is not None else blank(m), raw, flags=re.S,
    ).split(b"\n")
    found = {"numeric density": _numeric_density_rows(lines, masked), "numeric initializer": numeric_rows(raw, ext)}
    candidates: dict[str, set[int]] = {}
    if ext in {"c", "h", "cc", "cpp", "hpp", "cxx", "inl", "cs", "js", "ts", "lua", "nut", "gd", "py"}:
        if b"/* XPM */" in raw:
            found["XPM image"] = _xpm_rows(lines)
        found["ASCII tile grid"] = _grid_rows(masked)
        found["literal game records"], placement = _record_rows(masked)
        if placement:
            candidates["computed placement records"] = placement
        found["named numeric table"] = _small_arrays(b"\n".join(masked))
        if b"data:image/" in raw:
            found["inline image data URI"] = {i for i, line in enumerate(masked, 1) if _IMAGE_URI.fullmatch(line)}
        if ext == "lua" and b"hexdata(" in raw:
            found["packed tile bytes"] = {i for i, line in enumerate(masked, 1) if _PACKED_TILE.fullmatch(line)}
        if b"glDrawElements" in raw:
            for is_draw, run in groupby(enumerate(masked, 1), key=lambda item: bool(_DRAW_RECORD.fullmatch(item[1]))):
                if is_draw:
                    rows = [i for i, _ in run]
                    if len(rows) >= 12:
                        candidates.setdefault("repeated draw calls", set()).update(rows)
    claimed: set[int] = set()
    rules = {}
    for label, rows in found.items():
        if new_rows := rows - claimed:
            rules[label] = new_rows
            claimed.update(new_rows)
    return rules, {label: rows - claimed for label, rows in candidates.items() if rows - claimed}


@functools.cache
def parser(lang, kinds):
    module = importlib.import_module("tree_sitter_" + lang)
    language = ts.Language(
        getattr(module, "language_typescript" if lang == "typescript" else "language")()
    )
    return language, ts.Query(language, " ".join(f"({k}) @a" for k in kinds.split()))


def blank(m):
    return re.sub(rb"[^\n]", b" ", m[0])


def pure(block, minimum=20):
    if (
        re.search(rb"[G-KM-TV-WYZg-km-tv-wyz_]", block)
        or block.count(b",") < minimum - 1
    ):
        return False
    residue, count = VALUE.subn(b"", block)
    return count >= minimum and not residue.strip(b" \n\r\t{},[]()")


def numeric_rows(raw: bytes, ext: str) -> set[int]:
    """Return a union of payload rows so nested initializer matches count once."""
    grammar = next((g for exts, g in GRAMMARS.items() if ext in exts.split()), None)
    if not grammar and ext not in {
        "gd",
        "kt",
        "hlsl",
        "glsl",
        "shader",
        "m",
        "mm",
        "hx",
    }:
        return set()
    # Fast reject before parsing. A payload row has at least one digit.
    if len(re.findall(rb"(?m)^[^\n]*\d", raw)) < 5:
        return set()
    pat = MASK.rstrip() + b"|" + COMMENTS.get(ext, rb"//[^\n]*|/\*.*?\*/")

    def mask(m):
        return b"X" + blank(m)[1:] if m[0][:1] in (b'"', b"'") else blank(m)

    src = re.sub(pat, mask, raw, flags=re.DOTALL)
    lines = src.split(b"\n")
    rows = {
        i
        for i, line in enumerate(lines, 1)
        if re.search(rb"\d", line)
        and not re.search(rb"[G-KM-TV-WYZg-km-tv-wyz_]", line)
        and not ROW.sub(b"", line).strip(b" \t\r{},[]()+;-")
    }
    if len(rows) < 4:
        return set()

    if ext in ("h", "inl", "hpp") and len(rows) >= 5 and pure(src):
        return rows
    cleaned = DIRECTIVE.sub(blank, src)
    result = set()

    def accept(a, b, lo, hi):
        if hi - lo < 4:
            return
        block = cleaned[a:b]
        if not pure(block, 5):
            return
        if not re.search(rb"[1-9a-eA-E]", block) and len(ROW.findall(block)) < 20:
            return
        found = rows.intersection(range(lo, hi + 1))
        # A declaration may share its first line with the payload.
        if re.search(rb"\d", block.partition(b"\n")[0]) and b";" not in lines[lo - 1]:
            found.add(lo)
        if len(found) >= 5:
            result.update(found)

    # A direct assignment also covers syntax the parser cannot recover.
    stack = []
    row = 1
    for m in re.finditer(rb"\n|[][{}]", cleaned):
        ch = m[0]
        if ch == b"\n":
            row += 1
        elif ch in (b"{", b"["):
            stack.append((m.start(), row, ch))
        elif stack:
            a, lo, op = stack.pop()
            if (op, ch) not in ((b"{", b"}"), (b"[", b"]")):
                continue
            if row - lo >= 4 and re.search(
                rb"(?<![=!<>])=\s*$", cleaned[max(0, a - 100) : a]
            ):
                accept(a, m.end(), lo, row)
    if grammar:
        language, q = parser(*grammar)
        tree = ts.Parser(language).parse(raw)
        for node in ts.QueryCursor(q).captures(tree.root_node).get("a", []):
            a, b = node.start_byte, node.end_byte
            if node.has_error and not DIRECTIVE.search(src[a:b]):
                continue
            accept(a, b, node.start_point.row + 1, node.end_point.row + 1)
    return result
