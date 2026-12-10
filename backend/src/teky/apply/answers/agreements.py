import re

from teky.apply.answers.bank import yes_no_pair
from teky.apply.answers.facts import _yes_or_no
from teky.apply.answers.questionnaire import YES_NO
from teky.apply.form import FormField
from teky.apply.sheet import (
    DETERMINISTIC_CONFIDENCE,
    Answer,
    equal_option,
    is_placeholder,
    norm,
    pick_option,
)
from teky.apply.sheet import has as _has

AGREEING = ("accept", "agree", "acknowledge")
_POLICY_WORDS = ("policy", "notice", "statement")
# Allowlist: any other word (not, SMS, recording, background, arbitration, certify, true...)
# means the box says more than a plain terms box, so it stays with him.
_PLAIN_WORDS = frozenset(
    (
        "i",
        "we",
        "you",
        "do",
        "have",
        "read",
        "reviewed",
        "review",
        "please",
        "hereby",
        "willingly",
        "the",
        "a",
        "an",
        "and",
        "of",
        "to",
        "for",
        "with",
        "by",
        "at",
        "in",
        "on",
        "my",
        "this",
        "its",
        "s",
        "application",
        "applying",
        "apply",
        "submitting",
        "submission",
        "candidate",
        "applicant",
        "site",
        "website",
        "careers",
        "data",
        "use",
        "service",
        "services",
        "conditions",
        "policy",
        "notice",
        "statement",
        "accept",
        "agree",
        "acknowledge",
        "terms",
        "privacy",
    )
)
# Words that point at terms Teky has to have read, so a label using them needs terms help text.
_POINTER_WORDS = frozenset(("above", "following", "outlined", "stated", "set", "forth"))
_COMPANY_SUFFIXES = frozenset(
    ("inc", "llc", "corp", "corporation", "co", "company", "ltd", "limited", "plc")
)
# Wordings in the help text that point at a consent he keeps for himself, a fact he'd be
# certifying, or a job requirement his profile may contradict.
HELP_BLOCKERS = (
    "sms",
    "text",
    "message",
    "record",
    "arbitration",
    "class action",
    "jury",
    "waive",
    "background",
    "criminal",
    "drug",
    "consumer report",
    "credit",
    "certif",
    "attest",
    "confirm",
    "declar",
    "warrant",
    "represent",
    "authoriz",
    "authoris",
    "permission",
    "reference",
    "previous employ",
    "past employ",
    "former employ",
    "prior employ",
    "employment history",
    "verif",
    "supervisor",
    "release",
    "liabil",
    "liable",
    "responsib",
    "harmless",
    "indemn",
    "discharge",
    "eligib",
    "sponsor",
    "citizen",
    "clearance",
    "true",
    "accurate",
    "requir",
    "relocat",
    "travel",
    "shift",
    "work history",
    "manager",
    "consent",
)
# Plain terms text talks about the company, not him; "I willingly" must not match "i will".
_FIRST_PERSON = re.compile(r"\bi (am|m|have|ve|was|will|ll)\b")
# The label speaks as him by design, but help text that does is a claim or a consent.
_ANY_FIRST_PERSON = re.compile(r"\b(i|me|my|mine|myself)\b")
# Plain terms text talks about the company, so a "you/your" claim about him stays with him.
_SECOND_PERSON = re.compile(
    r"\b(your|yours|yourself)\b"
    r"|\byou (are|re|have|ve|meet|consent|hold|possess|were|had|will|ll)\b"
    r"|\byou (agree|acknowledge|accept|understand|confirm)( that)? you\b"
)
# A requirement on "applicants" or "candidates", or any "must be/have", may be a claim about him;
# a company that "must keep" or "will have access" is not.
_REQUIREMENT = re.compile(
    r"\b(?:applicants?|candidates?)(?: \w+){0,3}? (?:be|have|hold|meet|possess)\b"
    r"|\b(?:must|need to|needs to|required to)(?: \w+){0,2}? (?:be|have|hold|meet|possess)\b"
)
# Help text addressing him may only restate the plain agreement; any other word is a claim.
_YOU = re.compile(r"\byou\b")
_YOU_HELP_WORDS = _PLAIN_WORDS | frozenset(("by", "checking", "clicking", "box", "below"))
# Pointer words need help text that is itself the terms, not "Please check this box".
_TERMS_TEXT = ("terms", "conditions", "policy", "agreement")
_PLAIN_YES_OPTIONS = frozenset(("yes", "i agree", "agree", "i accept", "accept"))
_ACK_OPTIONS = _PLAIN_YES_OPTIONS | frozenset(
    (
        "acknowledge",
        "i acknowledge",
        "acknowledged",
        "i accept i agree",
        "i agree i accept",
        "acknowledge confirm",
    )
)
# The whole label must be this read-acknowledgement; it speaks as him ("I have read"), so it
# can't pass the plain-terms checks and gets its own, with no room for any other words.
_PRIVACY_READ_ACK = re.compile(
    r"^(?:by submitting (?:an |my |this )?application(?: (?:to|with) (?P<to>[a-z0-9 ]+?))? )?"
    r"(?:i (?:acknowledge|confirm)(?: that)? )?"
    r"i have read and (?:understand|agree to) (?:the )?(?P<owner>(?:[a-z0-9]+ ){0,4}?)(?:s )?"
    r"(?:candidate |applicant )?privacy (?:notice|policy)$"
)
# The same acknowledgement worded as a request to him; it names nothing else about him.
_PRIVACY_READ_ACK_YOU = re.compile(
    r"^(?:please )?confirm(?: that)? you have read and (?:understand|agree to) (?:the )?"
    r"(?P<owner>(?:[a-z0-9]+ ){0,4}?)(?:s )?(?:recruitment |candidate |applicant )?"
    r"privacy (?:notice|policy)(?: and (?:the )?privacy (?:notice|policy))?$"
)


