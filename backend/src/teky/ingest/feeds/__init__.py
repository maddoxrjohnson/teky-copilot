from teky.ingest.feeds import jobicy, jobright, simplify, speedyapply, zapply
from teky.ingest.feeds.base import Feed, Fetched

# By the name preferences.discovery.feeds uses.
FEEDS: dict[str, Feed] = {
    feed.name: feed
    for feed in (
        simplify.NEW_GRAD,
        simplify.INTERNSHIPS,
        speedyapply.NEW_GRAD,
        speedyapply.INTERNSHIPS,
        zapply.NEW_GRAD,
        zapply.INTERNSHIPS,
        simplify.VANSH_NEW_GRAD,
        simplify.VANSH_INTERNSHIPS,
        jobright.BUSINESS_ANALYST,
        jobright.CONSULTANT,
        jobright.BUSINESS_ANALYST_INTERNSHIPS,
        jobright.CONSULTANT_INTERNSHIPS,
        jobicy.JOBICY,
    )
}

__all__ = ["FEEDS", "Feed", "Fetched"]
