import re
from collections.abc import Mapping, Sequence
from enum import StrEnum

from playwright.async_api import Page

from teky.apply.answers.llm import is_essay
from teky.apply.answers.rules import asks_county
from teky.apply.form import PAGE_CHROME_JS, FormField
from teky.apply.profile import Schema
from teky.apply.sheet import Answer, AnswerSheet, FileRef, is_placeholder


class Reason(StrEnum):
    REQUIRED_UNANSWERED = "required_unanswered"
    LOW_CONFIDENCE = "low_confidence"
    UPLOAD_FAILED = "upload_failed"


class Escalation(Schema):
    reason: Reason
    detail: str
    field_key: str | None = None


class Verdict(Schema):
    reasons: list[Escalation]

    @property
    def needs_human(self) -> bool:
        return bool(self.reasons)


class PageSignals(Schema):
    captcha: str | None = None
    login_wall: bool = False
    confirmation: bool = False


# Invisible reCAPTCHA (v3, or v2 with size=invisible) sits on plenty of forms that submit fine,
# so only a widget someone would have to click or solve counts.
_SIGNALS_JS = """() => {
  const shown = (el) => el.checkVisibility({ visibilityProperty: true });
  // A widget rendered invisible from script (Lever's hCaptcha) leaves its container showing,
  // and only its hidden iframes give it away.
  const frames = (el) => [...el.querySelectorAll("iframe")];
  const solvable = (el) =>
    shown(el) &&
    el.getAttribute("data-size") !== "invisible" &&
    !/[?&]size=invisible/.test(el.getAttribute("src") || "") &&
    (frames(el).length === 0 || frames(el).some(shown));
  const kinds = [
    ["recaptcha", ".g-recaptcha, iframe[src*='recaptcha'], iframe[title*='reCAPTCHA']"],
    ["hcaptcha", ".h-captcha, iframe[src*='hcaptcha']"],
    ["turnstile", ".cf-turnstile, iframe[src*='challenges.cloudflare.com']"],
    ["datadome", "iframe[src*='captcha-delivery.com'], iframe[title*='DataDome' i]"],
  ];
  let captcha =
    kinds.find(([, selector]) => [...document.querySelectorAll(selector)].some(solvable))?.[0] ??
    null;
  // Cloudflare's own bot-check page draws its widget in a closed shadow root, leaving only the
  // hidden response input. On a real form that input is an invisible Turnstile and doesn't count.
  if (
    !captcha &&
    document.querySelector("input[name=cf-turnstile-response]") &&
    ![...document.querySelectorAll("input:not([type=hidden]), select, textarea")].some(shown)
  ) {
    captcha = "turnstile";
  }

  const visible = (selector) => [...document.querySelectorAll(selector)].filter(shown);
  // The site's page footer carries its account links, which say nothing about this page.
  const pageFooter = __PAGE_CHROME__;
  const words = visible("button, a, h1, h2, h3, [role=button], input[type=submit]")
    .filter((el) => !pageFooter(el))
    .map((el) => (el.innerText || el.value || "").toLowerCase())
    .join(" | ");
  const applicationish = visible("input[type=file], textarea").length > 0;
  // A styled drop zone hides its file input, so open fields count against a login wall too: a
  // sign-in form asks for two at most, and a header's "Sign in" link doesn't make a long form
  // one. Not toward a form, though: a thank-you page may offer a signup or a job search.
  const typed = visible(
    "input[type=text], input[type=email], input[type=tel], input[type=url], " +
      "input[type=number], input:not([type]), select"
  ).filter((el) => !el.closest("header, nav, [role=search]"));
  const loginWall =
    visible("input[type=password]").length > 0 ||
    (!applicationish &&
      typed.length < 3 &&
      /\\b(sign in|log in|create (an )?account)\\b/.test(words));

  const text = (document.body.innerText || "").slice(0, 5000);
  return { captcha, login_wall: loginWall, form: applicationish, text };
}""".replace("__PAGE_CHROME__", PAGE_CHROME_JS)


CONFIRMATION = re.compile(
    r"thank(s| you) for (applying|your application|your interest)"
    r"|application (has been |was )?(successfully )?(submitted|received)"
    # IBM: "You have successfully submitted your IBM job application".
    r"|successfully (submitted|applied)"
    # Any apostrophe, straight or curly.
    r"|we(.ve| have) received your application",
    re.IGNORECASE,
)


async def read_signals(page: Page) -> PageSignals:
    seen = await page.evaluate(_SIGNALS_JS)
    return PageSignals(
        captcha=seen["captcha"],
        login_wall=seen["login_wall"],
        confirmation=not seen["form"] and bool(CONFIRMATION.search(seen["text"])),
    )


def decide(
    fields: Sequence[FormField],
    sheet: AnswerSheet,
    *,
    min_confidence: float,
    failed_uploads: Mapping[str, str] | None = None,
    fill_essay_drafts: bool = False,
) -> Verdict:
    """Whether a person has to look at the answers before this application can be submitted,
    and why. What the page itself puts in the way is the adapter's detect_blockers.

    `failed_uploads` maps a file field's key to what went wrong attaching it.
    """
    reasons: list[Escalation] = []
    why_unanswered = {u.field_key: u.reason for u in sheet.unanswered}
    for field in fields:
        answer = sheet.answer_for(field.key)
        if answer is None:
            if field.required or _county_on_page(field):
                reasons.append(
                    Escalation(
                        reason=Reason.REQUIRED_UNANSWERED,
                        detail=f"{field.label}: {why_unanswered.get(field.key, 'no answer')}",
                        field_key=field.key,
                    )
                )
        elif _drafted_letter(answer):
            # Teky wrote this one, so it is read before it goes, however sure the model was.
            reasons.append(
                Escalation(
                    reason=Reason.LOW_CONFIDENCE,
                    detail=f"{field.label}: cover letter drafted: read it before submitting",
                    field_key=field.key,
                )
            )
        elif answer.confidence < min_confidence and not (
            fill_essay_drafts and _essay_draft(field, answer)
        ):
            reasons.append(
                Escalation(
                    reason=Reason.LOW_CONFIDENCE,
                    detail=f"{field.label}: {answer.confidence:.2f} from {answer.source}",
                    field_key=field.key,
                )
            )
    for key, error in (failed_uploads or {}).items():
        reasons.append(Escalation(reason=Reason.UPLOAD_FAILED, detail=error, field_key=key))
    return Verdict(reasons=reasons)


def _county_on_page(field: FormField) -> bool:
    # Whatever a county box already holds (a site's or an earlier draft's guess) is not his
    # answer. When his saved county applies, Teky fills it and this is never reached.
    value = field.current_value
    values = [value] if isinstance(value, str) else value or []
    return asks_county(field) and any(not is_placeholder(v) for v in values)


# Below this the model itself doubts its draft, so it stops even when drafts are filled.
ESSAY_FILL_FLOOR = 0.4


def _essay_draft(field: FormField, answer: Answer) -> bool:
    return answer.source == "llm" and is_essay(field) and answer.confidence >= ESSAY_FILL_FLOOR


def _drafted_letter(answer: Answer) -> bool:
    return (
        answer.source == "llm"
        and isinstance(answer.value, FileRef)
        and answer.value.kind == "cover_letter"
    )