def _plain_terms_wording(label: str, company: str | None, terms_in_help: bool) -> bool:
    words = norm(label).split()
    text = " ".join(words)
    if not _has(text, AGREEING):
        return False
    if not (_has(text, ("terms",)) or (_has(text, ("privacy",)) and _has(text, _POLICY_WORDS))):
        return False
    own = (set(norm(company).split()) | _COMPANY_SUFFIXES) if company else set()
    allowed = _PLAIN_WORDS | _POINTER_WORDS if terms_in_help else _PLAIN_WORDS
    return all(w in allowed or w in own for w in words)


def _you_claim(help_text: str, company: str | None) -> bool:
    if not _YOU.search(help_text):
        return False
    own = (set(norm(company).split()) | _COMPANY_SUFFIXES) if company else set()
    return not all(w in _YOU_HELP_WORDS or w in own for w in help_text.split())


def _privacy_read_ack(label: str, company: str | None) -> bool:
    match = _PRIVACY_READ_ACK.match(label) or _PRIVACY_READ_ACK_YOU.match(label)
    if not match:
        return False
    own = (set(norm(company).split()) | _COMPANY_SUFFIXES) if company else set()
    named = f"{match.groupdict().get('to') or ''} {match.group('owner')}".split()
    return all(w in own for w in named)


def _lazy_ack(field: FormField, ack: bool) -> bool:
    return ack and field.kind == "combobox" and all(is_placeholder(o) for o in field.options)


