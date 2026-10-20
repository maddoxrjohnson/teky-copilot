import re
import unicodedata
from pathlib import Path
from urllib.parse import quote

import jinja2

from teky.resume.models import CODE_SPAN

_SPECIALS = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    "<": r"\textless{}",
    ">": r"\textgreater{}",
    "|": r"\textbar{}",
    # A literal backtick would pair with a neighbour into a TeX ligature (`` or !` or ?`).
    "`": r"\textasciigrave{}",
    "\u2018": "`",
    "\u2019": "'",
    "\u201c": "``",
    "\u201d": "''",
    "\u2013": "--",
    "\u2014": "---",
    "\u2026": r"\ldots{}",
    "\u00a0": "~",
    # Latin Modern has no glyphs for these outside math mode.
    "\u2264": r"$\leq$",
    "\u2265": r"$\geq$",
    "\u2248": r"$\approx$",
    "\u2192": r"$\rightarrow$",
}

# A blank line would end the paragraph mid-argument (\textbf{...}, \href{...}{...}) and break
# the compile, and TeX rejects control characters outright.
_WHITESPACE = re.compile(r"[^\S\u00a0]+")


def _printable(char: str) -> bool:
    return unicodedata.category(char) not in ("Cc", "Cf", "Cs", "Co", "Cn")


_URL_SAFE = ":/?#[]@!$&'()*+,;=%-._~"


class Tex(str):
    __slots__ = ()


def _escape(text: str) -> str:
    return "".join(_SPECIALS.get(char, char) for char in text if _printable(char))


def latex_escape(value: object) -> Tex:
    if isinstance(value, Tex):
        return value
    if value is None:
        return Tex()
    text = _WHITESPACE.sub(" ", str(value))
    pieces = CODE_SPAN.split(text)
    # split() leaves the code spans at the odd indexes.
    return Tex(
        "".join(
            rf"\texttt{{{_escape(piece)}}}" if i % 2 else _escape(piece)
            for i, piece in enumerate(pieces)
        )
    )


def latex_url(url: str) -> Tex:
    # hyperref reads \href targets almost verbatim; only % and # still need a backslash, and &
    # too when the link sits in a tabular cell, where it would end the cell.
    encoded = quote(url, safe=_URL_SAFE)
    return Tex(encoded.replace("%", r"\%").replace("#", r"\#").replace("&", r"\&"))


def make_environment(template_dir: Path) -> jinja2.Environment:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(template_dir),
        block_start_string="((*",
        block_end_string="*))",
        variable_start_string="(((",
        variable_end_string=")))",
        comment_start_string="((=",
        comment_end_string="=))",
        finalize=latex_escape,
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        autoescape=False,
    )
    env.filters["url"] = latex_url
    env.filters["raw"] = Tex
    return env
