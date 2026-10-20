from enum import IntEnum


class Lock(IntEnum):
    """Postgres advisory lock keys. Session and transaction locks share one key space, so every
    key Teky takes lives here, where a clash shows."""

    INGEST_RUN = 0x7E4B_0001
    APPLY_DAILY_CAP = 0x7E4B_0002
    SEND_CAP = 0x7E4B_0003
