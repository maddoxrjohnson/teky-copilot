import asyncio
import contextlib
import contextvars
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.adapters.base import (
    TEXT_KINDS,
    Adapter,
    FieldFill,
    FillError,
    FillReport,
    StepError,
)
from teky.apply.answers import map_answers
from teky.apply.answers.source import (
    already_chosen,
    asks_source,
    covered_pick,
    ends_in,
    read_menu,
)
from teky.apply.answers.system_fields import end_dates_left_off
from teky.apply.browser import GUARD_ABORTS
from teky.apply.entries import jobs, major_aliases, schools, wanted
from teky.apply.escalation import Reason, decide
from teky.apply.form import FormField
from teky.apply.profile import Profile, load_profile
from teky.apply.sheet import (
    DETERMINISTIC_CONFIDENCE,
    PATH,
    Answer,
    AnswerSheet,
    Source,
    Unanswered,
    equal_option,
    norm,
    pick_option,
    tagged_school,
)
from teky.db.models import Application, Event, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import EntityType
from teky.llm.base import LLM
from teky.preferences import travel_stance
from teky.services.applying.prepared_forms import form_fields, form_sheet, get_prepared
from teky.services.applying.target import _Target
from teky.services.applying.types import (
    MAIL_WAIT_S,
    AdapterFor,
    Blocker,
    MailUnavailable,
    Resend,
    VerifySource,
    _Run,
)
from teky.services.workflow import transition_application

log = structlog.get_logger()

OnForm = Callable[[], Awaitable[None]]

SITE_REFUSED = "the site refused the automated browser; apply in your own browser"


async def _settle(
    session: AsyncSession, app: Application, to: ApplicationStatus, reason: str | None = None
) -> None:
    """Move a preparable application to `to` by way of tailored, so its review is a new one."""
    if app.status is not ApplicationStatus.TAILORED:
        await transition_application(session, app, ApplicationStatus.TAILORED)
    await transition_application(session, app, to, reason=reason)


@dataclass(frozen=True, slots=True)
class _Prepared:
    adapter: str
    fields: list[FormField]
    sheet: AnswerSheet
    report: FillReport | None
    blockers: list[Blocker]
    screenshot: Path | None


async def _human_answers(
    session: AsyncSession, application_id: uuid.UUID
) -> dict[str, tuple[FormField, Answer]]:
    """What a person answered on the form prepared before, kept when it's prepared again and
    the question is still the same. A Workday form shows its later pages only once the earlier
    ones are answered, so it can take more than one prepare to see all of it."""
    return _earlier_answers(await get_prepared(session, application_id), "human")


async def _source_picks(
    session: AsyncSession, application_id: uuid.UUID
) -> dict[str, tuple[FormField, Answer]]:
    """Where the job was found, as Teky itself picked it on the form prepared before, with the
    menu it picked from: a Workday draft keeps that pick over the menu on the next prepare."""
    picks = _earlier_answers(await get_prepared(session, application_id), "default")
    menus = {key: (read_menu(f), a) for key, (f, a) in picks.items()}
    return {key: pair for key, pair in menus.items() if asks_source(pair[0])}


async def _prepared_before(session: AsyncSession, application_id: uuid.UUID) -> bool:
    """Whether a prepare ever read this application's form, even one that then failed. The stored
    form can't say: a failed prepare drops it, though a person may already have chosen on the
    page it showed."""
    return bool(
        await session.scalar(
            select(
                exists().where(
                    Event.entity_type == EntityType.APPLICATION,
                    Event.entity_id == application_id,
                    Event.kind.in_(("form_prepared", "form_reached")),
                )
            )
        )
    )


def _earlier_answers(
    form: PreparedForm | None, source: Source
) -> dict[str, tuple[FormField, Answer]]:
    if form is None:
        return {}
    fields = {f.key: f for f in form_fields(form)}
    return {
        a.field_key: (fields[a.field_key], a)
        for a in form_sheet(form).answers
        if a.source == source and a.field_key in fields
    }


