import uuid
from datetime import timedelta
from typing import Any

import structlog

from teky.ingest.gmail import GmailAuthError
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenStoreError
from teky.network.brave import brave_budget
from teky.services import contacts, outreach, suggestions
from teky.worker.base import master_resume, preferences, scheduled_run, with_gmail

log = structlog.get_logger()


async def send_outreach(ctx: dict[str, Any]) -> dict[str, Any]:
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    if (prefs := preferences(settings, "worker.outreach_not_configured")) is None:
        return {}
    async with scheduled_run(
        ctx, "worker.send_outreach_skipped", late_after=timedelta(minutes=5)
    ) as running:
        if not running:
            return {"skipped": 1}
        try:
            async with open_gmail(sessionmaker, settings) as gmail:
                report = await outreach.send_due_emails(sessionmaker, gmail, prefs=prefs)
        except (GmailAuthError, TokenStoreError) as exc:
            log.error("worker.outreach_gmail_unavailable", error=str(exc))
            return {"blocked": await outreach.flag_blocked(sessionmaker, prefs=prefs) or str(exc)}
        counts: dict[str, Any] = {o.value: report.count(o) for o in outreach.SendOutcome}
        if report.blocked:
            counts["blocked"] = report.blocked
        return counts


async def track_outreach(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    if (prefs := preferences(settings, "worker.outreach_not_configured")) is None:
        return {}
    if (master := master_resume(settings, "worker.outreach_no_master")) is None:
        return {}
    async with scheduled_run(
        ctx, "worker.track_outreach_skipped", late_after=timedelta(minutes=15)
    ) as running:
        if not running:
            return {"skipped": 1}
        return await outreach.run_tracking(
            sessionmaker,
            with_mail=lambda read: with_gmail(ctx, "worker.outreach_gmail_unavailable", read),
            llm=ctx["llm"],
            master=master,
            settings=settings,
            prefs=prefs,
        )


async def discover_contacts(
    ctx: dict[str, Any], company_id: str, application_id: str | None = None
) -> int:
    settings = ctx["settings"]
    if (master := master_resume(settings, "worker.contacts_no_master")) is None:
        return 0
    ranked = await contacts.discover_contacts(
        ctx["sessionmaker"],
        uuid.UUID(company_id),
        uuid.UUID(application_id) if application_id else None,
        http=ctx["http"],
        llm=ctx["llm"],
        settings=settings,
        school=contacts.candidate_school(settings, master),
        budget=brave_budget(ctx.get("redis"), settings),
    )
    return len(ranked)


async def suggest_outreach(ctx: dict[str, Any], application_id: str) -> int:
    settings = ctx["settings"]
    if (prefs := preferences(settings, "worker.suggest_not_configured")) is None:
        return 0
    if (master := master_resume(settings, "worker.suggest_no_master")) is None:
        return 0
    drafted = await suggestions.suggest_outreach(
        ctx["sessionmaker"],
        uuid.UUID(application_id),
        http=ctx["http"],
        llm=ctx["llm"],
        master=master,
        settings=settings,
        prefs=prefs,
        budget=brave_budget(ctx.get("redis"), settings),
    )
    return len(drafted)