def _ticked_value(field: FormField, ack: bool) -> str | list[str] | None:
    accepted = _ACK_OPTIONS if ack else _PLAIN_YES_OPTIONS
    real = [o for o in field.options if not is_placeholder(o)]
    if field.kind == "checkbox" and len(field.options) == 1:
        option = field.options[0]
        ok = norm(option) == norm(field.label) or norm(option) in accepted
        return [option] if ok else None
    if ack and field.kind in ("select", "combobox", "radio") and len(real) == 1:
        return real[0] if norm(real[0]) in _ACK_OPTIONS else None
    if _lazy_ack(field, ack):
        # A react-select keeps its rows out of the page until opened: the fill reads them, so
        # this is only a stand-in for the row it will pick.
        return "Acknowledge"
    if _yes_or_no(field):
        yes = pick_option(field.options, ["Yes"], close=False)
        if yes is None:
            return None
        return [yes] if field.kind == "checkbox" else yes
    return None


def terms_box_answer(field: FormField, company: str | None) -> Answer | None:
    """A plain accept-the-terms or privacy-policy box for the application itself."""
    label, help_text = norm(field.label), norm(field.help_text or "")
    ack = _privacy_read_ack(label, company)
    # An acknowledgement label is fully matched, so only its help text can carry a claim.
    scanned = help_text if ack else f"{label} {help_text}"
    if (
        (not ack and _FIRST_PERSON.search(label))
        or _ANY_FIRST_PERSON.search(help_text)
        or any(w in (help_text if ack else f"{label} {help_text}") for w in HELP_BLOCKERS)
        or _SECOND_PERSON.search(scanned)
        or _REQUIREMENT.search(scanned)
        or _you_claim(help_text, company)
    ):
        return None
    if not ack and not _plain_terms_wording(field.label, company, _has(help_text, _TERMS_TEXT)):
        return None
    value = _ticked_value(field, ack)
    if value is None:
        return None
    lazy = _lazy_ack(field, ack)
    return Answer(
        field_key=field.key,
        value=value,
        source="default",
        confidence=DETERMINISTIC_CONFIDENCE,
        only_among=sorted(_ACK_OPTIONS) if lazy else [],
        sole_row=lazy,
        rationale=(
            "a privacy-notice read-acknowledgement for this application; your Settings let "
            "Teky tick these"
            if ack
            else "a plain terms/privacy-policy box for this application; your Settings let "
            "Teky tick these"
        ),
    )


# A "Terms of Use & Privacy Agreement" yes/no whose help text is only these sentences. No leading
# \b: the page's <p>s are joined without a space, so a heading's last word sticks to the
# sentence ("policyby submitting"), and the match has to start inside that token.
_TERMS_READ_ACK = re.compile(
    r"(?:by submitting my application|by clicking yes below) i (?:acknowledge|confirm)(?: that)? "
    r"i have read and understand the (?P<owner>(?:[a-z0-9]+ ){0,4}?)(?:s )?"
    r"(?:privacy policy|privacy notice|terms of use|terms and conditions)"
    r"(?: and agree to be bound by (?:it|them))?\b"
)
_TERMS_HEADING_WORDS = frozenset(
    (
        "terms",
        "of",
        "use",
        "and",
        "privacy",
        "agreement",
        "policy",
        "notice",
        "acceptance",
        "conditions",
        "the",
    )
)


def terms_read_ack_answer(field: FormField, company: str | None) -> Answer | None:
    """A required yes/no titled as terms whose help text only says he has read the terms."""
    if not (field.required and _yes_or_no(field)):
        return None
    own = (set(norm(company).split()) | _COMPANY_SUFFIXES) if company else set()
    allowed = _TERMS_HEADING_WORDS | own
    label = norm(field.label)
    if not _has(label, ("terms", "privacy")) or not all(w in allowed for w in label.split()):
        return None
    help_text = norm(field.help_text or "")
    matches = list(_TERMS_READ_ACK.finditer(help_text))
    if not matches or not all(all(w in own for w in m.group("owner").split()) for m in matches):
        return None
    if not all(w in allowed for w in _TERMS_READ_ACK.sub(" ", help_text).split()):
        return None
    yes = pick_option(field.options, ["Yes"], close=False)
    if yes is None:
        return None
    return Answer(
        field_key=field.key,
        value=yes,
        source="default",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=(
            "a terms/privacy read-acknowledgement for this application; your Settings let "
            "Teky tick these"
        ),
    )


