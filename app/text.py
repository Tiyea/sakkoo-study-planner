"""Shared text normalization (SPEC §12).

Used for EVERY text comparison — titles, topic keywords, lesson numbers.
Display always uses the original string; matching uses normalize().
"""

from __future__ import annotations

import re
import unicodedata

_KASHIDA = "ـ"  # U+0640 tatweel
_ZWNJ = "‌"  # U+200C
_ZWSP = "​"

# Arabic -> Persian letter unification
_CHAR_MAP = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ئ": "ی",
        "ك": "ک",
        "ڪ": "ک",
        "ة": "ه",
        "ۀ": "ه",
        "ؤ": "و",
        "أ": "ا",
        "إ": "ا",
        "ٱ": "ا",
    }
)

# Persian / Arabic-Indic digits -> ASCII
_DIGIT_MAP = str.maketrans(
    {
        "۰": "0",
        "۱": "1",
        "۲": "2",
        "۳": "3",
        "۴": "4",
        "۵": "5",
        "۶": "6",
        "۷": "7",
        "۸": "8",
        "۹": "9",
        "٠": "0",
        "١": "1",
        "٢": "2",
        "٣": "3",
        "٤": "4",
        "٥": "5",
        "٦": "6",
        "٧": "7",
        "٨": "8",
        "٩": "9",
    }
)

_WS_RE = re.compile(r"\s+")


def normalize(text: str | None) -> str:
    """Normalize for comparison: unify letters/digits, drop kashida,
    ZWNJ -> space, collapse whitespace, strip, NFC."""
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text)
    t = t.replace(_KASHIDA, "").replace(_ZWSP, " ").replace(_ZWNJ, " ")
    t = t.translate(_CHAR_MAP).translate(_DIGIT_MAP)
    return _WS_RE.sub(" ", t).strip()


def ascii_digits(text: str | None) -> str:
    """Only digit conversion, for light parsing where spacing matters."""
    return (text or "").translate(_DIGIT_MAP)


def slug_key(text: str | None) -> str:
    """Normalize and also drop all spaces — for 'glued' PDF text like
    'سال12فصل1پارت10' vs 'سال 12 فصل 1 پارت 10'."""
    return normalize(text).replace(" ", "")