async def _open(
    adapter: Adapter, page: Page, url: str, verify_source: VerifySource | None
) -> str | None:
    """Open the form, confirming the account's email first if the site asks; says why when
    that couldn't even be tried because the inbox can't be read."""
    await adapter.open(page, url)
    check = await adapter.email_check(page)
    if check is None or verify_source is None:
        return None
    # The applicant's own inbox, for the account Teky made to apply with.
    try:
        proof = await verify_source(
            check.tenant,
            check.since,
            reset=check.reset,
            digits=check.digits,
            resend=lambda: adapter.resend_code(page),
        )
    except MailUnavailable as exc:
        if exc.reconnect:
            return (
                f"{exc.why}, so Teky couldn't read the email that confirms the account; "
                "reconnect Gmail in Settings and try again"
            )
        return (
            f"{exc.why}, so the email that confirms the account went unread; "
            "try again, or finish it yourself"
        )
    if proof is None:
        return None
    try:
        await adapter.verify_email(page, proof)
    except (FillError, PlaywrightError) as exc:
        # Left on the page that asks for it, which detect_blockers reports.
        log.warning("apply.verify_failed", error=type(exc).__name__)
    return None


# The outer backstops (prepare, submit) wrap the page's deadline from further up than the mail
# source can see, so they register here to be pushed back by a code wait too.
_BACKSTOPS: contextvars.ContextVar[tuple[asyncio.Timeout, ...]] = contextvars.ContextVar(
    "mail_backstops", default=()
)


@contextlib.asynccontextmanager
async def mail_pushes_back(backstop: asyncio.Timeout) -> AsyncIterator[None]:
    token = _BACKSTOPS.set((*_BACKSTOPS.get(), backstop))
    try:
        yield
    finally:
        _BACKSTOPS.reset(token)


def _job_mail(
    source: VerifySource | None, job_company: str, deadline: asyncio.Timeout | None = None
) -> VerifySource | None:
    """The source for this job's mail: its company helps tell a code from other mail, and the
    time spent waiting for one doesn't count against the page's `deadline`."""
    if source is None:
        return None

    async def read(
        tenant: str,
        since: datetime,
        *,
        reset: bool = False,
        company: str = "",
        digits: int | None = None,
        resend: Resend | None = None,
    ) -> str | None:
        company = company or job_company
        timers = [deadline, *_BACKSTOPS.get()] if deadline is not None else []
        whens = [(timer, when) for timer in timers if (when := timer.when()) is not None]
        loop = asyncio.get_running_loop()
        started = loop.time()
        for timer, when in whens:
            timer.reschedule(when + MAIL_WAIT_S)
        try:
            return await source(
                tenant, since, reset=reset, company=company, digits=digits, resend=resend
            )
        finally:
            for timer, when in whens:
                if not timer.expired():
                    timer.reschedule(when + loop.time() - started)

    return read


class SiteRefused(FillError):
    pass


def _refused_load(exc: PlaywrightError) -> bool:
    """True when the network or the site refused the load, not a timeout or our own route guard."""
    text = str(exc)
    return (
        not isinstance(exc, PlaywrightTimeoutError)
        and "net::ERR_" in text
        and not any(code in text for code in GUARD_ABORTS)
    )


async def _open_target(
    adapter_for: AdapterFor,
    page: Page,
    target: _Target,
    verify_source: VerifySource | None,
    application_id: uuid.UUID,
) -> tuple[Adapter, str | None]:
    """Open the job's form with its adapter; returns the adapter used and what `_open` says.

    A refused load of the company page falls back, once, to the Greenhouse form it embeds. This
    load-failure case alone opens the embed as its own page (FramedAdapter never does otherwise).
    """
    adapter = adapter_for(target.url)
    try:
        return adapter, await _open(adapter, page, target.url, verify_source)
    except PlaywrightError as exc:
        if not _refused_load(exc) or target.hosted_form is None:
            raise
        log.warning(
            "apply.hosted_fallback", application_id=str(application_id), error=type(exc).__name__
        )
    adapter = adapter_for(target.hosted_form)
    # The refused load leaves Chrome's error page committing, which would cancel the next goto.
    with contextlib.suppress(PlaywrightTimeoutError):
        await page.wait_for_url("chrome-error://chromewebdata/", wait_until="commit", timeout=5_000)
    try:
        return adapter, await _open(adapter, page, target.hosted_form, verify_source)
    except PlaywrightError as exc:
        if not _refused_load(exc):
            raise
        raise SiteRefused(SITE_REFUSED) from exc


