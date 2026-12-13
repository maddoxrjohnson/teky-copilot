import asyncio
import uuid
from collections.abc import Awaitable, Collection, Mapping, Sequence
from dataclasses import dataclass, field

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.profile import ProfileError, load_profile, resolve_education
from teky.config import Settings, secret_value
from teky.db.models import Application, Company, Contact, Event, Job
from teky.domain.enums import ContactKind, EmailStatus, EntityType
from teky.http import is_blocked_host
from teky.llm.base import LLM
from teky.network.brave import BraveBudget
from teky.network.candidates import ContactCandidate, merge_candidates
from teky.network.email import (
    DomainPattern,
    EmailGuess,
    Hunter,
    MxCache,
    MxCheck,
    apply_verification,
    dns_mx_check,
    infer_email,
    learn_pattern,
)
from teky.network.fetch import PageFetcher
from teky.network.github import from_github
from teky.network.pages import from_team_pages, on_site
from teky.network.roles import Tier, classify, rank, team_from_title
from teky.network.search import from_web_search, search_queries
from teky.resume.models import MasterResume
from teky.services.events import record_event

log = structlog.get_logger()

# Careers sites hosted by an ATS say nothing about the company's own domain.
_ATS_HOSTS = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "myworkdayjobs.com",
    "smartrecruiters.com",
    "workable.com",
)
_SUBDOMAINS = ("www.", "careers.", "jobs.")
_BOUNCED = "email_bounced"
_CHECKED = "email_checked"
_STATUS_ORDER = (
    EmailStatus.INVALID,
    EmailStatus.UNVERIFIED,
    EmailStatus.LIKELY,
    EmailStatus.VERIFIED,
)


def candidate_school(settings: Settings, master: MasterResume) -> str | None:
    # profile.yaml's school, else the resume's first.
    try:
        education = resolve_education(load_profile(settings.profile_path), master)
    except ProfileError:
        return master.education[0].school if master.education else None
    return education.school if education else None


def company_domain(company: Company) -> str | None:
    host = company.domain
    if not host and company.careers_url:
        try:
            host = httpx.URL(company.careers_url).host
        except httpx.InvalidURL:
            host = None
    if not host:
        return None
    host = host.lower().rstrip(".")
    if "//" in host:
        host = httpx.URL(host).host
    for prefix in _SUBDOMAINS:
        host = host.removeprefix(prefix)
    if is_blocked_host(host) or any(on_site(host, h) for h in _ATS_HOSTS):
        return None
    return host or None


@dataclass
class DiscoveryReport:
    found: int = 0
    created: int = 0
    updated: int = 0
    verified: int = 0
    by_source: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


async def _run_source(
    name: str, work: Awaitable[list[ContactCandidate]], report: DiscoveryReport
) -> list[ContactCandidate]:
    # One broken source (an odd page, an API outage) shouldn't cost the others' results.
    try:
        found = await work
    except Exception as exc:
        log.exception("contacts.source_failed", source=name)
        report.errors[name] = f"{type(exc).__name__}: {exc}"
        return []
    report.by_source[name] = len(found)
    return found


async def _gather(
    company: Company,
    domain: str | None,
    job: Job | None,
    *,
    http: httpx.AsyncClient,
    llm: LLM,
    settings: Settings,
    school: str | None,
    report: DiscoveryReport,
    budget: BraveBudget | None,
) -> tuple[list[ContactCandidate], str | None]:
    found: list[ContactCandidate] = []

    async def github() -> list[ContactCandidate]:
        nonlocal domain
        people, site = await from_github(
            http,
            company.name,
            domain,
            token=secret_value(settings.github_token),
            max_users=settings.contacts_github_max_users,
            school=school,
        )
        domain = domain or (site if site and not is_blocked_host(site) else None)
        return people

    # Without a known domain, the GitHub org's website is the best lead to one.
    found += await _run_source("github", github(), report)

    work: dict[str, Awaitable[list[ContactCandidate]]] = {}
    if domain:
        work["team_page"] = from_team_pages(
            PageFetcher(http),
            domain,
            careers_url=company.careers_url,
            llm=llm,
            model=settings.llm_model_fast,
            max_pages=settings.contacts_max_pages,
        )
    brave_key = secret_value(settings.brave_api_key)
    if brave_key:
        team = team_from_title(job.title, company.name) if job else None
        queries = search_queries(company.name, team=team, school=school)
        work["web_search"] = from_web_search(
            http, brave_key, company.name, queries, budget=budget, school=school
        )
    results = await asyncio.gather(*(_run_source(n, w, report) for n, w in work.items()))
    for people in results:
        found += people
    return found, domain


