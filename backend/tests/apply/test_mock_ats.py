from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from tests.apply.mock_ats import MockATS


def test_a_capture_is_served_page_by_page_in_order(ats: MockATS, tmp_path: Path) -> None:
    ats.captures = tmp_path
    (tmp_path / "acme").mkdir()
    for n in (1, 2, 10):
        (tmp_path / "acme" / f"page-{n}.html").write_text(f"<p>step {n}</p>")
    (tmp_path / "acme" / "page-2.frame-1.html").write_text("<input id=first>")
    (tmp_path / "acme" / "fields.json").write_text("{}")

    urls = ats.capture_pages("acme")

    assert urls == [ats.url(f"capture/acme/page-{n}") for n in (1, 2, 10)]
    with urlopen(urls[2]) as response:
        assert response.read() == b"<p>step 10</p>"
        assert response.headers["Content-Type"].startswith("text/html")
    # A captured iframe points at its file by a path relative to its page.
    with urlopen(ats.url("capture/acme/page-2.frame-1.html")) as response:
        assert response.read() == b"<input id=first>"
    with pytest.raises(HTTPError):
        urlopen(ats.url("capture/../acme/page-1"))