@dataclass(frozen=True, slots=True)
class _Step:
    fields: list[FormField]
    sheet: AnswerSheet
    report: FillReport
    blockers: list[Blocker]


async def _fill_form(
    application_id: uuid.UUID,
    target: _Target,
    run: _Run,
    *,
    earlier: dict[str, tuple[FormField, Answer]],
    made: dict[str, tuple[FormField, Answer]],
    prepared_before: bool,
    on_form: OnForm | None = None,
) -> _Prepared:
    profile = load_profile(run.settings.profile_path)
    travel_ok = travel_stance(run.settings.preferences_path)
    # The timeout exits before the window does, so the window's exit gets its own grace.
    async with (
        run.open_workspace(application_id) as workspace,
        asyncio.timeout(run.settings.apply_deadline) as deadline,
    ):
        page = workspace.page
        mail = _job_mail(run.verify_source, target.job.company, deadline)
        adapter, unread = await _open_target(run.adapter_for, page, target, mail, application_id)
        blockers = await _detected(adapter, page)
        # Only when the page is stuck behind the check, which is what it explains.
        if unread and blockers:
            blockers.insert(0, Blocker(reason="page", detail=unread))
        # Past a login wall or a CAPTCHA the form isn't the real one yet, if there is one at all.
        reached = not blockers
        # Before anything can crash, so a person's later pick on the page is never retaken.
        if reached and on_form is not None:
            await on_form()
        steps: list[_Step] = []
        # A doubtful answer or one the page didn't take doesn't end the reading: what gets
        # reviewed and approved has to be the whole form, not the pages up to the first doubt.
        while reached:
            # An emailed code or a password kept the trace off until the page let go of it.
            await workspace.retrace()
            try:
                step = await _prepare_step(
                    adapter,
                    page,
                    profile,
                    target,
                    run,
                    travel_ok=travel_ok,
                    earlier=earlier,
                    made=made,
                    prepared_before=prepared_before,
                )
            except StepError as exc:
                blockers.append(Blocker(reason="page", detail=str(exc)))
                break
            steps.append(step)
            blockers += step.blockers
            # A required question with no answer keeps a paged form on its page anyway.
            if any(b.reason in ("page", Reason.REQUIRED_UNANSWERED) for b in blockers):
                break
            moved, problems = await _advance(adapter, page)
            blockers += _page_blockers(problems)
            if not moved or problems:
                break
        fields = [f for step in steps for f in step.fields]
        # Answers a person gave for pages this run never reached wait for the next one.
        seen = {f.key for f in fields}
        unreached = [pair for key, pair in earlier.items() if key not in seen]
        fields += [f for f, _ in unreached]
        sheet = AnswerSheet(
            answers=[a for step in steps for a in step.sheet.answers] + [a for _, a in unreached],
            unanswered=[u for step in steps for u in step.sheet.unanswered],
        )
        report = FillReport(fields=[f for step in steps for f in step.report.fields])
        if reached and not fields and not blockers:
            blockers.append(Blocker(reason="page", detail="found no form to fill in"))
        await workspace.retrace()
        screenshot = await workspace.screenshot("prepared")
    return _Prepared(adapter.name, fields, sheet, report if steps else None, blockers, screenshot)


