import pytest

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
