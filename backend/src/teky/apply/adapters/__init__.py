from teky.apply.adapters.base import (
    POSTING_CLOSED,
    WORKDAY_ACCOUNT,
    Adapter,
    FieldFill,
    FillReport,
    Pace,
    SubmitResult,
)
from teky.apply.adapters.boards import AshbyAdapter, GreenhouseAdapter, LeverAdapter
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.adapters.workday import Accounts, WorkdayAdapter
from teky.apply.browser import pause

__all__ = [
    "POSTING_CLOSED",
    "WORKDAY_ACCOUNT",
    "Accounts",
    "Adapter",
    "AshbyAdapter",
    "FieldFill",
    "FillReport",
    "GenericAdapter",
    "GreenhouseAdapter",
    "LeverAdapter",
    "SubmitResult",
    "WorkdayAdapter",
    "adapter_for",
]

_BOARDS: tuple[type[GenericAdapter], ...] = (
    GreenhouseAdapter,
    LeverAdapter,
    AshbyAdapter,
)


def adapter_for(url: str, *, pace: Pace = pause, accounts: Accounts | None = None) -> Adapter:
    """The adapter for the board hosting `url`, or the generic one for anything else.
    `accounts` is where Workday accounts are kept; without it Workday stops at its sign-in."""
    if WorkdayAdapter.matches(url):
        return WorkdayAdapter(pace=pace, accounts=accounts)
    board = next((b for b in _BOARDS if b.matches(url)), GenericAdapter)
    return board(pace=pace)
