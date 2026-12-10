"""Which question wordings ask the same thing, so a saved answer may fill a reworded question. The
templates in apply/answers/meaning.py decide which pairs may match at all; the fast model can only
veto one of those, never add one. Verdicts are kept per wording in question_meanings."""

import uuid
from collections.abc import Iterable

import structlog
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.answers.meaning import MEANING_PROMPT_VERSION, MeaningVerdicts, classify, same_fit
from teky.config import Settings
from teky.db.models import QuestionMeaning
from teky.domain.enums import MeaningDecider
from teky.llm.base import LLM, LLMError

log = structlog.get_logger()

# The wording is a btree primary key, and Postgres refuses index rows over about 2.7 kB.
MAX_WORDING = 1000
MAX_CALLS = 6
MAX_NEW_PER_CALL = 40

type Pair = tuple[str, str]


class MeaningIndex:
    """One prepare's view of question_meanings: each page asks same() once, which costs at most
    one model call."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], llm: LLM, settings: Settings
    ) -> None:
        self._sessions = sessions
        self._llm = llm
        self._settings = settings
        self._groups: dict[str, uuid.UUID] = {}
        # His own verdicts, and the old group of each model verdict from an older prompt.
        self._human: set[str] = set()
        self._stale: dict[str, uuid.UUID] = {}
        self._looked_up: set[str] = set()
        self.calls = 0

    async def same(self, pairs: Iterable[Pair]) -> set[Pair]:
        """Of these (field wording, saved answer's wording) pairs, each normalised as
        asked_wordings gives it, the ones that ask the same thing. The caller must already have
        checked reuse_allowed() and reusable() on each."""
        if not self._settings.reuse_by_meaning:
            return set()
        wanted = {
            (asked, saved)
            for asked, saved in pairs
            if len(asked) <= MAX_WORDING and len(saved) <= MAX_WORDING and same_fit(asked, saved)
        }
        same = {(asked, saved) for asked, saved in wanted if asked == saved}
        rest = wanted - same
        if not rest:
            return same
        try:
            await self._look_up({w for pair in rest for w in pair})
        except SQLAlchemyError:
            log.warning("meanings.load_failed", exc_info=True)
            return same
        await self._classify(rest)
        return same | {
            (asked, saved)
            for asked, saved in rest
            if (group := self._groups.get(asked)) is not None and group == self._groups.get(saved)
        }

    async def place(self, wordings: Iterable[str], others: Iterable[str]) -> None:
        """Gives each of these wordings without a group one: the group of another wording it fits,
        when the model agrees, else its own. One that fits another but wasn't asked about (the
        caps, a failed call, or both new) stays without, to be tried at a later prepare."""
        if not self._settings.reuse_by_meaning:
            return
        new = {w for w in wordings if len(w) <= MAX_WORDING}
        known = {w for w in others if len(w) <= MAX_WORDING} | new
        try:
            await self._look_up(known)
        except SQLAlchemyError:
            log.warning("meanings.load_failed", exc_info=True)
            return
        unplaced = {w for w in new if w not in self._groups}
        # Nothing joins a wording he split, so it's no partner.
        partners = {
            w: {p for p in known - {w} if p not in self._human and same_fit(w, p)} for w in unplaced
        }
        pairs = {(w, p) for w, found in partners.items() for p in found if p not in unplaced}
        if pairs:
            await self._classify(pairs)
        alone = {
            w: uuid.uuid4()
            for w, found in partners.items()
            if not found and w not in self._groups and w not in self._stale
        }
        if alone:
            self._groups |= alone
            for wording in await self._save(alone, {}):
                self._groups.pop(wording, None)

    async def _look_up(self, wordings: set[str]) -> None:
        missing = wordings - self._looked_up
        if not missing:
            return
        async with self._sessions() as session:
            found = await session.scalars(
                select(QuestionMeaning).where(QuestionMeaning.wording.in_(missing))
            )
            for row in found:
                # A model verdict from an older prompt counts as unknown, so it's asked again.
                stale = (
                    row.decided_by == MeaningDecider.MODEL
                    and (row.prompt_version or 0) < MEANING_PROMPT_VERSION
                )
                if stale:
                    self._stale[row.wording] = row.group_id
                else:
                    self._groups[row.wording] = row.group_id
                if row.decided_by == MeaningDecider.HUMAN:
                    self._human.add(row.wording)
        self._looked_up |= missing

    def _choices(
        self, pairs: set[Pair]
    ) -> tuple[dict[str, set[str]], dict[str, set[uuid.UUID]], dict[str, uuid.UUID]]:
        """Each wording's partners, the groups each unknown wording may be placed in, and the
        new groups saved wordings start."""
        partners: dict[str, set[str]] = {}
        for asked, saved in pairs:
            partners.setdefault(asked, set()).add(saved)
            partners.setdefault(saved, set()).add(asked)
        unknown = sorted(w for w in partners if w not in self._groups)
        asked_here = {asked for asked, _ in pairs}
        # A wording he split keeps everything else out of its group: nothing joins through it.
        offered = {w: g for w, g in self._groups.items() if w not in self._human}
        choices: dict[str, set[uuid.UUID]] = {}
        for wording in unknown:
            theirs = {offered[p] for p in partners[wording] if p in offered}
            if wording in self._stale:
                # A re-check may only confirm the old group, never merge into a new one.
                theirs &= {self._stale[wording]}
            if theirs:
                choices[wording] = theirs
        # A saved wording nothing known pairs with starts its own group, for the rest to join.
        fresh = [w for w in unknown if w not in choices and w not in self._stale]
        anchors = {w: uuid.uuid4() for w in fresh if w not in asked_here}
        for wording in fresh:
            if wording not in anchors and (
                theirs := {anchors[p] for p in partners[wording] if p in anchors}
            ):
                choices[wording] = theirs
        return partners, choices, anchors

    async def _classify(self, pairs: set[Pair]) -> None:
        partners, choices, anchors = self._choices(pairs)
        offered = {w: g for w, g in self._groups.items() if w not in self._human}
        try:
            firsts = await self._firsts(
                {g for gs in choices.values() for g in gs} - {*anchors.values()}
            )
        except SQLAlchemyError:
            log.warning("meanings.load_failed", exc_info=True)
            return
        # Each wording is checked against where its group began, not whichever member it paired
        # with, so a chain of near matches can't drift away from the first.
        choices = {
            w: kept
            for w, groups in choices.items()
            if (kept := {g for g in groups if g not in firsts or same_fit(w, firsts[g])})
        }
        new = list(choices.items())[:MAX_NEW_PER_CALL]
        if not new or self.calls >= MAX_CALLS:
            return
        self.calls += 1

        ids: dict[uuid.UUID, str] = {}
        known: dict[str, str] = {}
        for wording, groups in new:
            for group in sorted(groups):
                if group not in ids:
                    ids[group] = f"k{len(ids) + 1}"
                    example = firsts.get(group) or next(
                        p
                        for p in sorted(partners[wording])
                        if offered.get(p, anchors.get(p)) == group
                    )
                    known[ids[group]] = example
        request = classify([(w, {ids[g] for g in groups}) for w, groups in new], known)
        try:
            reply = await self._llm.structured(
                system=request.system,
                messages=[{"role": "user", "content": request.content}],
                schema=MeaningVerdicts,
                model=self._settings.llm_model_fast,
                cache_system=True,
            )
        except LLMError as exc:
            log.info("meanings.unclassified", wordings=len(new), error=str(exc))
            return

        groups_by_id = {i: g for g, i in ids.items()}
        placed = {
            wording: groups_by_id[i] if i is not None else uuid.uuid4()
            for (wording, _), i in zip(new, request.read(reply), strict=True)
        }
        kept_anchors = {w: g for w, g in anchors.items() if g in ids}
        self._groups |= kept_anchors | placed
        # A wording he split after it was looked up keeps his verdict, so not this one.
        for wording in await self._save(kept_anchors, placed):
            self._groups.pop(wording, None)

    async def _firsts(self, groups: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Each group's earliest-saved wording that is neither his split nor a verdict from an
        older prompt."""
        if not groups:
            return {}
        async with self._sessions() as session:
            found = await session.execute(
                select(QuestionMeaning.group_id, QuestionMeaning.wording)
                .where(
                    QuestionMeaning.group_id.in_(groups),
                    QuestionMeaning.decided_by != MeaningDecider.HUMAN,
                    or_(
                        QuestionMeaning.decided_by != MeaningDecider.MODEL,
                        func.coalesce(QuestionMeaning.prompt_version, 0) >= MEANING_PROMPT_VERSION,
                    ),
                )
                .order_by(
                    QuestionMeaning.group_id,
                    # One saved in the same transaction as its model-placed partner shares its
                    # created_at, so the exact wording that started the group goes first.
                    QuestionMeaning.decided_by != MeaningDecider.EXACT,
                    QuestionMeaning.created_at,
                    QuestionMeaning.wording,
                )
                .distinct(QuestionMeaning.group_id)
            )
            return {group: wording for group, wording in found}

    async def _save(self, anchors: dict[str, uuid.UUID], placed: dict[str, uuid.UUID]) -> set[str]:
        """Upserts the verdicts and returns the wordings his own split kept from changing."""
        rows = [
            {
                "wording": w,
                "group_id": g,
                "decided_by": MeaningDecider.EXACT,
                "model": None,
                "prompt_version": None,
            }
            for w, g in anchors.items()
        ] + [
            {
                "wording": w,
                "group_id": g,
                "decided_by": MeaningDecider.MODEL,
                "model": self._settings.llm_model_fast,
                "prompt_version": MEANING_PROMPT_VERSION,
            }
            for w, g in placed.items()
        ]
        # The same order in every prepare, so two saving at once can't deadlock.
        rows.sort(key=lambda r: str(r["wording"]))
        refused: set[str] = set()
        try:
            async with self._sessions() as session:
                for row in rows:
                    stmt = insert(QuestionMeaning).values(**row)
                    saved = await session.scalar(
                        stmt.on_conflict_do_update(
                            index_elements=[QuestionMeaning.wording],
                            set_={
                                "group_id": stmt.excluded.group_id,
                                "decided_by": stmt.excluded.decided_by,
                                "model": stmt.excluded.model,
                                "prompt_version": stmt.excluded.prompt_version,
                                # A core upsert skips the column's onupdate.
                                "updated_at": func.now(),
                            },
                            # A wording he split stays split.
                            where=QuestionMeaning.decided_by != MeaningDecider.HUMAN,
                        ).returning(QuestionMeaning.wording)
                    )
                    if saved is None:
                        refused.add(str(row["wording"]))
                await session.commit()
        except SQLAlchemyError:
            # The verdicts still serve this prepare; the next one asks again.
            log.warning("meanings.save_failed", wordings=len(rows), exc_info=True)
        return refused
