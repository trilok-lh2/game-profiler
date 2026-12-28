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

# These explanations describe the detection rules, including the generic rules
# that establish little about how the payload was produced.
DATA_REASONS = {
    "numeric density": "Numeric literals and commas account for at least 75% of the line's non-whitespace characters.",
    "numeric initializer": "The line belongs to an initializer made up of numeric literals.",
    "XPM image": "The XPM header, dimensions, palette and pixel rows agree.",
    "ASCII tile grid": "Equal-width text rows use a small set of repeated symbols in a map or grid declaration.",
    "literal game records": "Repeated records in a game-data declaration share the same shape and contain literal values.",
    "named numeric table": "A game-data declaration such as a palette, vertex list or tile map contains numeric values.",
    "inline image data URI": "The line embeds a base64 image data URI.",
    "packed tile bytes": "The line supplies a hexdata call with a contiguous sequence of hexadecimal byte pairs.",
    "TIC-80 visual data": "The line is a hexadecimal row inside a closed TIC-80 visual asset section.",
    "OpenAI classification": "The selected OpenAI model classified the source line as embedded data.",
    "computed placement records": "Repeated placement records contain computed coordinates.",
    "repeated draw calls": "A sequence of literal draw calls may contain placement data.",
}

_ASSET_RULES = {
    "XPM image": ("raster_image", "XPM", None),
    "ASCII tile grid": ("tile_map", "ASCII grid", None),
    "literal game records": ("game_records", "literal records", None),
    "inline image data URI": ("raster_image", "base64 image data URI", None),
    "packed tile bytes": ("packed_bytes", "hexadecimal byte string", None),
    "TIC-80 visual data": ("cartridge_visual_data", "TIC-80 text project", "TIC-80 project serializer"),
}

_C_ARRAY = re.compile(
    rb"\b(?P<type>GLfloat|GLint|GLuint|GLushort|GLubyte|Palette|RoadDriveEntry|"
    rb"fixed_t|angle_t|vec2|int|float|unsigned[ \t]+char)[ \t]+"
    rb"(?P<name>[A-Za-z_]\w*)\s*(?:\[[ \t]*\d*[ \t]*\])?\s*=\s*(?:\{|vec2\[\d+\]\()"
)
_ARRAY_END = re.compile(rb"(?m)^[ \t]*(?:\}|\))[ \t]*;|\}[ \t]*;")
_GL_STREAM = {
    "positions": re.compile(rb"\bglVertexPointer\(\s*3\s*,\s*GL_FLOAT\s*,\s*0\s*,\s*(\w+)\s*\)"),
    "normals": re.compile(rb"\bglNormalPointer\(\s*GL_FLOAT\s*,\s*0\s*,\s*(\w+)\s*\)"),
    "texture_coordinates": re.compile(rb"\bglTexCoordPointer\(\s*2\s*,\s*GL_FLOAT\s*,\s*0\s*,\s*(\w+)\s*\)"),
    "indices": re.compile(
        rb"\bglDrawElements\(\s*GL_TRIANGLES\s*,\s*\d+\s*,\s*GL_UNSIGNED_(?:INT|SHORT|BYTE)"
        rb"\s*,\s*&?\s*(\w+)(?:\[0\])?\s*\)"
    ),
}
_STRUCTURED_ARRAYS = {
    b"Palette": ("color_palette", "palette initializer", "The array initializer is declared with the Palette type."),
    b"RoadDriveEntry": ("movement_path", "road movement records",
                        "The initializer contains RoadDriveEntry records."),
}
_TRIG_TABLES = {
    b"finesine": "fixed-point sine lookup",
    b"finetangent": "fixed-point tangent lookup",
    b"tantoangle": "slope-to-angle lookup",
}
_BYTE_LITERAL = re.compile(rb"\s*0[xX]([0-9a-fA-F]{2})\s*(?:,|$)")


def line_ranges(rows: set[int]) -> list[list[int]]:
    """Inclusive one-based intervals, retaining gaps between matched rows."""
    ranges: list[list[int]] = []
    for row in sorted(rows):
        if ranges and ranges[-1][1] + 1 == row:
            ranges[-1][1] = row
        else:
            ranges.append([row, row])
    return ranges


def row_evidence(rules: dict[str, set[int]]) -> list[dict]:
    return [{"rule": rule, "reason": DATA_REASONS[rule], "loc": len(rows), "line_ranges": line_ranges(rows)}
            for rule, rows in rules.items() if rows]


