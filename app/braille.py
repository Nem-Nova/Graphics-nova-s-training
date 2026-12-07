"""Braille translation for labels and text, in the code the customer chose.

Text: UEB contracted (grade 2) or UEB uncontracted (grade 1) via liblouis.
Math: UEB technical or Nemeth via MathCAT (the mathcat-cli helper binary).
A "rich" string is a list of segments: {"text": "..."} or {"mathml": "<math>...</math>"}.
"""
from __future__ import annotations
import os, subprocess, functools
import louis

from engine.tactile import BRL_ASCII

# Text codes: English UEB first, then every 6-dot literary table in liblouis that checked out (8-dot-only
# tables such as Japanese kantenji, Romanian or Bulgarian are left out: standard embossers print 6 dots).
LANGUAGES = [
    ("ueb2", "en-ueb-g2.ctb", "UEB contracted (grade 2)"),
    ("ueb1", "en-ueb-g1.ctb", "UEB uncontracted (grade 1)"),
    ("am", "ethio-g1.ctb", "Amharic"),
    ("ar1", "ar-ar-g1.utb", "Arabic (uncontracted)"),
    ("ar2", "ar-ar-g2.ctb", "Arabic (contracted)"),
    ("my", "my-g1.utb", "Burmese"),
    ("yue", "zh-hk.ctb", "Cantonese (Hong Kong)"),
    ("zh", "zh-chn.ctb", "Chinese Mandarin (mainland China)"),
    ("zhtw", "zh-tw.ctb", "Chinese Mandarin (Taiwan)"),
    ("hr", "hr-g1.ctb", "Croatian"),
    ("cs", "cs-g1.ctb", "Czech"),
    ("da", "da-dk-g16.ctb", "Danish"),
    ("nl", "nl-NL-g0.utb", "Dutch"),
    ("fil", "fil-g2.ctb", "Filipino (contracted)"),
    ("fi", "fi.utb", "Finnish"),
    ("fr1", "fr-bfu-comp6.utb", "French (uncontracted, intégral)"),
    ("fr2", "fr-bfu-g2.ctb", "French (contracted, abrégé)"),
    ("de0", "de-g0.utb", "German (Basisschrift)"),
    ("de1", "de-g1.ctb", "German (Vollschrift)"),
    ("de2", "de-g2.ctb", "German (Kurzschrift)"),
    ("el", "el.ctb", "Greek (modern)"),
    ("gu", "gu-in-g1.utb", "Gujarati"),
    ("haw", "haw-us-g1.ctb", "Hawaiian"),
    ("he", "he-IL.utb", "Hebrew"),
    ("hi", "hi-in-g1.utb", "Hindi"),
    ("hu", "hu-hu-g1.ctb", "Hungarian"),
    ("ga", "ga-g1.utb", "Irish"),
    ("it", "it-it-comp6.utb", "Italian"),
    ("kk", "kk.utb", "Kazakh"),
    ("km", "km-g1.utb", "Khmer"),
    ("ko1", "ko-g1.ctb", "Korean (uncontracted)"),
    ("ko2", "ko-g2.ctb", "Korean (contracted)"),
    ("lv", "Lv-Lv-g1.utb", "Latvian"),
    ("ml", "ml-in-g1.utb", "Malayalam"),
    ("mn", "mn-MN-g1.utb", "Mongolian"),
    ("ne", "ne.ctb", "Nepali"),
    ("no", "no-no-g1.ctb", "Norwegian"),
    ("fa", "fa-ir-g1.utb", "Persian (Farsi)"),
    ("pl", "Pl-Pl-g1.utb", "Polish"),
    ("pt1", "pt-pt-g1.utb", "Portuguese (uncontracted)"),
    ("pt2", "pt-pt-g2.ctb", "Portuguese (contracted)"),
    ("pa", "pu-in-g1.utb", "Punjabi (Gurmukhi)"),
    ("ru", "ru-litbrl.ctb", "Russian"),
    ("sr", "sr-g1.ctb", "Serbian"),
    ("sk", "sk-g1.ctb", "Slovak"),
    ("sl", "sl-si-g1.utb", "Slovenian"),
    ("es1", "es-g1.ctb", "Spanish (uncontracted)"),
    ("es2", "es-g2.ctb", "Spanish (contracted)"),
    ("sw", "sw-ke-g1.utb", "Swahili"),
    ("sv", "sv-g1.ctb", "Swedish"),
    ("ta", "ta-ta-g1.ctb", "Tamil"),
    ("te", "te-in-g1.utb", "Telugu"),
    ("th", "th-g0.utb", "Thai"),
    ("tr", "tr-g1.ctb", "Turkish"),
    ("uk", "uk.utb", "Ukrainian"),
    ("ur", "ur-pk-g1.utb", "Urdu"),
    ("uz", "uz-g1.utb", "Uzbek"),
    ("vi", "vi-vn-g1.ctb", "Vietnamese"),
    ("cy", "cy-cy-g1.utb", "Welsh"),
]
TEXT_TABLES = {k: t for k, t, _ in LANGUAGES}
TEXT_NAMES = {k: n for k, _, n in LANGUAGES}
ENGLISH_CODES = ("ueb2", "ueb1")
_MODE = louis.dotsIO | louis.ucBrl            # braille as Unicode dots: the same for every table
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