async def _prepare_step(
    adapter: Adapter,
    page: Page,
    profile: Profile,
    target: _Target,
    run: _Run,
    *,
    travel_ok: bool | None,
    earlier: dict[str, tuple[FormField, Answer]],
    made: dict[str, tuple[FormField, Answer]],
    prepared_before: bool,
) -> _Step:
    """Answer and fill what's on screen: the whole form, or one page of a paged one."""

    async def answer(fields: list[FormField], *, llm: LLM | None = run.llm) -> AnswerSheet:
        mapped = await map_answers(
            fields,
            profile,
            master=run.master,
            documents=target.documents,
            job=target.job,
            llm=llm,
            model=run.settings.llm_model_smart,
            made_before=made,
            travel_ok=travel_ok,
            tick_terms_boxes=run.tick_terms_boxes,
            meanings=run.meanings,
        )
        return _with_kept_and_earlier(fields, mapped, adapter, earlier)

    # Sections that start empty, like Workday's Work Experience, get an entry for each the resume
    # has before anything is read; one left short is never passed over in silence.
    adapter.use_resume(jobs(profile, run.master), schools(profile, run.master))
    short = await adapter.add_entries(page, wanted(profile, run.master))
    sheet = AnswerSheet(answers=[], unanswered=[])

    async def fill(batch: list[FormField]) -> tuple[list[FormField], FillReport]:
        nonlocal sheet
        more = await answer(batch)
        fresh = await _uncovered(
            adapter, page, batch, more, earlier=earlier, made=made, prepared_before=prepared_before
        )
        if fresh:
            batch = [fresh[f.key][1] if f.key in fresh else f for f in batch]
            # The rule alone picks: a model call for a pill already taken off is extra cost.
            again = await answer([menu for _, menu in fresh.values()], llm=None)
            more = _redone(more, again)
        report = await adapter.fill(page, more.answers, target.documents, fields=batch)
        batch = [_with_menu(f, more, made) for f in batch]
        # Named after the walk, which rewrites the rationale where it went deeper than the pick.
        taken = _named_removed(
            AnswerSheet(answers=_as_taken(more.answers, report), unanswered=more.unanswered),
            fresh,
            adapter.name,
        )
        sheet = AnswerSheet(
            answers=[*sheet.answers, *taken.answers],
            unanswered=[*sheet.unanswered, *taken.unanswered],
        )
        return batch, report

    fields, report = await _fill_growing(adapter, page, await adapter.fields(page), fill)
    verdict = decide(
        fields,
        sheet,
        min_confidence=run.settings.apply_min_confidence,
        failed_uploads=report.failed_uploads,
        fill_essay_drafts=run.fill_essay_drafts,
    )
    blockers = [
        Blocker(reason=e.reason, detail=e.detail, field_key=e.field_key) for e in verdict.reasons
    ]
    blockers += [_mismatch(f) for f in report.mismatches if f.kind != "file"]
    blockers += _page_blockers(short)
    # Filling can bring up a CAPTCHA or a sign-in prompt that wasn't there before.
    blockers += await _detected(adapter, page)
    return _Step(fields, sheet, report, blockers)


async def _uncovered(
    adapter: Adapter,
    page: Page,
    batch: Sequence[FormField],
    sheet: AnswerSheet,
    *,
    earlier: dict[str, tuple[FormField, Answer]],
    made: dict[str, tuple[FormField, Answer]],
    prepared_before: bool,
) -> dict[str, tuple[str, FormField]]:
    """The menus under source picks nothing vouches for, read where the site lets a pick come
    off, so the rule picks from them as on a fresh form; each with the pick removed. Only a pick
    kept_pick stopped on. One Teky made is acted on if it still ends the answer; one it made
    no answer under only when the application was never prepared, because a failed prepare can
    drop the stored form and any other pick may be a person's."""
    stopped = {u.field_key: u.reason for u in sheet.unanswered}
    fresh: dict[str, tuple[str, FormField]] = {}
    for f in batch:
        pill = covered_pick(f)
        if pill is None or f.key in earlier or stopped.get(f.key) != already_chosen(pill):
            continue
        if f.key in made:
            if not ends_in(made[f.key][1].value, pill):
                continue
        elif prepared_before:
            continue
        menu = await adapter.uncover(page, f)
        if menu is not None:
            fresh[f.key] = (pill, menu)
    return fresh


def _named_removed(
    sheet: AnswerSheet, fresh: dict[str, tuple[str, FormField]], site: str
) -> AnswerSheet:
    answers = []
    for a in sheet.answers:
        if a.field_key in fresh:
            pill = fresh[a.field_key][0]
            why = f"{site.title()} showed '{pill}'; Teky took it off and picked {a.value}"
            rationale = f"{why}; {a.rationale}" if a.rationale else why
            a = a.model_copy(update={"rationale": rationale})  # noqa: PLW2901
        answers.append(a)
    unanswered = []
    for u in sheet.unanswered:
        if u.field_key in fresh:
            pill = fresh[u.field_key][0]
            reason = (
                f"{site.title()} showed '{pill}'; Teky took it off to read the menu, and {u.reason}"
            )
            u = u.model_copy(update={"reason": reason})  # noqa: PLW2901
        unanswered.append(u)
    return AnswerSheet(answers=answers, unanswered=unanswered)