def _better(new: EmailGuess, contact: Contact, bounced: Collection[str]) -> bool:
    if new.email is not None and new.email.casefold() in bounced:
        return False
    if new.email is None:
        return contact.email is None and new.status is EmailStatus.INVALID
    if contact.email is None:
        return True
    if (
        contact.email_status is EmailStatus.INVALID
        and new.email.casefold() == contact.email.casefold()
    ):
        # A bounce or a verifier said no; guessing the same address again doesn't undo that.
        return False
    old_rank, new_rank = _STATUS_ORDER.index(contact.email_status), _STATUS_ORDER.index(new.status)
    return new_rank > old_rank or (
        new_rank == old_rank and new.confidence > (contact.email_confidence or 0.0)
    )


def _set_email(contact: Contact, guess: EmailGuess) -> None:
    contact.email = guess.email
    contact.email_status = guess.status
    contact.email_confidence = guess.confidence


def _merge_sources(current: str, new: Sequence[str]) -> str:
    return ",".join(dict.fromkeys([*filter(None, current.split(",")), *new]))[:100]


def _new_contact(company_id: uuid.UUID, cand: ContactCandidate, kind: ContactKind) -> Contact:
    return Contact(
        id=uuid.uuid4(),
        company_id=company_id,
        full_name=cand.full_name,
        normalized_name=cand.key,
        title=cand.title,
        team=cand.team,
        kind=kind,
        linkedin_url=cand.linkedin_url,
        github_login=cand.github_login,
        source=_merge_sources("", cand.sources),
        source_url=cand.source_url,
        confidence=round(cand.confidence, 2),
        alumni=cand.alumni,
    )


def _fill(contact: Contact, cand: ContactCandidate, kind: ContactKind) -> bool:
    # Only what the stored contact lacks; values already there, the user's above all, stay.
    changed = False
    for name in ("title", "team", "linkedin_url", "github_login", "source_url"):
        if getattr(contact, name) is None and getattr(cand, name) is not None:
            setattr(contact, name, getattr(cand, name))
            changed = True
    if contact.edited_at is None and contact.kind is ContactKind.OTHER and kind is not contact.kind:
        contact.kind = kind
        changed = True
    # Discovery only ever adds the evidence; the user can take it back.
    if contact.edited_at is None and cand.alumni and not contact.alumni:
        contact.alumni = True
        changed = True
    sources = _merge_sources(contact.source, cand.sources)
    if sources != contact.source:
        contact.source = sources
        changed = True
    if cand.confidence > contact.confidence:
        contact.confidence = round(cand.confidence, 2)
        changed = True
    return changed


@dataclass
class _History:
    # Addresses that bounced (or a verifier rejected), and ones Hunter already answered for.
    bounced: dict[uuid.UUID, set[str]] = field(default_factory=dict)
    checked: set[tuple[uuid.UUID, str]] = field(default_factory=set)

    @classmethod
    async def load(cls, session: AsyncSession, contact_ids: Sequence[uuid.UUID]) -> "_History":
        history = cls()
        if not contact_ids:
            return history
        rows = await session.execute(
            select(Event.entity_id, Event.kind, Event.payload).where(
                Event.entity_type == EntityType.CONTACT,
                Event.entity_id.in_(contact_ids),
                Event.kind.in_((_BOUNCED, _CHECKED)),
            )
        )
        for contact_id, kind, payload in rows:
            email = str(payload.get("email") or "").casefold()
            if not email:
                continue
            if kind == _BOUNCED or payload.get("result") == "invalid":
                history.bounced.setdefault(contact_id, set()).add(email)
            if kind == _CHECKED:
                history.checked.add((contact_id, email))
        return history