@functools.lru_cache(maxsize=50000)
def char_ok(ch: str, code: str = "ueb2") -> bool:
    """Can this braille code write the character? Characters a table doesn't know come out of liblouis as
    an escape code (\\x0434\\: seven cells of noise), and some tables need dots 7-8 for them."""
    if ch.isspace() or (ch.isascii() and code in ENGLISH_CODES):
        return True
    t = TEXT_TABLES[code]
    try:
        out = louis.translateString([t], ch, mode=_MODE)
        esc = louis.translateString([t], "\\x%04x\\" % ord(ch), mode=_MODE)
    except Exception:
        return False
    for c in out:
        if 0x2800 <= ord(c) <= 0x28FF:
            if (ord(c) - 0x2800) & 0xC0:
                return False
        elif not c.isspace():
            return False
    return out != esc


def unsupported_chars(text: str, code: str = "ueb2") -> set[str]:
    return {ch for ch in set(text) if not char_ok(ch, code)}


def text_cells(text: str, code: str = "ueb2") -> list[int]:
    bad = unsupported_chars(text, code)
    if bad:
        text = " ".join("".join(ch for ch in text if ch not in bad).split())
    if not text.strip():
        return [0] if text else []
    lead = [0] if text[:1].isspace() else []
    trail = [0] if text[-1:].isspace() else []
    out = louis.translateString([TEXT_TABLES[code]], text.strip(), mode=_MODE)
    return lead + _uni_cells(out) + trail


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


NO_SPACE_BEFORE = tuple(",.;:!?)]}%'\u2019\u201d")
NO_SPACE_AFTER = tuple("([{$\u2018\u201c/-")


def _seg_plain(seg):
    import re as _re
    t = seg.get("text") or ""
    if not t.strip() and seg.get("mathml"):
        t = _re.sub(r"<[^>]+>", "", seg["mathml"])
    return t


def needs_space(prev, nxt) -> bool:
    """Whether a space belongs between two segments. The model splits running text into word and math pieces
    and leaves the spaces between them to chance ("where", m, "is the mass"); readers need them."""
    a, b = _seg_plain(prev), _seg_plain(nxt)
    if not a or not b or a[-1].isspace() or b[0].isspace():
        return False
    return not (b.startswith(NO_SPACE_BEFORE) or a.endswith(NO_SPACE_AFTER))


def rich_cells(segments, code: str = "ueb2", math_code: str = "ueb") -> list[int]:
    """Translate a list of text/math segments into one run of cells."""
    if isinstance(segments, str):
        segments = [{"text": segments}]
    has_text = any(s.get("text", "").strip() for s in segments)
    out: list[int] = []
    for i, seg in enumerate(segments):
        if i and needs_space(segments[i - 1], seg):
            out.append(0)
        if "mathml" in seg and seg["mathml"]:
            try:
                cells = list(math_cells(seg["mathml"], math_code))
            except MathUnavailable:
                import re as _re                                  # degrade gracefully: the math as plain text
                cells = text_cells(seg.get("text") or _re.sub(r"<[^>]+>", "", seg["mathml"]), code)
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