def _embedded_byte_format(code: bytes) -> tuple[str, str, str] | None:
    """Identify known headers in the first bytes of a C resource initializer."""
    prefix = bytearray()
    cursor = 0
    while len(prefix) < 512 and (literal := _BYTE_LITERAL.match(code, cursor)):
        prefix.append(int(literal[1], 16))
        cursor = literal.end()
    for signature, name in ((b"\x89PNG\r\n\x1a\n", "PNG"), (b"GIF87a", "GIF"), (b"GIF89a", "GIF"),
                            (b"\xff\xd8\xff", "JPEG")):
        if prefix.startswith(signature):
            return "raster_image", f"embedded {name} bytes", f"The byte array begins with the {name} signature."
    if re.match(rb"\s*(?:<\?xml[^>]*\?>\s*)?<svg(?:\s|>)", prefix):
        return "vector_image", "embedded SVG bytes", "The byte array begins with an SVG document."
    return None


def provenance(raw: bytes, ext: str, rules: dict[str, set[int]]) -> list[dict]:
    """Evidence about the contents of already-counted rows."""
    spans = [{
        "kind": kind, "representation": representation, "producer": producer,
        "producer_confidence": "likely" if producer else "unknown",
        "reason": DATA_REASONS[rule], "line_ranges": line_ranges(rules[rule]),
    } for rule, (kind, representation, producer) in _ASSET_RULES.items() if rules.get(rule)]

    if ext not in {"c", "h", "cc", "cpp", "cxx", "hpp", "inl", "glsl", "vert", "frag"}:
        return spans
    raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if not any(marker in raw for marker in (
        b"glDrawElements", b"Palette", b"RoadDriveEntry", b"finesine", b"finetangent", b"tantoangle",
        b"poissonDisc", b"stepsizeTable", b"unsigned char",
    )):
        return spans
    code = mask_source(raw, ext, keep_strings=False)
    bindings = {role: set(pattern.findall(code)) for role, pattern in _GL_STREAM.items()}
    mesh = bool(bindings["positions"] and bindings["indices"])
    counted = set().union(*rules.values())
    for match in _C_ARRAY.finditer(code):
        name, kind = match["name"], match["type"]
        end = _ARRAY_END.search(code, match.end())
        if not end:
            continue
        role = next((role for role, names in bindings.items() if name in names), "")
        if mesh and role:
            description = ("indexed_mesh", "OpenGL indexed triangles",
                           f"The OpenGL draw pipeline binds {name.decode()} as {role.replace('_', ' ')}.")
        elif kind in _STRUCTURED_ARRAYS:
            description = _STRUCTURED_ARRAYS[kind]
        elif name in _TRIG_TABLES and kind in {b"int", b"fixed_t", b"angle_t"}:
            description = ("math_lookup_table", _TRIG_TABLES[name],
                           f"The numeric initializer declares the conventional {name.decode()} lookup table.")
        elif (kind == b"int" and name in {b"indexTable", b"stepsizeTable"}
              and re.search(rb"(?i)\b\w*adpcm(?:encode|decode)\w*\s*\(", code)):
            description = ("codec_lookup_table", "ADPCM lookup table",
                           f"The file implements ADPCM functions and declares {name.decode()}.")
        elif kind == b"vec2" and name == b"poissonDisc" and re.search(rb"\bpoissonDisc\[\s*[A-Za-z_]\w*\s*\]", code):
            description = ("shader_sample_kernel", "Poisson-disc offsets",
                           "The shader declares and indexes a Poisson-disc sample array.")
        elif kind.startswith(b"unsigned") and (byte_format := _embedded_byte_format(
            code[match.end():min(end.start(), match.end() + 4096)]
        )):
            description = byte_format
        else:
            continue
        first = code.count(b"\n", 0, match.start()) + 1
        last = first + code.count(b"\n", match.start(), end.start())
        rows = counted.intersection(range(first, last + 1))
        if rows:
            asset_kind, representation, reason = description
            spans.append({"kind": asset_kind, "representation": representation, "symbol": name.decode(),
                          "producer": None, "producer_confidence": "unknown", "reason": reason,
                          "line_ranges": line_ranges(rows)})
    return spans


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


def mask_source(raw: bytes, ext: str, *, keep_strings: bool) -> bytes:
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
    return re.sub(
        comments + rb"|(?:" + opaque + rb")|(?P<string>" + MASK.rstrip() + rb")",
        lambda m: m[0] if keep_strings and m["string"] is not None else blank(m), raw, flags=re.S,
    )


def payload_rows(raw: bytes, ext: str) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    """Return disjoint data rows by rule, and executable geometry rows for review."""
    raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    lines = raw.split(b"\n")
    masked = mask_source(raw, ext, keep_strings=True).split(b"\n")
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
