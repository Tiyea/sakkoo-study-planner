"""Normalization tests — SPEC §12 requires these exact behaviors."""

from __future__ import annotations

from app.text import ascii_digits, normalize, slug_key


def test_kashida_removed():
    assert normalize("مثلثـــات") == "مثلثات"
    assert normalize("مفاهیــم") == "مفاهیم"


def test_arabic_to_persian_letters():
    assert normalize("يك") == "یک"
    assert normalize("علي") == "علی"


def test_persian_digits_to_ascii():
    assert ascii_digits("سال ۱۲ فصل ۱ پارت ۱۰") == "سال 12 فصل 1 پارت 10"
    assert normalize("پارت۹و۱") == "پارت9و1"


def test_zwnj_treated_as_space():
    assert normalize("سلام‌و درود") == "سلام و درود"


def test_glued_slug_matching():
    assert slug_key("سال12فصل1پارت10") == slug_key("سال ۱۲ فصل ۱ پارت ۱۰")


def test_whitespace_collapse_and_nfc():
    assert normalize("  a \t b\n c ") == "a b c"
    assert normalize(None) == ""
