from teky.apply.adapters.base import (
    POSTING_CLOSED,
    WORKDAY_ACCOUNT,
    Adapter,
    FieldFill,
    FillReport,
    Pace,
    SubmitResult,
)
from teky.apply.adapters.boards import AshbyAdapter, GreenhouseAdapter, LeverAdapter, WorkdayAdapter
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.browser import pause

__all__ = [
    "POSTING_CLOSED",
    "WORKDAY_ACCOUNT",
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
    WorkdayAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    AshbyAdapter,
)


def adapter_for(url: str, *, pace: Pace = pause) -> Adapter:
    """The adapter for the board hosting `url`, or the generic one for anything else."""
    for board in _BOARDS:
        adapter = board(pace=pace)
        if adapter.matches(url):
            return adapter
    return GenericAdapter(pace=pace)
