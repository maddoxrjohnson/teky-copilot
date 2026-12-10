import html
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import Application, Company, Job, Notification
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import NotificationKind
from teky.services.notifications.transport import Message

log = structlog.get_logger()

_DIGEST_LIST_LIMIT = 10


def combine(messages: Sequence[Message], settings: Settings) -> Message:
    if len(messages) == 1:
        return messages[0]
    link = f"{settings.web_origin.rstrip('/')}/review"
    text = [f"{len(messages)} things came up in Teky.", ""]
    body = [f"<p>{len(messages)} things came up in Teky.</p>"]
    for number, message in enumerate(messages, 1):
        text += [f"{number}. {message.subject}", "", message.text.rstrip(), ""]
        body.append(f"<h3>{number}. {html.escape(message.subject)}</h3>{message.html}<hr>")
    text.append(f"Review queue: {link}")
    body.append(f'<p><a href="{html.escape(link)}">Open the review queue</a></p>')
    return Message(
        subject=f"Teky: {len(messages)} things need you",
        text="\n".join(text) + "\n",
        html="\n".join(body),
    )


def application_link(settings: Settings, application_id: uuid.UUID | str) -> str:
    return f"{settings.web_origin.rstrip('/')}/applications/{application_id}"


async def render(session: AsyncSession, note: Notification, settings: Settings) -> Message:
    match note.kind:
        case NotificationKind.NEEDS_HUMAN:
            return await _render_needs_human(session, note.payload, settings)
        case NotificationKind.DIGEST:
            return render_digest(note.payload, settings)
        case NotificationKind.OUTREACH_REPLY:
            return render_outreach_reply(note.payload, settings)
        case NotificationKind.OUTREACH_ATTENTION:
            return render_outreach_attention(note.payload, settings)
        case NotificationKind.GMAIL_EXPIRING:
            return render_gmail_expiring(note.payload, settings)
        case NotificationKind.ATS_PASSWORD_RESET:
            return render_password_reset(note.payload, settings)


def outreach_link(settings: Settings) -> str:
    return f"{settings.web_origin.rstrip('/')}/outreach"


def render_outreach_reply(payload: dict[str, Any], settings: Settings) -> Message:
    who = payload.get("contact") or payload.get("from") or "Someone"
    subject = payload.get("subject") or "your email"
    snippet = payload.get("snippet") or ""
    link = outreach_link(settings)
    text = (
        f"{who} replied to {subject}.\n\n{snippet}\n\nFollow-ups for this thread are off.\n{link}\n"
    )
    body = (
        f"<p><b>{html.escape(who)}</b> replied to {html.escape(subject)}.</p>"
        f"<blockquote>{html.escape(snippet)}</blockquote>"
        "<p>Follow-ups for this thread are off.</p>"
        f'<p><a href="{html.escape(link)}">Open outreach</a></p>'
    )
    return Message(subject=f"Reply from {who}", text=text, html=body)


def render_outreach_attention(payload: dict[str, Any], settings: Settings) -> Message:
    reason = payload.get("reason") or "no reason given"
    link = outreach_link(settings)
    text = f"Outreach needs you: {reason}\n\n{link}\n"
    body = (
        f"<p>Outreach needs you: {html.escape(reason)}</p>"
        f'<p><a href="{html.escape(link)}">Open outreach</a></p>'
    )
    return Message(subject="Teky outreach needs you", text=text, html=body)


def gmail_connect_link(settings: Settings) -> str:
    return f"{settings.public_url.rstrip('/')}/api/gmail/connect"


def _gmail_expires(payload: dict[str, Any]) -> str:
    at = datetime.fromisoformat(payload["expires_at"]).astimezone(UTC)
    return f"{at:%a %b} {at.day}, {at:%H:%M} UTC"


