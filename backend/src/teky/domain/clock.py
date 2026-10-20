from datetime import datetime
from zoneinfo import ZoneInfo


def day_start(now: datetime, zone: ZoneInfo) -> datetime:
    """Local midnight in the user's time zone, where every daily cap and the digest reset."""
    return now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
