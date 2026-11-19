import hashlib
import re
from datetime import UTC, datetime, timedelta

from teky.ingest.feeds.readme import ReadmeFeed, Row
from teky.ingest.parsers.common import clean

# The repos keep no data file, only the README, rebuilt daily with the last 7 days' jobs.
RAW = "https://raw.githubusercontent.com/jobright-ai/{repo}/master/README.md"
# Its dates are whole days and a job can be listed a day or two after the date it shows, so
# each read looks at the whole list; jobs already in are skipped by id.
LOOKBACK = timedelta(days=8)
# "**[Business Analyst](https://jobright.ai/jobs/info/<id>?utm_...)**"
_LINKED = re.compile(r"^\**\[(.+)\]\((https?://[^)\s]+)\)\**$")
_JOBRIGHT_ID = re.compile(r"^https://(?:www\.)?jobright\.ai/jobs/info/([0-9a-z]+)")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_DAY = re.compile(r"^([a-z]{3})[a-z]*\.?\s+(\d{1,2})$")


def _row(cells: dict[str, str], now: datetime) -> Row | None:
    company = _name(cells.get("company", ""))
    linked = _LINKED.match(cells["job title"].strip())
    if not (company and linked):
        return None
    title, link = clean(linked[1]), linked[2]
    # Its links go to jobright's own page; a row naming the job's own page is taken as is.
    own = _JOBRIGHT_ID.match(link)
    key = own[1] if own else hashlib.sha1(f"{company}\n{title}\n{link}".encode()).hexdigest()[:16]
    return Row(
        key,
        company,
        title,
        link,
        clean(cells.get("location", "")) or None,
        _posted(cells.get("date posted", ""), now),
        work_model=clean(cells.get("work model", "")) or None,
    )


def _name(cell: str) -> str:
    linked = _LINKED.match(cell.strip())
    return clean(linked[1] if linked else cell.replace("*", ""))


def _posted(text: str, now: datetime) -> datetime | None:
    """A date such as "Nov 18", in the latest year that doesn't put it past tomorrow."""
    match = _MONTH_DAY.match(clean(text).lower())
    if match is None or match[1] not in _MONTHS:
        return None
    month, day = _MONTHS.index(match[1]) + 1, int(match[2])
    for year in (now.year + 1, now.year, now.year - 1):
        try:
            when = datetime(year, month, day, tzinfo=UTC)
        except ValueError:
            continue
        if when <= now + timedelta(days=1):
            return when
    return None


def _feed(name: str, repo: str, *, internships: bool = False) -> ReadmeFeed:
    return ReadmeFeed(
        name, RAW.format(repo=repo), _row, "job title", internships=internships, lookback=LOOKBACK
    )


BUSINESS_ANALYST = _feed("jobright_business_analyst", "2026-Business-Analyst-New-Grad")
CONSULTANT = _feed("jobright_consultant", "2026-Consultant-New-Grad")
BUSINESS_ANALYST_INTERNSHIPS = _feed(
    "jobright_business_analyst_internships", "2026-Business-Analyst-Internship", internships=True
)
CONSULTANT_INTERNSHIPS = _feed(
    "jobright_consultant_internships", "2026-Consultant-Internship", internships=True
)
