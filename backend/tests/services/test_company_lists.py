import pytest

from teky.ats.clients import POLLED
from teky.ats.workday import Tenant
from teky.domain.enums import AtsProvider
from teky.services import company_lists
from teky.services.company_lists import ListedFirm, companies_from_lists

ACME = ListedFirm("Acme Robotics", AtsProvider.GREENHOUSE, "acmerobotics")
GLOBEX = ListedFirm("Globex Corp", AtsProvider.LEVER, "globex")


def test_companies_from_lists_dedupes_across_lists_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        company_lists,
        "COMPANY_LISTS",
        {
            "first": (ACME, GLOBEX),
            "second": (ListedFirm("Acme Again", AtsProvider.GREENHOUSE, "AcmeRobotics"), GLOBEX),
        },
    )

    assert companies_from_lists(["second", "first"]) == [
        ListedFirm("Acme Again", AtsProvider.GREENHOUSE, "AcmeRobotics"),
        GLOBEX,
    ]


def test_companies_from_lists_skips_unknown_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_lists, "COMPANY_LISTS", {"first": (ACME,)})

    assert companies_from_lists(["no_such_list", "first"]) == [ACME]


def test_swe_ai_list_is_known_with_unique_polled_boards() -> None:
    # The raw list, since companies_from_lists drops duplicates itself.
    firms = company_lists.COMPANY_LISTS["swe_ai"]

    assert len(firms) >= 40
    assert all(firm.provider in POLLED for firm in firms)
    keys = [(firm.provider, firm.slug.lower()) for firm in firms]
    assert len(set(keys)) == len(keys)
    partners = {
        (f.provider, f.slug.lower()) for f in companies_from_lists(["implementation_partners"])
    }
    assert not partners & set(keys)


def test_implementation_partners_list_has_unique_polled_boards() -> None:
    firms = company_lists.COMPANY_LISTS["implementation_partners"]

    assert len(firms) >= 12
    assert all(firm.provider in POLLED for firm in firms)
    workday = [firm for firm in firms if firm.provider == AtsProvider.WORKDAY]
    assert workday
    for firm in workday:
        Tenant.parse(firm.slug)
    keys = [(firm.provider, firm.slug.lower()) for firm in firms]
    assert len(set(keys)) == len(keys)
    swe_ai = {(f.provider, f.slug.lower()) for f in company_lists.COMPANY_LISTS["swe_ai"]}
    assert not swe_ai & set(keys)
