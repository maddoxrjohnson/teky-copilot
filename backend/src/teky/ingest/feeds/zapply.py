import re
from datetime import datetime

from teky.ingest.feeds.readme import ReadmeFeed, Row, posted_at
from teky.ingest.parsers.common import clean

# The repos keep no data file, only the README, which lists the newest jobs of each kind.
RAW = "https://raw.githubusercontent.com/zapplyjobs/{repo}/main/README.md"
_LINK = re.compile(r"\]\((https://[^)\s]+)\)")
# zapply.jobs/l/d/<ats>-<board>-<job id> redirects to the job. Only these ATSs' links can be
# rebuilt from it; SmartRecruiters ones too, but a Workday one lacks the tenant's host.
_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# The id after the slug is anchored, so the slug itself may hold hyphens, dots and capitals.
_SLUG_CHARS = "[A-Za-z0-9][A-Za-z0-9._-]*"
_ON_ATS = {
    "greenhouse": (
        re.compile(r"^greenhouse-([a-z0-9]+)-(\d+)$"),
        "https://job-boards.greenhouse.io/{}/jobs/{}",
    ),
    "lever": (re.compile(f"^lever-({_SLUG_CHARS})-({_UUID})$"), "https://jobs.lever.co/{}/{}"),
    "ashby": (re.compile(f"^ashby-({_SLUG_CHARS})-({_UUID})$"), "https://jobs.ashbyhq.com/{}/{}"),
    "sr": (
        re.compile(rf"^sr-({_SLUG_CHARS})-(\d+)$"),
        "https://jobs.smartrecruiters.com/{}/{}",
    ),
}
_SLUG = re.compile(r"^https://(?:www\.)?zapply\.jobs/l/d/([^/?#]+)")
_ESCAPED = re.compile(r"\\(.)")


def _row(cells: dict[str, str], now: datetime) -> Row | None:
    company = _text(cells.get("company", "").replace("*", ""))
    title = _text(cells.get("role", ""))
    link = _LINK.search(cells["apply"])
    slug = _SLUG.match(link[1]) if link else None
    if not (company and title and link and slug):
        return None
    location = _text(cells.get("location", "")) or None
    return Row(
        slug[1],
        company,
        title,
        link[1],
        location,
        posted_at(cells.get("posted", ""), now),
        apply_url=_ats_link(slug[1]),
    )


def _text(cell: str) -> str:
    return clean(_ESCAPED.sub(r"\1", cell))


def _ats_link(slug: str) -> str | None:
    known = _ON_ATS.get(slug.split("-", 1)[0])
    if known is None or (match := known[0].match(slug)) is None:
        return None
    return known[1].format(*match.groups())


NEW_GRAD = ReadmeFeed("zapply_new_grad", RAW.format(repo="New-Grad-Jobs-2027"), _row, "apply")
INTERNSHIPS = ReadmeFeed(
    "zapply_internships", RAW.format(repo="Internships-2027"), _row, "apply", internships=True
)