# The whole label must be this: consent for the company alone to handle his demographic
# survey answers. Sharing, retention, marketing and any claim fall outside the anchors.
_DEMOGRAPHIC_CONSENT = re.compile(
    r"^(?:by checking this box )?i (?:hereby )?consent to (?P<owner>(?:[a-z0-9]+ ){1,4}?)(?:s )?"
    r"(?:(?:collecting|storing|processing|using)(?: and| or| and or)? ){1,4}"
    r"my responses to (?:the |these )?demographic (?:data )?"
    r"(?:surveys?|questions?|questionnaires?)(?: (?:above|below))?$"
)


def demographic_consent_answer(field: FormField, company: str | None) -> Answer | None:
    """A lone box consenting only to the company processing his demographic survey answers."""
    match = _DEMOGRAPHIC_CONSENT.match(norm(field.label))
    if not match or not company or norm(field.help_text or ""):
        return None
    words = match.group("owner").split()
    name = set(norm(company).split())
    if not any(w in name for w in words) or not all(w in name | _COMPANY_SUFFIXES for w in words):
        return None
    if field.kind != "checkbox" or len(field.options) != 1:
        return None
    value = _ticked_value(field, ack=False)
    if value is None:
        return None
    return Answer(
        field_key=field.key,
        value=value,
        source="default",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=(
            f"a consent for {company} to process your demographic survey answers; your "
            "Settings let Teky tick these"
        ),
    )


_AGREE_OPTIONS = frozenset(("i agree", "agree", "yes i agree"))
_DISAGREE_OPTIONS = frozenset(
    ("i disagree", "disagree", "no i disagree", "i do not agree", "no i do not agree")
)
_TRUTH = r"(?:true|complete|accurate|correct)"
# The whole label must be this: that the information in the application is true. Anything
# else (age, authorization, "I did not use AI", a release) is a claim or consent of his own.
_ACCURACY_WARRANTY = re.compile(
    r"(?:by submitting (?:this|my|an) application )?"
    r"i (?:hereby )?(?:represent and warrant|represent|warrant|certify|attest|declare|confirm)"
    r"(?: under penalty of law)?(?: that)?"
    r" (?:all )?(?:the )?information"
    r"(?: (?:i have provided|i provided|provided|submitted|contained))?"
    r"(?: by me)?"
    r"(?: (?:in|on|with) (?:this|my) application(?: form)?)?"
    r"(?: and in any follow up (?:information )?requests"
    r"(?: throughout my engagement with (?P<co>[a-z0-9 ]+?))?)?"
    rf" (?:is|are) {_TRUTH}(?: (?:and )?{_TRUTH}){{0,3}}"
    r"(?: to the best of my knowledge)?"
    r"(?: and does not (?:misrepresent|omit)(?: or (?:misrepresent|omit))? any material facts?)?"
    r"(?: i (?:understand|acknowledge) that (?P<cons>[a-z0-9 ]+?) (?:will|may) "
    r"(?:result in|lead to) (?:my )?(?:immediate )?disqualification(?: from consideration)?)?"
)
_MISREPRESENT = r"(?:fabricat(?:e|ing)|misrepresent(?:ing)?|omit(?:ting)?)"
_FACT = r"(?:identity|work experience|experience|skills|education|qualifications|information)"
# A consequence clause may only name misrepresenting; "using AI will disqualify you" alone
# commits him to more than the information being true.
_CONSEQUENCE = re.compile(
    r"(?:(?:any )?(?:using|use of) ai to |providing (?:false|misleading)"
    r"(?: or (?:false|misleading))? |)"
    rf"{_MISREPRESENT}(?: or {_MISREPRESENT})?"
    rf"(?: (?:my|any|the) {_FACT}(?:(?: or| and)? {_FACT})*)?"
)


