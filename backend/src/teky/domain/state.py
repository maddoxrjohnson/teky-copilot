from collections.abc import Mapping
from enum import StrEnum


class InvalidTransition(Exception):
    def __init__(self, src: StrEnum, dst: StrEnum) -> None:
        super().__init__(f"cannot move from {src} to {dst}")
        self.src = src
        self.dst = dst


class StateMachine[S: StrEnum]:
    def __init__(self, transitions: Mapping[S, frozenset[S]]) -> None:
        self.transitions = transitions

    def can(self, src: S, dst: S) -> bool:
        return dst in self.transitions.get(src, frozenset())

    def check(self, src: S, dst: S) -> None:
        if not self.can(src, dst):
            raise InvalidTransition(src, dst)