def render_gmail_expiring(payload: dict[str, Any], settings: Settings) -> Message:
    expires = _gmail_expires(payload)
    reads = "confirmations or security codes"
    if payload.get("alert_emails"):
        reads = f"job alerts, {reads}"
    connect = gmail_connect_link(settings)
    link = f"{settings.web_origin.rstrip('/')}/settings"
    gap = f"Until you reconnect, Teky can't read {reads}, and no outreach or notification goes out."
    text = (
        f"Google stops letting Teky into Gmail around {expires}, when the access from your "
        f"last connection runs out. {gap}\n\nReconnect Gmail: {connect}\n\nSettings: {link}\n"
    )
    body = (
        f"<p>Google stops letting Teky into Gmail around <b>{html.escape(expires)}</b>, when the "
        f"access from your last connection runs out. {html.escape(gap)}</p>"
        f'<p><a href="{html.escape(connect)}">Reconnect Gmail</a></p>'
        f'<p><a href="{html.escape(link)}">Open settings</a></p>'
    )
    return Message(subject="Teky: Gmail access expires tomorrow", text=text, html=body)


def render_password_reset(payload: dict[str, Any], settings: Settings) -> Message:
    site = payload.get("tenant") or "a company's site"
    link = f"{settings.web_origin.rstrip('/')}/settings"
    what = (
        f"Workday wouldn't let Teky sign in on {site}, so Teky reset the password there from "
        "the emailed link and set a new one. It replaced your own old password on that site."
    )
    where = "The new password is in Settings, Accounts Teky created (Show password)."
    text = f"{what}\n\n{where}\n{link}\n"
    body = (
        f"<p>{html.escape(what)}</p><p>{html.escape(where)}</p>"
        f'<p><a href="{html.escape(link)}">Open settings</a></p>'
    )
    return Message(subject=f"Teky reset your password on {site}", text=text, html=body)


async def _render_needs_human(
    session: AsyncSession, payload: dict[str, Any], settings: Settings
) -> Message:
    app_id = payload["application_id"]
    row = (
        await session.execute(
            select(Job.title, Company.name)
            .join(Application, Application.job_id == Job.id)
            .join(Company, Job.company_id == Company.id)
            .where(Application.id == uuid.UUID(app_id))
        )
    ).first()
    title, company = row if row is not None else ("an application", "unknown company")
    reason = payload.get("reason") or "no reason given"
    link = application_link(settings, app_id)
    label = " (Captcha)" if payload.get("status") == ApplicationStatus.CAPTCHA else ""
    text = f"{title} at {company} needs you{label}.\n\nWhy: {reason}\n\nOpen it: {link}\n"
    body = (
        f"<p><b>{html.escape(title)}</b> at {html.escape(company)} needs you{label}.</p>"
        f"<p>Why: {html.escape(reason)}</p>"
        f'<p><a href="{html.escape(link)}">Open the application</a></p>'
    )
    return Message(subject=f"Teky needs you{label}: {title} at {company}", text=text, html=body)


def _lines(
    items: Sequence[dict[str, Any]], settings: Settings, *, reason: bool = False
) -> tuple[list[str], list[str]]:
    text, rows = [], []
    for item in items[:_DIGEST_LIST_LIMIT]:
        link = application_link(settings, item["application_id"])
        why = f" ({item['reason']})" if reason and item.get("reason") else ""
        # Digests queued before the Captcha status carry no status.
        label = "Captcha: " if item.get("status") == ApplicationStatus.CAPTCHA else ""
        text.append(f"  - {label}{item['title']} at {item['company']}{why}: {link}")
        rows.append(
            f'<li>{label}<a href="{html.escape(link)}">{html.escape(item["title"])}</a> at '
            f"{html.escape(item['company'])}{html.escape(why)}</li>"
        )
    if len(items) > _DIGEST_LIST_LIMIT:
        more = len(items) - _DIGEST_LIST_LIMIT
        text.append(f"  ...and {more} more")
        rows.append(f"<li>...and {more} more</li>")
    return text, rows


def _alert_line(kind: str, payload: dict[str, Any], settings: Settings) -> tuple[str, str, str]:
    """What a held-back alert says in the digest: the line, then where its link goes."""
    settings_link = f"{settings.web_origin.rstrip('/')}/settings"
    match kind:
        case NotificationKind.GMAIL_EXPIRING:
            line = f"Gmail access runs out around {_gmail_expires(payload)}"
            return line, gmail_connect_link(settings), "Reconnect Gmail"
        case NotificationKind.ATS_PASSWORD_RESET:
            site = payload.get("tenant") or "a company's site"
            line = f"Teky reset your password on {site}; the new one is in Settings"
            return line, settings_link, "Open settings"
        case NotificationKind.OUTREACH_REPLY:
            who = payload.get("contact") or payload.get("from") or "Someone"
            line = f"{who} replied to {payload.get('subject') or 'your email'}"
            return line, outreach_link(settings), "Open outreach"
        case NotificationKind.OUTREACH_ATTENTION:
            line = f"Outreach needs you: {payload.get('reason') or 'no reason given'}"
            return line, outreach_link(settings), "Open outreach"
        case _:
            raise ValueError(f"no digest line for {kind}")


