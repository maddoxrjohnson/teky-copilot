import pytest
from playwright.async_api import Page

from teky.apply.adapters import WorkdayAdapter, adapter_for
from teky.apply.adapters.base import FillError
from teky.apply.adapters.workday import _date_text, tenant_key
from teky.apply.adapters.workday_account import ALREADY_APPLIED


@pytest.mark.parametrize(
    ("url", "tenant"),
    [
        (
            "https://cvshealth.wd1.myworkdayjobs.com/en-US/CVS_Health_Careers/job/X_R1066830",
            "cvshealth.wd1.myworkdayjobs.com",
        ),
        ("https://Acme.wd5.myworkdayjobs.com/External/job/Y", "acme.wd5.myworkdayjobs.com"),
        (
            "https://wd3.myworkdaysite.com/recruiting/Initech/Careers/job/Z",
            "wd3.myworkdaysite.com/initech",
        ),
        (
            "https://acme.wd1.myworkdaysite.com/en-US/recruiting/acme/Careers",
            "acme.wd1.myworkdaysite.com",
        ),
    ],
)
def test_an_account_belongs_to_the_tenant(url: str, tenant: str) -> None:
    assert tenant_key(url) == tenant


@pytest.mark.parametrize(
    ("value", "parts", "shown"),
    [
        ("2026-06-01", ["Month", "Day", "Year"], "06/01/2026"),
        ("2026-06-01", ["Month", "Year"], "06/2026"),
        ("05/2024", ["Month", "Year"], "05/2024"),
        ("5/3/2024", ["Month", "Day", "Year"], "05/03/2024"),
        ("May 2024", ["Month", "Year"], "05/2024"),
        ("June 1, 2026", ["Month", "Day", "Year"], "06/01/2026"),
        ("2024", ["Year"], "2024"),
    ],
)
def test_dates_go_into_workdays_boxes(value: str, parts: list[str], shown: str) -> None:
    assert _date_text(value, parts) == shown


@pytest.mark.parametrize(
    ("value", "parts"),
    [("05/2024", ["Month", "Day", "Year"]), ("soon", ["Year"]), ("2024-13-01", ["Month", "Year"])],
)
def test_dates_workday_cant_take(value: str, parts: list[str]) -> None:
    with pytest.raises(FillError):
        _date_text(value, parts)


def test_workday_gets_the_account_store() -> None:
    store = object()
    adapter = adapter_for(
        "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/E_R1", accounts=store
    )  # type: ignore[arg-type]
    assert isinstance(adapter, WorkdayAdapter)
    assert adapter.accounts is store


@pytest.mark.browser
@pytest.mark.parametrize(
    ("body", "applied"),
    [
        (
            '<div data-automation-id="alreadyApplied"><p>You\'ve already applied for this job.</p>'
            "</div>",
            True,
        ),
        (
            '<div data-automation-id="formField-q1"><label for=q>Have you already applied to '
            "Acme Robotics in the last six months?</label><button id=q type=button "
            "aria-haspopup=listbox>Select One</button></div>",
            False,
        ),
        (
            "<fieldset><legend><label>Have you already applied for this role?</label></legend>"
            "<input type=radio name=r id=y><label for=y>Yes</label></fieldset>",
            False,
        ),
    ],
)
async def test_only_the_page_itself_saying_so_is_already_applied(
    page: Page, body: str, applied: bool
) -> None:
    await page.set_content(body)
    blockers = await WorkdayAdapter().detect_blockers(page)
    assert (ALREADY_APPLIED in blockers) is applied