@dataclass
class _Addresses:
    domain: str | None
    pattern: DomainPattern | None
    mx: MxCache
    domain_mx: bool | None
    verifier_available: bool

    @classmethod
    async def learn(
        cls,
        domain: str | None,
        candidates: Sequence[ContactCandidate],
        stored: Sequence[Contact],
        hunter: Hunter | None,
        mx_check: MxCheck,
    ) -> "_Addresses":
        mx = MxCache(mx_check)
        if domain is None:
            return cls(None, None, mx, None, hunter is not None)
        known = [(c.full_name, c.email) for c in candidates if c.email]
        # Only confirmed addresses: one of Teky's own guesses would just vote for itself.
        known += [
            (c.full_name, c.email)
            for c in stored
            if c.email and c.email_status is EmailStatus.VERIFIED
        ]
        reported = None
        if hunter is not None:
            found = await hunter.domain_search(domain)
            if found is not None:
                known += found.emails
                reported = found.pattern
        pattern = learn_pattern(domain, known, reported)
        return cls(domain, pattern, mx, await mx(domain), hunter is not None)

    async def guess(self, cand: ContactCandidate) -> EmailGuess | None:
        published = cand.email
        if published and await self.mx(published.split("@", 1)[1]) is False:
            published = None
        if self.domain is None and published is None:
            return None
        return infer_email(
            cand.full_name,
            self.domain or "",
            published=published,
            pattern=self.pattern,
            has_mx=self.domain_mx,
            verifier_available=self.verifier_available,
        )


async def discover_contacts(
    sessionmaker: async_sessionmaker[AsyncSession],
    company_id: uuid.UUID,
    application_id: uuid.UUID | None = None,
    *,
    http: httpx.AsyncClient,
    llm: LLM,
    settings: Settings,
    school: str | None = None,
    mx_check: MxCheck = dns_mx_check,
    budget: BraveBudget | None = None,
) -> list[tuple[Contact, Tier]]:
    async with sessionmaker() as session:
        company = await session.get(Company, company_id)
        if company is None:
            log.info("contacts.no_company", company_id=str(company_id))
            return []
        job = await _job_for(session, application_id)
        stored = list(
            await session.scalars(select(Contact).where(Contact.company_id == company_id))
        )

    # Minutes of searching, fetching and model calls, so no transaction stays open through them.
    report = DiscoveryReport()
    domain = company_domain(company)
    candidates, domain = await _gather(
        company,
        domain,
        job,
        http=http,
        llm=llm,
        settings=settings,
        school=school,
        report=report,
        budget=budget,
    )
    merged = merge_candidates(candidates)
    for cand in merged:
        cand.team = cand.team or team_from_title(cand.title, company.name)
    report.found = len(merged)
    kinds = await classify(merged, llm, settings.llm_model_fast)
    hunter_key = secret_value(settings.hunter_api_key)
    hunter = Hunter(http, hunter_key) if hunter_key else None
    addresses = await _Addresses.learn(domain, merged, stored, hunter, mx_check)
    guesses = {cand.key: await addresses.guess(cand) for cand in merged}

    async with sessionmaker() as session, session.begin():
        saved = await _save(
            session,
            company_id=company_id,
            domain=domain,
            merged=merged,
            kinds=kinds,
            guesses=guesses,
            report=report,
        )
        ranked = rank(saved.contacts, job.title if job else None)
        to_verify = [
            (c.id, c.email)
            for c, _ in ranked
            if c.id in saved.guessed
            and c.email
            and (c.id, c.email.casefold()) not in saved.history.checked
        ][: settings.contacts_hunter_verify_limit]

    verdicts = []
    if hunter is not None:
        verdicts = [(cid, email, await hunter.verify(email)) for cid, email in to_verify]
        report.verified = len(verdicts)

    async with sessionmaker() as session, session.begin():
        await _apply_verdicts(session, verdicts)
        record_event(
            session,
            EntityType.COMPANY,
            company_id,
            "contacts_discovered",
            {
                "found": report.found,
                "created": report.created,
                "updated": report.updated,
                "verified": report.verified,
                "by_source": report.by_source,
                "errors": report.errors,
                "domain": domain,
                "application_id": str(application_id) if application_id else None,
            },
        )
        ranked = await ranked_contacts(session, company_id, application_id)
    log.info("contacts.discovered", company=company.name, **report.__dict__)
    return ranked


