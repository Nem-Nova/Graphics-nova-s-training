"""Braille translation for labels and text, in the code the customer chose.

Text: UEB contracted (grade 2) or UEB uncontracted (grade 1) via liblouis.
Math: UEB technical or Nemeth via MathCAT (the mathcat-cli helper binary).
A "rich" string is a list of segments: {"text": "..."} or {"mathml": "<math>...</math>"}.
"""
from __future__ import annotations
import os, subprocess, functools
import louis

from engine.tactile import BRL_ASCII

TEXT_TABLES = {"ueb2": "en-ueb-g2.ctb", "ueb1": "en-ueb-g1.ctb"}
TEXT_NAMES = {"ueb2": "UEB contracted (grade 2)", "ueb1": "UEB uncontracted (grade 1)"}
MATH_NAMES = {"ueb": "UEB math", "nemeth": "Nemeth Code"}

def _uni_cells(s: str) -> list[int]:
    out = []
    for ch in s:
        if ch in (" ", "\n"):
            out.append(0)
        elif 0x2800 <= ord(ch) <= 0x28FF:
            out.append((ord(ch) - 0x2800) & 0x3F)
    return out


# Opening Nemeth indicator = dots 456, 146 (⠸⠩); closing = dots 456, 156 (⠸⠱)
NEMETH_OPEN = _uni_cells("⠸⠩")
NEMETH_CLOSE = _uni_cells("⠸⠱")


def text_cells(text: str, code: str = "ueb2") -> list[int]:
    if not text.strip():
        return [0] if text else []
    lead = [0] if text[:1].isspace() else []
    trail = [0] if text[-1:].isspace() else []
    asc = louis.translateString([TEXT_TABLES[code]], text.strip())
    asc = asc.translate(str.maketrans("`{|}~", "@[\\]^")).upper()
    return lead + [BRL_ASCII.index(c) for c in asc] + trail


class MathUnavailable(RuntimeError):
    pass


@functools.lru_cache(maxsize=2048)
def math_cells(mathml: str, math_code: str = "ueb") -> tuple[int, ...]:
    binary = os.environ.get("MATHCAT_BIN", "mathcat-cli/target/release/mathcat-cli")
    rules = os.environ.get("MATHCAT_RULES", "mathcat-cli/Rules")
    if not os.path.exists(binary):
        raise MathUnavailable(f"math braille helper not found at {binary}")
    code = "Nemeth" if math_code == "nemeth" else "UEB"
    r = subprocess.run([binary, code, rules], input=mathml, capture_output=True, text=True, timeout=20)
    if r.returncode != 0 or not r.stdout.strip():
        raise MathUnavailable(r.stderr.strip()[-300:] or "math translation failed")
    return tuple(_uni_cells(r.stdout.strip().splitlines()[-1]))


def rich_cells(segments, code: str = "ueb2", math_code: str = "ueb") -> list[int]:
    """Translate a list of text/math segments into one run of cells."""
    if isinstance(segments, str):
        segments = [{"text": segments}]
    has_text = any(s.get("text", "").strip() for s in segments)
    out: list[int] = []
    for seg in segments:
        if "mathml" in seg and seg["mathml"]:
            try:
                cells = list(math_cells(seg["mathml"], math_code))
            except MathUnavailable:
                cells = text_cells(seg.get("text") or "", code)   # degrade gracefully
            else:
                if math_code == "nemeth" and has_text:
                    cells = NEMETH_OPEN + [0] + cells + [0] + NEMETH_CLOSE
            out += cells
        else:
            out += text_cells(seg.get("text", ""), code)
    # collapse double blanks
    clean = []
    for m in out:
        if m == 0 and (not clean or clean[-1] == 0):
            continue
        clean.append(m)
    while clean and clean[-1] == 0:
        clean.pop()
    return clean


def translator(code: str, math_code: str):
    """Callable used by the renderer for plain strings."""
    return lambda text: rich_cells([{"text": text}], code, math_code)