def _safe_alert_line(alert: dict[str, Any], settings: Settings) -> tuple[str, str, str]:
    # One malformed alert must not keep the whole digest from going out.
    try:
        return _alert_line(alert["kind"], alert["payload"], settings)
    except Exception:
        log.exception("notify.digest_alert_unreadable", kind=alert.get("kind"))
        return "Something else came up in Teky", settings.web_origin.rstrip("/"), "Open Teky"


def render_digest(payload: dict[str, Any], settings: Settings) -> Message:
    sections = [
        ("Waiting for your review", payload["pending_reviews"], False),
        ("Needs you", payload["needs_human"], True),
        ("Submitted today", payload["submitted_today"], False),
    ]
    text: list[str] = [f"Teky digest for {payload['date']}", ""]
    body: list[str] = [f"<h2>Teky digest for {html.escape(payload['date'])}</h2>"]
    if payload.get("gmail_lapsed"):
        # The outbox holds mail while Gmail is out, so this is only read once it's back.
        paused = (
            "Gmail was paused when this digest was made: its access had lapsed, so Teky couldn't "
            "read mail or send from your account, and this email waited until Gmail was "
            "reconnected."
        )
        text += [paused, ""]
        body.append(f"<p><b>{html.escape(paused)}</b></p>")
    for heading, items, reason in sections:
        text.append(f"{heading}: {len(items)}")
        body.append(f"<h3>{heading}: {len(items)}</h3>")
        lines, rows = _lines(items, settings, reason=reason)
        text.extend(lines)
        if rows:
            body.append(f"<ul>{''.join(rows)}</ul>")
        text.append("")
    # Only there when the stack sends nothing but the digest.
    if alerts := payload.get("alerts"):
        text.append("Also came up:")
        body.append("<h3>Also came up</h3>")
        rows = []
        for alert in alerts:
            line, link, label = _safe_alert_line(alert, settings)
            text.append(f"  - {line}. {label}: {link}")
            rows.append(f'<li>{html.escape(line)}. <a href="{html.escape(link)}">{label}</a></li>')
        body.append(f"<ul>{''.join(rows)}</ul>")
        text.append("")
    # A digest queued before practice runs existed has no such key.
    practice = payload.get("practice") or {}
    if practice.get("total"):
        line = (
            f"Practice runs in the last day: {practice['total']} "
            f"({practice['reached_review']} reached review, "
            f"{practice['needs_human']} needed a person, {practice['failed']} failed)"
        )
        text.append(line)
        body.append(f"<p>{html.escape(line)}</p>")
    if payload["pending_outreach"]:
        text.append(f"Outreach drafts waiting: {payload['pending_outreach']}")
        body.append(f"<p>Outreach drafts waiting: {payload['pending_outreach']}</p>")
    text.append(f"New jobs in the last day: {payload['new_jobs']}")
    body.append(f"<h3>New jobs in the last day: {payload['new_jobs']}</h3>")
    if payload["top_new_jobs"]:
        rows = []
        for job in payload["top_new_jobs"]:
            text.append(f"  - {job['title']} at {job['company']} (fit {job['fit_score']:.2f})")
            rows.append(
                f"<li>{html.escape(job['title'])} at {html.escape(job['company'])} "
                f"(fit {job['fit_score']:.2f})</li>"
            )
        body.append(f"<ul>{''.join(rows)}</ul>")
    link = f"{settings.web_origin.rstrip('/')}/review"
    text += ["", f"Review queue: {link}"]
    body.append(f'<p><a href="{html.escape(link)}">Open the review queue</a></p>')
    waiting = len(payload["pending_reviews"]) + len(payload["needs_human"])
    return Message(
        subject=f"Teky digest: {waiting} waiting, {len(payload['submitted_today'])} submitted",
        text="\n".join(text) + "\n",
        html="\n".join(body),
    )
