import pytest

from teky.cli import main
from teky.config import REPO_ROOT


def test_render_resume_prints_latex(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    master = REPO_ROOT / "resume/example.yaml"
    monkeypatch.setattr("sys.argv", ["teky", "render-resume", "--master", str(master)])
    main()
    tex = capsys.readouterr().out
    assert tex.startswith(r"\documentclass")
    assert tex.rstrip().endswith(r"\end{document}")