def _redone(sheet: AnswerSheet, again: AnswerSheet) -> AnswerSheet:
    keys = {a.field_key for a in again.answers} | {u.field_key for u in again.unanswered}
    return AnswerSheet(
        answers=[*(a for a in sheet.answers if a.field_key not in keys), *again.answers],
        unanswered=[*(u for u in sheet.unanswered if u.field_key not in keys), *again.unanswered],
    )


async def _fill_growing(
    adapter: Adapter,
    page: Page,
    fields: list[FormField],
    fill_batch: Callable[[list[FormField]], Awaitable[tuple[list[FormField], FillReport]]],
) -> tuple[list[FormField], FillReport]:
    """Fill what's there, then each batch of questions that fills brings up."""
    batch, report = await fill_batch(fields)
    filled = list(batch)
    async for grown in _grown(adapter, page, fields):
        batch, more = await fill_batch(grown)
        filled += batch
        report = FillReport(fields=[*report.fields, *more.fields])
    return filled, report


async def _grown(
    adapter: Adapter, page: Page, fields: Sequence[FormField]
) -> AsyncIterator[list[FormField]]:
    """Questions a form adds as it reads what was put in, like the jobs Workday finds on an
    uploaded resume, a batch at a time once the ones before are filled."""
    known = {f.key for f in fields}
    for _ in range(2):
        grown = await adapter.new_fields(page, known)
        if not grown:
            return
        known |= {f.key for f in grown}
        yield grown


def _with_kept_and_earlier(
    fields: Sequence[FormField],
    mapped: AnswerSheet,
    adapter: Adapter,
    earlier: dict[str, tuple[FormField, Answer]],
) -> AnswerSheet:
    results: dict[str, Answer | Unanswered] = {a.field_key: a for a in mapped.answers}
    results |= {u.field_key: u for u in mapped.unanswered}
    for field in fields:
        before = earlier.get(field.key)
        if before is not None and _same_question(before[0], field):
            results[field.key] = before[1]
        # What the site read off the resume stands where the resume itself says nothing, and
        # gives way where it does: an earlier run's mistake looks the same as the site's read.
        elif (
            adapter.kept(field)
            and field.current_value is not None
            and not isinstance(results.get(field.key), Answer)
        ):
            results[field.key] = Answer(
                field_key=field.key,
                value=field.current_value,
                source="resume",
                confidence=DETERMINISTIC_CONFIDENCE,
                rationale="the site filled this in from the uploaded resume",
            )
    # His own earlier End Date would come back after mapping left it off.
    results.update(end_dates_left_off(results))
    ordered = [results[f.key] for f in fields if f.key in results]
    return AnswerSheet(
        answers=[r for r in ordered if isinstance(r, Answer)],
        unanswered=[r for r in ordered if isinstance(r, Unanswered)],
    )


def _with_menu(
    field: FormField, sheet: AnswerSheet, made: dict[str, tuple[FormField, Answer]]
) -> FormField:
    """A pick kept over a covered menu is saved with the menu it was made from, so the next
    prepare can check it the same way, not find no options and stop at it."""
    before = made.get(field.key)
    kept = sheet.answer_for(field.key)
    if before is None or field.options or kept is None:
        return field
    if (kept.source, kept.value) != (before[1].source, before[1].value):
        return field
    return field.model_copy(update={"menu_before": before[0].options})


def _as_taken(answers: Sequence[Answer], report: FillReport) -> list[Answer]:
    """A menu path the page didn't have, stored as the one it took in its place, so review
    shows what the page holds and the exact refill after approval finds it."""
    filled = {f.field_key: f for f in report.fields if f.ok}
    return [
        _typed(a, fill.expected)
        if (fill := filled.get(a.field_key)) and fill.kind in TEXT_KINDS
        else _taken(a, fill.expected if fill else None)
        for a in answers
    ]


