import hashlib
import re
from datetime import datetime

from selectolax.lexbor import LexborHTMLParser

from teky.ingest.feeds.readme import ReadmeFeed, Row, posted_at
from teky.ingest.parsers.common import clean

# The repo builds these from its own database, which it doesn't publish; the README tables
# list only open jobs.
RAW = "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/{path}"
# "San Francisco, CA +1": the other places aren't listed.
_MORE_PLACES = re.compile(r"\s*\+\d+$")


def _row(cells: dict[str, str], now: datetime) -> Row | None:
    company = _text(cells.get("company", ""))
    title = _text(cells.get("position", ""))
    links = [a.attributes.get("href") for a in LexborHTMLParser(cells["posting"]).css("a[href]")]
    link = next((href for href in links if href), None)
    if not (company and title and link):
        return None
    location = _MORE_PLACES.sub("", _text(cells.get("location", ""))) or None
    # The list gives no id.
    key = hashlib.sha1(f"{company}\n{title}\n{link}".encode()).hexdigest()[:16]
    return Row(key, company, title, link, location, posted_at(cells.get("age", ""), now))


def _text(cell: str) -> str:
    return clean(LexborHTMLParser(cell).text()) if cell else ""


NEW_GRAD = ReadmeFeed("speedyapply_new_grad", RAW.format(path="NEW_GRAD_USA.md"), _row, "posting")
INTERNSHIPS = ReadmeFeed(
    "speedyapply_internships", RAW.format(path="README.md"), _row, "posting", internships=True
)
