from teky.apply.adapters.base import (
    POSTING_CLOSED,
    Adapter,
    FieldFill,
    FillReport,
    Pace,
    SubmitResult,
)
from teky.apply.adapters.boards import AshbyAdapter, GreenhouseAdapter, LeverAdapter
from teky.apply.adapters.eightfold import EightfoldAdapter
from teky.apply.adapters.embedded import FramedAdapter
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.adapters.ibm import IbmAdapter, SignIns
from teky.apply.adapters.icims import IcimsAdapter
from teky.apply.adapters.oracle import OracleAdapter
from teky.apply.adapters.taleo import TaleoAdapter
from teky.apply.adapters.workday import Accounts, WorkdayAdapter
from teky.apply.adapters.workday_account import WORKDAY_ACCOUNT
from teky.apply.browser import pause

__all__ = [
    "POSTING_CLOSED",
    "WORKDAY_ACCOUNT",
    "Accounts",
    "Adapter",
    "AshbyAdapter",
    "EightfoldAdapter",
    "FieldFill",
    "FillReport",
    "FramedAdapter",
    "GenericAdapter",
    "GreenhouseAdapter",
    "IbmAdapter",
    "IcimsAdapter",
    "LeverAdapter",
    "OracleAdapter",
    "SignIns",
    "SubmitResult",
    "TaleoAdapter",
    "WorkdayAdapter",
    "adapter_for",
]

_BOARDS: tuple[type[GenericAdapter], ...] = (
    GreenhouseAdapter,
    LeverAdapter,
    AshbyAdapter,
    EightfoldAdapter,
    IcimsAdapter,
    OracleAdapter,
    TaleoAdapter,
)


def adapter_for(
    url: str,
    *,
    pace: Pace = pause,
    accounts: Accounts | None = None,
    sign_ins: SignIns | None = None,
    email: str | None = None,
    tick_terms_boxes: bool = False,
    taleo_accounts: Accounts | None = None,
) -> Adapter:
    """The adapter for the board hosting `url`, or the generic one for anything else.
    `accounts` is where Workday accounts are kept; without it Workday stops at its sign-in.
    `sign_ins` holds the Google login IBM is reached with. `email` is typed on Oracle's email
    page, and its terms box ticked only with `tick_terms_boxes`; without an email Oracle stops
    there. `taleo_accounts` is where Taleo accounts are kept; without it Taleo stops at its
    sign-in."""
    if WorkdayAdapter.matches(url):
        return WorkdayAdapter(pace=pace, accounts=accounts)
    if IbmAdapter.matches(url):
        return IbmAdapter(pace=pace, sign_ins=sign_ins)
    if OracleAdapter.matches(url):
        return OracleAdapter(pace=pace, email=email, tick_terms_boxes=tick_terms_boxes)
    if TaleoAdapter.matches(url):
        return TaleoAdapter(pace=pace, accounts=taleo_accounts)
    board = next((b for b in _BOARDS if b.matches(url)), FramedAdapter)
    return board(pace=pace)
