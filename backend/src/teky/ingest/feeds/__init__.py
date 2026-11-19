from teky.ingest.feeds.base import Feed, Fetched
from teky.ingest.feeds.simplify import INTERNSHIPS, NEW_GRAD

# By the name preferences.discovery.feeds uses.
FEEDS: dict[str, Feed] = {feed.name: feed for feed in (NEW_GRAD, INTERNSHIPS)}

__all__ = ["FEEDS", "Feed", "Fetched"]