def accuracy_warranty_answer(field: FormField, company: str | None) -> Answer | None:
    """Agreeing to a warranty that the application's information is true, nothing more."""
    if norm(field.help_text or "") or field.kind not in ("select", "combobox", "radio"):
        return None
    real = [o for o in field.options if not is_placeholder(o)]
    agreeing = [o for o in real if norm(o) in _AGREE_OPTIONS]
    if len(agreeing) != 1 or any(
        o is not agreeing[0] and norm(o) not in _DISAGREE_OPTIONS for o in real
    ):
        return None
    match = _ACCURACY_WARRANTY.fullmatch(norm(field.label))
    if not match:
        return None
    own = (set(norm(company).split()) | _COMPANY_SUFFIXES) if company else set()
    if not all(w in own for w in (match.group("co") or "").split()):
        return None
    if match.group("cons") is not None and not _CONSEQUENCE.fullmatch(match.group("cons")):
        return None
    return Answer(
        field_key=field.key,
        value=agreeing[0],
        source="default",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=(
            "an accuracy warranty that this application's information is true; your Settings "
            "let Teky answer these"
        ),
    )


_NEWSLETTER_TOPIC = re.compile(
    r"\bnewsletters?\b"
    r"|\b(?:marketing|promotional) (?:e ?mails?|communications?|messages?)\b"
    r"|\btalent (?:community|network) (?:e ?mails?|communications?|newsletters?)\b"
)
_NEWSLETTER_ASK = re.compile(
    r"\b(?:would you like|do you want|receive|subscribe|sign up|opt in|join)\b"
)
# Allowlist, like _PLAIN_WORDS: any other word (terms, privacy, share, jobs, text, not,
# unsubscribe, did, removed, recruiters, team...) means the question is more than a plain
# opt-in, or one where No would mean something else, so it stays with him.
_NEWSLETTER_WORDS = frozenset(
    (
        "would",
        "you",
        "like",
        "do",
        "want",
        "to",
        "receive",
        "subscribe",
        "sign",
        "up",
        "opt",
        "in",
        "into",
        "join",
        "get",
        "our",
        "the",
        "a",
        "an",
        "from",
        "us",
        "we",
        "ll",
        "will",
        "send",
        "and",
        "your",
        "inbox",
        "directly",
        "occasional",
        "periodic",
        "updates",
        "news",
        "exclusive",
        "content",
        "newsletter",
        "newsletters",
        "marketing",
        "promotional",
        "e",
        "email",
        "emails",
        "mail",
        "mails",
        "communication",
        "communications",
        "message",
        "messages",
        "talent",
        "community",
        "network",
    )
)


def newsletter_answer(field: FormField, company: str | None) -> Answer | None:
    """He always answers No to a plain newsletter or marketing-email opt-in: it grants nothing
    and claims no fact, so it needs no Settings switch."""
    text = norm(f"{field.label} {field.help_text or ''}")
    own = (set(norm(company).split()) | _COMPANY_SUFFIXES) if company else set()
    if (
        not yes_no_pair(field)
        or not _NEWSLETTER_TOPIC.search(norm(field.label))
        or not _NEWSLETTER_ASK.search(norm(field.label))
        or not all(w in _NEWSLETTER_WORDS or w in own for w in text.split())
    ):
        return None
    lazy = not field.options
    no = "No" if lazy else equal_option(field.options, ["No"])
    if no is None:
        return None
    return Answer(
        field_key=field.key,
        value=no,
        source="default",
        confidence=DETERMINISTIC_CONFIDENCE,
        # Only No was matched, so a menu that wasn't read must turn out to offer just Yes and No.
        exact_name=True,
        only_among=list(YES_NO) if lazy else [],
        rationale="you always answer No to a plain newsletter or marketing-email opt-in",
    )
