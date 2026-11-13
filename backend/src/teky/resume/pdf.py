import unicodedata
from collections.abc import Iterable
from pathlib import Path
from typing import IO

from pypdf import PdfReader

from teky.resume.models import TailoredBullet


def page_count(pdf: Path) -> int:
    return len(PdfReader(pdf).pages)


def open_pdf(pdf: Path | IO[bytes]) -> PdfReader:
    """A reader, unlocked when the PDF only has an owner password (which limits editing, not
    reading). One that needs a password to open is left locked, and its pages raise."""
    reader = PdfReader(pdf)
    if reader.is_encrypted:
        reader.decrypt("")
    return reader


def reader_text(reader: PdfReader) -> str:
    return "\n".join(page.extract_text() for page in reader.pages)


def extract_text(pdf: Path | IO[bytes]) -> str:
    return reader_text(open_pdf(pdf))


# Symbols that tell claims apart ("C" from "C++" and "C#", "70" from "70%").
_KEPT_SYMBOLS = frozenset("+#%$")


def normalize_for_match(text: str) -> str:
    # Extraction re-flows lines, splits kerned letters ("F rameworks") and may emit ligature
    # glyphs, so only letters, digits and a few symbols are compared.
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(char for char in folded if char.isalnum() or char in _KEPT_SYMBOLS)


def missing_bullets(pdf_text: str, bullets: Iterable[TailoredBullet]) -> list[TailoredBullet]:
    haystack = normalize_for_match(pdf_text)
    needles = [(bullet, normalize_for_match(bullet.text)) for bullet in bullets]
    found: set[int] = set()
    # Longest first, and each match is used up, so a bullet that is part of another one can't
    # pass on the strength of the longer bullet's text.
    for i, (_, needle) in sorted(enumerate(needles), key=lambda item: -len(item[1][1])):
        if needle and needle in haystack:
            haystack = haystack.replace(needle, "\0", 1)
            found.add(i)
    return [bullet for i, (bullet, _) in enumerate(needles) if i not in found]
