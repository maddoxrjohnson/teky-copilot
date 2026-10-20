from typing import Protocol

from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers import handshake, hiringcafe, indeed, linkedin


class AlertParser(Protocol):
    SOURCE: JobSource

    def detect(self, message: MailMessage) -> bool: ...
    def job_id(self, url: str) -> str | None: ...
    def canonical_url(self, external_id: str) -> str: ...
    def parse(self, message: MailMessage) -> list[JobPosting]: ...


PARSERS: tuple[AlertParser, ...] = (linkedin, handshake, indeed, hiringcafe)


def parser_for(message: MailMessage) -> AlertParser | None:
    return next((parser for parser in PARSERS if parser.detect(message)), None)
