"""Read explicitly requested settings without executing .env or exporting it to child tools."""

from __future__ import annotations

import os
import re
from pathlib import Path


def read_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            continue
        value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[name] = value
    return values


_FILE = read_file(Path(__file__).resolve().with_name(".env"))


def get(name: str, default: str = "") -> str:
    return os.environ.get(name, _FILE.get(name, "")).strip() or default


def integer(name: str, default: int, minimum: int = 1, maximum: int = 2**31 - 1) -> int:
    try:
        result = int(get(name, str(default)))
        if minimum <= result <= maximum:
            return result
    except ValueError:
        pass
    raise SystemExit(f"{name} must be a whole number between {minimum} and {maximum}.")


WORKERS = integer("EXTRACT_WORKERS", 4, maximum=20)