def _typed(answer: Answer, typed: str | list[str] | None) -> Answer:
    """A text box takes what was typed as is, so a plain figure typed for a range isn't a
    rename; review still shows the range, so say which figure the box got."""
    if not (isinstance(typed, str) and typed != answer.value and typed in answer.aliases):
        return answer
    note = f"a number-only box gets {typed}"
    if note in answer.rationale:
        return answer
    rationale = f"{answer.rationale}; {note}" if answer.rationale else note
    return answer.model_copy(update={"rationale": rationale})


def _renamed(value: str, went: str, aliases: Sequence[str]) -> str:
    """Why the list's own spelling stands for the saved value, or nothing where it doesn't."""
    # equal_option takes '&' for 'and'; a search box may not, so keep the page's spelling.
    if norm(went) == norm(value) and equal_option([went], [value]) is not None:
        return ""
    # A major's family names are among its aliases too, but they aren't the major.
    if norm(went) in {norm(a) for a in major_aliases(value)}:
        return f"{value!r} isn't in this list; its family name, {went}"
    # The row was taken over the whole list already, so a tag beside one of the names is it.
    if equal_option([went], aliases) is not None or any(tagged_school(went, a) for a in aliases):
        return f"the list names {value!r} as {went!r}"
    return ""


def _taken(answer: Answer, went: str | list[str] | None) -> Answer:
    if not (isinstance(answer.value, str) and isinstance(went, str)):
        return answer
    saved, path = answer.value.split(PATH), went.split(PATH)
    if len(path) > len(saved) and path[: len(saved)] == saved:
        # The saved choice opened a list of its own: the source rule's pick came from it, or
        # its "Other" row where it lists none of those.
        why = (
            "its Other row" if path[-1].lower().startswith("other") else "as the source rule picks"
        )
        rationale = f"{saved[-1]!r} opens more choices here; {went}, {why}"
        return answer.model_copy(update={"value": went, "rationale": rationale})
    if (
        PATH not in answer.value
        and norm(path[0]) != norm(saved[0])
        and pick_option([path[0]], ["Other"], close=False) is not None
    ):
        # The saved pick's own list held none of the sites Teky can name, so the walk backed
        # out to the first list's Other row, as the adapter's _pick does.
        rationale = (
            f"{saved[0]!r} lists none of the sites Teky can name here; {went}, its Other row"
        )
    elif PATH not in answer.value:
        if not (rationale := _renamed(answer.value, went, answer.aliases)):
            return answer
    elif PATH not in went:
        if norm(went) == norm(saved[-1]):
            return answer
        # The menu took a plain choice for the saved path, like a Workday source pill kept from
        # an earlier run, which the exact refill must find as it is.
        rationale = f"the menu holds {went!r} here, not {answer.value!r}"
    else:
        # The first step is matched loosely against the options read; only a later one is swapped.
        at = next((i for i in range(1, min(len(saved), len(path))) if saved[i] != path[i]), 0)
        if not at:
            return answer
        rationale = (
            f"{saved[at]!r} isn't under {path[at - 1]!r} here; {path[at]}, as the source rule picks"
        )
    return answer.model_copy(update={"value": went, "rationale": rationale})


def _mismatch(fill: FieldFill) -> Blocker:
    # This text goes into failure reasons, events and emails, so it names the field and not
    # the answer; the fill report keeps what the page showed.
    detail = "couldn't be filled in" if fill.error else "the page shows a different value"
    return Blocker(
        reason="fill_mismatch", detail=f"{fill.label}: {detail}", field_key=fill.field_key
    )


def _page_blockers(texts: Iterable[str]) -> list[Blocker]:
    return [Blocker(reason="page", detail=text) for text in texts]


async def _detected(adapter: Adapter, page: Page) -> list[Blocker]:
    return _page_blockers(await adapter.detect_blockers(page))


async def _advance(adapter: Adapter, page: Page) -> tuple[bool, list[str]]:
    """Go to the next page: whether it moved, and what stands in the way (a step that
    failed, or a sign-in or CAPTCHA on the page it reached)."""
    try:
        if not await adapter.next_step(page):
            return False, []
    except StepError as exc:
        return False, [str(exc)]
    return True, await adapter.detect_blockers(page)


def _same_question(a: FormField, b: FormField) -> bool:
    return (a.label, a.kind, a.options) == (b.label, b.kind, b.options)
