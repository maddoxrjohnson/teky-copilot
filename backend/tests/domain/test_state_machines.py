import itertools
from collections.abc import Mapping
from enum import StrEnum

import pytest

from teky.domain.applications import (
    APPLICATION_TRANSITIONS,
    TAILORABLE,
    ApplicationStatus,
    application_machine,
)
from teky.domain.enums import ReviewKind
from teky.domain.outreach import OUTREACH_TRANSITIONS, OutreachStatus, outreach_machine
from teky.domain.state import InvalidTransition, StateMachine
from teky.services.workflow import APPLICATION_REVIEWS, OUTREACH_REVIEWS

MACHINES: list[tuple[StateMachine[StrEnum], type[StrEnum], StrEnum]] = [
    (application_machine, ApplicationStatus, ApplicationStatus.DISCOVERED),  # type: ignore[list-item]
    (outreach_machine, OutreachStatus, OutreachStatus.DRAFT),  # type: ignore[list-item]
]

# States that look "done", with the only ways out of them. Kept per machine because
# StrEnum members with equal values (both have "rejected") collide as dict keys.
DOCUMENTED_EXITS: dict[type[StrEnum], dict[StrEnum, frozenset[StrEnum]]] = {
    ApplicationStatus: {
        ApplicationStatus.SUBMITTED: frozenset({ApplicationStatus.WITHDRAWN}),
        ApplicationStatus.REJECTED: frozenset(),
        ApplicationStatus.WITHDRAWN: frozenset(),
    },
    OutreachStatus: {
        OutreachStatus.SENT: frozenset({OutreachStatus.REPLIED, OutreachStatus.BOUNCED}),
        OutreachStatus.REPLIED: frozenset(),
        OutreachStatus.BOUNCED: frozenset(),
        OutreachStatus.REJECTED: frozenset(),
        OutreachStatus.CANCELLED: frozenset(),
    },
}


def reachable[S: StrEnum](transitions: Mapping[S, frozenset[S]], start: S) -> set[S]:
    seen = {start}
    frontier = [start]
    while frontier:
        for dst in transitions[frontier.pop()]:
            if dst not in seen:
                seen.add(dst)
                frontier.append(dst)
    return seen


def all_pairs[S: StrEnum](enum: type[S]) -> list[tuple[S, S]]:
    return list(itertools.product(enum, repeat=2))


@pytest.mark.parametrize(
    ("transitions", "enum"),
    [(APPLICATION_TRANSITIONS, ApplicationStatus), (OUTREACH_TRANSITIONS, OutreachStatus)],
)
def test_table_is_closed_over_its_enum(
    transitions: Mapping[StrEnum, frozenset[StrEnum]], enum: type[StrEnum]
) -> None:
    assert set(transitions) == set(enum)
    for src, targets in transitions.items():
        assert targets <= set(enum)
        assert src not in targets


@pytest.mark.parametrize(("machine", "enum", "start"), MACHINES)
def test_every_state_is_reachable_from_the_start(
    machine: StateMachine[StrEnum], enum: type[StrEnum], start: StrEnum
) -> None:
    assert reachable(machine.transitions, start) == set(enum)


@pytest.mark.parametrize(("machine", "enum", "start"), MACHINES)
def test_every_state_can_still_reach_an_end(
    machine: StateMachine[StrEnum], enum: type[StrEnum], start: StrEnum
) -> None:
    ends = {s for s in enum if not machine.transitions[s]}
    for state in enum:
        assert reachable(machine.transitions, state) & ends, f"{state} is a trap"


@pytest.mark.parametrize(("machine", "enum", "start"), MACHINES)
def test_terminal_states_only_have_documented_exits(
    machine: StateMachine[StrEnum], enum: type[StrEnum], start: StrEnum
) -> None:
    documented = DOCUMENTED_EXITS[enum]
    assert {s for s in enum if not machine.transitions[s]} == {
        s for s, exits in documented.items() if not exits
    }
    for state, exits in documented.items():
        assert machine.transitions[state] == exits


@pytest.mark.parametrize(
    ("machine", "src", "dst"),
    [(application_machine, *pair) for pair in all_pairs(ApplicationStatus)]
    + [(outreach_machine, *pair) for pair in all_pairs(OutreachStatus)],
)
def test_check_matches_table(machine: StateMachine[StrEnum], src: StrEnum, dst: StrEnum) -> None:
    allowed = dst in machine.transitions[src]
    assert machine.can(src, dst) is allowed
    if allowed:
        machine.check(src, dst)
        return
    with pytest.raises(InvalidTransition) as exc:
        machine.check(src, dst)
    assert (exc.value.src, exc.value.dst) == (src, dst)


@pytest.mark.parametrize(
    ("reviews", "transitions", "decisions"),
    [
        (
            APPLICATION_REVIEWS,
            APPLICATION_TRANSITIONS,
            {ApplicationStatus.APPROVED, ApplicationStatus.REJECTED},
        ),
        (
            OUTREACH_REVIEWS,
            OUTREACH_TRANSITIONS,
            {OutreachStatus.APPROVED, OutreachStatus.REJECTED},
        ),
    ],
)
def test_every_review_state_can_be_decided(
    reviews: Mapping[StrEnum, ReviewKind],
    transitions: Mapping[StrEnum, frozenset[StrEnum]],
    decisions: set[StrEnum],
) -> None:
    for state in reviews:
        assert decisions <= transitions[state]


def test_unknown_source_state_allows_nothing() -> None:
    machine = StateMachine({ApplicationStatus.DISCOVERED: frozenset({ApplicationStatus.MATCHED})})
    assert not machine.can(ApplicationStatus.MATCHED, ApplicationStatus.DISCOVERED)
    with pytest.raises(InvalidTransition, match="cannot move from matched to discovered"):
        machine.check(ApplicationStatus.MATCHED, ApplicationStatus.DISCOVERED)


def test_every_tailorable_status_can_take_a_new_resume() -> None:
    for status in TAILORABLE:
        assert application_machine.can(status, ApplicationStatus.TAILORED)


def test_captcha_comes_only_from_a_submit_and_leaves_like_needs_human() -> None:
    assert application_machine.can(ApplicationStatus.SUBMITTING, ApplicationStatus.CAPTCHA)
    sources = {
        s for s, exits in APPLICATION_TRANSITIONS.items() if ApplicationStatus.CAPTCHA in exits
    }
    # Approved only as a held CAPTCHA form taken back from the user's Chrome.
    assert sources == {ApplicationStatus.SUBMITTING, ApplicationStatus.APPROVED}
    assert (
        APPLICATION_TRANSITIONS[ApplicationStatus.CAPTCHA]
        == APPLICATION_TRANSITIONS[ApplicationStatus.NEEDS_HUMAN]
    )
    assert ApplicationStatus.CAPTCHA in TAILORABLE
