import re
from pathlib import Path

import jinja2
import pytest
from hypothesis import given
from hypothesis import strategies as st

from teky.resume.latex import Tex, latex_escape, latex_url, make_environment


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("R&D", r"R\&D"),
        ("100%", r"100\%"),
        ("$5/month", r"\$5/month"),
        ("C#", r"C\#"),
        ("snake_case", r"snake\_case"),
        ("{json}", r"\{json\}"),
        ("~/bin", r"\textasciitilde{}/bin"),
        ("x^2", r"x\textasciicircum{}2"),
        (r"C:\Users", r"C:\textbackslash{}Users"),
        ("a<b>c", r"a\textless{}b\textgreater{}c"),
        ("a|b", r"a\textbar{}b"),
        ("`cmd`", r"\texttt{cmd}"),
        ("`posix_spawn` and `a&b`", r"\texttt{posix\_spawn} and \texttt{a\&b}"),
        ("`wait`/`read` builtins", r"\texttt{wait}/\texttt{read} builtins"),
        ("a ` b", r"a \textasciigrave{} b"),
        ("``", r"\textasciigrave{}\textasciigrave{}"),
        ("\u2018quoted\u2019", "`quoted'"),
        ("\u201cquoted\u201d", "``quoted''"),
        ("2020\u20132024", "2020--2024"),
        ("fast\u2014really", "fast---really"),
        ("wait\u2026", r"wait\ldots{}"),
        ("New\u00a0York", "New~York"),
        ("caf\u00e9 na\u00efve \u4e2d\u6587", "caf\u00e9 na\u00efve \u4e2d\u6587"),
        ("plain text, 2.3x faster!", "plain text, 2.3x faster!"),
        (r"\textbf{bold}", r"\textbackslash{}textbf\{bold\}"),
        ("\u2265 99.9%, \u2264 2 ms", r"$\geq$ 99.9\%, $\leq$ 2 ms"),
        ("in \u2192 out \u2248 same", r"in $\rightarrow$ out $\approx$ same"),
    ],
)
def test_latex_escape(raw: str, escaped: str) -> None:
    assert latex_escape(raw) == escaped


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("Acme\n\nCorp", "Acme Corp"),
        ("one\r\n\t two\fthree", "one two three"),
        ("a\u2028b\u2029c\x85d", "a b c d"),
        ("x\x00y\x07z\x0b\x1b\x7f!", "xyz !"),
        ("soft\u00adhy\u200bphen\ufeff", "softhyphen"),
        ("private\ue000use", "privateuse"),
    ],
)
def test_whitespace_collapses_and_control_characters_go(raw: str, escaped: str) -> None:
    assert latex_escape(raw) == escaped


def test_backslash_is_escaped_once_not_twice() -> None:
    # A naive sequential replace would escape the braces of \textbackslash{} again.
    assert latex_escape("\\{") == r"\textbackslash{}\{"


def test_none_escapes_to_nothing() -> None:
    assert latex_escape(None) == ""


def test_already_escaped_text_is_left_alone() -> None:
    assert latex_escape(Tex(r"\textbf{x}")) == r"\textbf{x}"


_COMMAND = re.compile(r"\\(?:[a-z]+\{\}|[&%$#_{}])|\$\\[a-z]+\$")
# A `code span` comes out as \texttt{...} around its own escaped text.
_CODE = re.compile(r"\\texttt\{((?:\\[a-z]+\{\}|\\[&%$#_{}]|\$\\[a-z]+\$|[^\\{}])*)\}")


@given(st.text())
def test_escaped_text_has_no_live_special_characters(raw: str) -> None:
    # Strip what the escaper emits on purpose; anything special left over would reach TeX raw.
    remainder = _COMMAND.sub("", _CODE.sub(r"\1", latex_escape(raw)))
    assert not set(remainder) & set("\\&%$#_{}^")


_PLAIN = st.characters(
    exclude_categories=("Cc", "Cf", "Cs", "Co", "Cn", "Zs", "Zl", "Zp"),
    exclude_characters="\\&%$#_{}~^<>|`\u2264\u2265\u2248\u2192",
)


@given(st.text(alphabet=_PLAIN))
def test_text_without_specials_only_changes_typographic_unicode(raw: str) -> None:
    expected = raw
    for char, tex in {
        "\u2018": "`",
        "\u2019": "'",
        "\u201c": "``",
        "\u201d": "''",
        "\u2013": "--",
        "\u2014": "---",
        "\u2026": r"\ldots{}",
    }.items():
        expected = expected.replace(char, tex)
    assert latex_escape(raw) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/someone", "https://github.com/someone"),
        ("https://example.com/a?b=1&c=2", r"https://example.com/a?b=1\&c=2"),
        ("https://example.com/page#section", r"https://example.com/page\#section"),
        ("https://example.com/a%20b", r"https://example.com/a\%20b"),
        ("https://example.com/a b", r"https://example.com/a\%20b"),
        ("https://example.com/{x}\\y", r"https://example.com/\%7Bx\%7D\%5Cy"),
        ("https://example.com/~me_too", "https://example.com/~me_too"),
    ],
)
def test_latex_url(url: str, expected: str) -> None:
    assert latex_url(url) == expected


def env_for(tmp_path: Path, source: str) -> str:
    (tmp_path / "t.tex.j2").write_text(source)
    return (
        make_environment(tmp_path)
        .get_template("t.tex.j2")
        .render(name="R&D_team", url="https://x.com/#a", items=["50%", "$1"])
    )


def test_template_variables_are_escaped_automatically(tmp_path: Path) -> None:
    assert env_for(tmp_path, r"\textbf{((( name )))}") == r"\textbf{R\&D\_team}"


def test_filter_output_is_escaped_too(tmp_path: Path) -> None:
    assert env_for(tmp_path, r"((( items | join(', ') )))") == r"50\%, \$1"


def test_url_filter_output_is_not_escaped_again(tmp_path: Path) -> None:
    assert env_for(tmp_path, r"\href{((( url | url )))}{x}") == r"\href{https://x.com/\#a}{x}"


def test_latex_braces_and_comments_pass_through(tmp_path: Path) -> None:
    source = "((= not output =))\\section{Skills} % {{ jinja-looking }} {% raw %}\n"
    assert env_for(tmp_path, source) == "\\section{Skills} % {{ jinja-looking }} {% raw %}\n"


def test_block_delimiters(tmp_path: Path) -> None:
    source = "((* for item in items *))\n\\item ((( item )))\n((* endfor *))\n"
    assert env_for(tmp_path, source) == "\\item 50\\%\n\\item \\$1\n"


def test_undefined_variables_fail_loudly(tmp_path: Path) -> None:
    with pytest.raises(jinja2.UndefinedError, match="nope"):
        env_for(tmp_path, "((( nope )))")
