import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from teky.services.applying import filling
from teky.services.applying.target import _Target

COMPANY = "https://careers.acme-robotics.example/jobs?gh_jid=1"
HOSTED = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1"


@dataclass
class _Site:
    url: str
    hosted_form: str | None = HOSTED


class _Adapter:
    def __init__(self, fails: dict[str, Exception]) -> None:
        self.fails = fails
        self.opened: list[str] = []

    async def open(self, page: Any, url: str) -> None:
        self.opened.append(url)
        if url in self.fails:
            raise self.fails[url]

    async def email_check(self, page: Any) -> None:
        return None


def _goto(code: str, url: str = COMPANY) -> PlaywrightError:
    return PlaywrightError(f"Page.goto: {code} at {url}")


TIMEOUT = PlaywrightTimeoutError("Page.goto: Timeout 30000ms exceeded.")


async def _open(fails: dict[str, Exception]) -> tuple[Any, _Adapter]:
    adapter = _Adapter(fails)
    result = await filling._open_target(
        lambda url: cast(Any, adapter),
        AsyncMock(),
        cast(_Target, _Site(COMPANY)),
        None,
        cast(Any, None),
    )
    return result, adapter


@pytest.mark.parametrize(
    "error",
    [
        _goto("net::ERR_BLOCKED_BY_CLIENT"),
        _goto("net::ERR_ADDRESS_UNREACHABLE"),
        TIMEOUT,
        PlaywrightError("Target page, context or browser has been closed"),
    ],
    ids=["blocked", "private", "timeout", "closed"],
)
async def test_open_target_does_not_fall_back_on_a_guard_abort_a_timeout_or_a_non_network_error(
    error: PlaywrightError,
) -> None:
    adapter = _Adapter({COMPANY: error})
    with pytest.raises(PlaywrightError) as raised:
        await filling._open_target(
            lambda url: cast(Any, adapter),
            AsyncMock(),
            cast(_Target, _Site(COMPANY)),
            None,
            cast(Any, None),
        )

    assert raised.value is error
    assert adapter.opened == [COMPANY]


async def test_open_target_falls_back_on_a_refused_company_page() -> None:
    _, adapter = await _open({COMPANY: _goto("net::ERR_HTTP2_PROTOCOL_ERROR")})

    assert adapter.opened == [COMPANY, HOSTED]


@pytest.mark.parametrize(
    "error",
    [TIMEOUT, _goto("net::ERR_BLOCKED_BY_CLIENT", HOSTED)],
    ids=["timeout", "blocked"],
)
async def test_open_target_hosted_form_timeout_or_guard_abort_is_not_called_refused(
    error: PlaywrightError,
) -> None:
    with pytest.raises(PlaywrightError) as raised:
        await _open({COMPANY: _goto("net::ERR_CONNECTION_RESET"), HOSTED: error})

    assert raised.value is error


async def test_open_target_hosted_form_refused_is_site_refused() -> None:
    with pytest.raises(filling.SiteRefused) as raised:
        await _open(
            {
                COMPANY: _goto("net::ERR_CONNECTION_RESET"),
                HOSTED: _goto("net::ERR_CONNECTION_REFUSED", HOSTED),
            }
        )

    assert str(raised.value) == filling.SITE_REFUSED


async def test_waiting_for_an_emailed_code_isnt_counted_against_the_pages_deadline() -> None:
    async def slow(tenant: str, since: datetime, *, company: str = "", **_: object) -> str | None:
        await asyncio.sleep(0.3)
        return company

    loop = asyncio.get_running_loop()
    async with asyncio.timeout(0.2) as deadline:
        mail = filling._job_mail(slow, "Acme Robotics", deadline)
        assert mail is not None
        assert await mail("acme.fa.us2.oraclecloud.com", datetime.now(UTC)) == "Acme Robotics"
        # The 0.3 s wait didn't fire the deadline, and is given back: nearly all 0.2 s is left.
        assert 0.1 < (deadline.when() or 0) - loop.time() <= 0.2


async def test_waiting_for_an_emailed_code_pushes_the_outer_backstop_back_too() -> None:
    async def slow(tenant: str, since: datetime, **_: object) -> str | None:
        await asyncio.sleep(0.3)
        return "123456"

    loop = asyncio.get_running_loop()
    async with (
        asyncio.timeout(0.25) as backstop,
        filling.mail_pushes_back(backstop),
        asyncio.timeout(0.2) as deadline,
    ):
        mail = filling._job_mail(slow, "Acme Robotics", deadline)
        assert mail is not None
        assert await mail("acme.fa.us2.oraclecloud.com", datetime.now(UTC)) == "123456"
        assert 0.15 < (backstop.when() or 0) - loop.time() <= 0.25