@dataclass
class _Saved:
    contacts: list[Contact]
    guessed: set[uuid.UUID]
    history: _History


async def _save(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    domain: str | None,
    merged: Sequence[ContactCandidate],
    kinds: Mapping[str, ContactKind],
    guesses: Mapping[str, EmailGuess | None],
    report: DiscoveryReport,
) -> _Saved:
    # The company lock keeps two discoveries from adding the same person at once; the contact
    # locks keep a bounce or an edit made meanwhile from being written over.
    company = await session.get_one(Company, company_id, with_for_update=True)
    if domain and not company.domain:
        company.domain = domain
    stored = list(
        await session.scalars(
            select(Contact).where(Contact.company_id == company_id).with_for_update()
        )
    )
    by_key = {c.normalized_name: c for c in stored}
    history = await _History.load(session, [c.id for c in stored])

    guessed: set[uuid.UUID] = set()
    created: list[Contact] = []
    for cand in merged:
        kind = kinds.get(cand.key, ContactKind.OTHER)
        contact = by_key.get(cand.key)
        if contact is None:
            contact = by_key[cand.key] = _new_contact(company_id, cand, kind)
            session.add(contact)
            created.append(contact)
            changed = is_new = True
        else:
            is_new = False
            changed = _fill(contact, cand, kind)
        guess = guesses.get(cand.key)
        bounced = history.bounced.get(contact.id, set())
        open_to_guess = contact.edited_at is None or not contact.email
        if open_to_guess and guess is not None and _better(guess, contact, bounced):
            _set_email(contact, guess)
            changed = True
        if contact.email and contact.email_status in (EmailStatus.UNVERIFIED, EmailStatus.LIKELY):
            guessed.add(contact.id)
        report.updated += changed and not is_new
    report.created = len(created)
    await session.flush()
    for contact in created:
        record_event(
            session,
            EntityType.CONTACT,
            contact.id,
            "discovered",
            {"source": contact.source, "kind": contact.kind, "email_status": contact.email_status},
        )
    return _Saved(list(by_key.values()), guessed, history)


async def _apply_verdicts(
    session: AsyncSession,
    verdicts: Sequence[tuple[uuid.UUID, str, tuple[str, float | None] | None]],
) -> None:
    for contact_id, email, result in verdicts:
        if result is None:
            continue
        contact = await session.get_one(Contact, contact_id, with_for_update=True)
        if contact.email != email:
            continue
        status, score = result
        current = EmailGuess(contact.email, contact.email_status, contact.email_confidence or 0.0)
        _set_email(contact, apply_verification(current, status, score))
        # Hunter charges per check; the same answer for the same address isn't worth buying twice.
        record_event(
            session, EntityType.CONTACT, contact.id, _CHECKED, {"email": email, "result": status}
        )


async def _job_for(session: AsyncSession, application_id: uuid.UUID | None) -> Job | None:
    if application_id is None:
        return None
    return await session.scalar(
        select(Job)
        .join(Application, Application.job_id == Job.id)
        .where(Application.id == application_id)
    )


async def ranked_contacts(
    session: AsyncSession, company_id: uuid.UUID, application_id: uuid.UUID | None = None
) -> list[tuple[Contact, Tier]]:
    contacts = list(await session.scalars(select(Contact).where(Contact.company_id == company_id)))
    job = await _job_for(session, application_id)
    return rank(contacts, job.title if job else None)
