"""A desired-salary question gets the upper half of the range the posting names as its pay, else
just above the profile's floor. The profile's own range is for scoring jobs, never an answer."""

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass

from teky.apply.answers.facts import _Context, _Fact
from teky.apply.form import FormField
from teky.apply.sheet import has, norm

_CLAIMED = (
    "salary",
    "salaries",
    "compensation",
    "remuneration",
    "pay",
    "pays",
    "wage",
    "wages",
    "earnings",
    "ctc",
    "hourly rate",
    "pay rate",
)
_TARGET_WHAT = (
    "salary",
    "compensation",
    "pay",
    "rate",
    "annual salary",
    "yearly salary",
    "monthly salary",
    "daily rate",
    "base salary",
    "base pay",
    "hourly rate",
    "hourly pay",
    "wage",
    "wages",
)
# Kept apart from _DESIRED: "Our target salary is ..." is the employer's own statement, so
# these only count as an ask in _asks_target.
# Not bare "rate": "Target rate: 60 words per minute" isn't about pay.
_TARGET = tuple(f"target {what}" for what in _TARGET_WHAT if what != "rate")
_DESIRED = (
    *(f"{want} {what}" for want in ("desired", "expected") for what in _TARGET_WHAT),
    *(
        f"{what} {e}"
        for what in ("salary", "compensation", "pay", "rate", "wage")
        for e in ("expectation", "expectations")
    ),
    # Not "rate": "Typing rate requirements are 60 wpm" isn't about pay.
    *(
        f"{what} {e}"
        for what in ("salary", "compensation", "pay", "wage")
        for e in ("requirement", "requirements")
    ),
)
# Every label the rule claims, so a pay question it won't answer is left for the person rather
# than passed on to the model.
PAY_WORDS = (*_CLAIMED, *_DESIRED, *_TARGET)
# The box asks for one plain number, whatever kind of input it is.
_WHOLE_NUMBER = (
    "whole number",
    "whole numbers",
    "whole dollars",
    "no commas",
    "without commas",
    "do not include commas",
    "do not use commas",
    "do not enter commas",
    "don t include commas",
    "don t use commas",
    "no comma",
    "without a comma",
    "no decimals",
    "without decimals",
    "do not include decimals",
    "do not use decimals",
    "don t include decimals",
    "don t use decimals",
    "no decimal",
    "no decimal points",
    "without decimal points",
    "numbers only",
    "digits only",
)
# A yes/no pay question can carry a desired phrase ("Does this meet your salary requirements?"),
# so it's left for the person rather than answered with a range.
_YES_NO_START = ("do", "does", "did", "is", "are", "can", "could", "will", "would", "has", "have")
_YES_NO = ("acceptable", "meet your", "meets your", "align", "aligns", "aligned")
_MINIMUM = ("minimum", "min", "lowest", "least", "at least")
# "Desired salary range (min - max)" asks for a range, not a floor.
_MAXIMUM = ("maximum", "max")
# One of these anywhere, even beside a desired phrase, and the question asks for pay the
# person has had: "Desired salary (current)", "...? Please also share your current salary."
_PAST = (
    "current",
    "currently",
    "previous",
    "previously",
    "prior",
    "past",
    "last",
    "recent",
    "recently",
    "latest",
    "lately",
    "today",
    "drawn",
    "held",
    "ending",
    "final",
    "history",
    "historical",
    "present",
    "existing",
    "now",
    "former",
    "was",
    "were",
    "earn",
    "earned",
    "earning",
    "earnings",
    "making",
)
_LABEL_PERIODS = (
    ("hour", ("hour", "hourly", "hr")),
    ("day", ("day", "daily")),
    ("week", ("week", "weekly")),
    ("month", ("month", "monthly")),
    ("year", ("year", "yearly", "annual", "annually", "annum")),
)

# A k scales only a short figure. Spaced, it must stand alone, or it's "K-12" or "Key ...".
# The lookahead keeps "$90.000" from being read as ninety dollars.
_AMOUNT = (
    r"(?:\d{1,3}(?:\.\d{1,2})?(?:[kK](?![a-zA-Z\d])|\s[kK](?![a-zA-Z\d-]))"
    r"|\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?!\d|[.,]\d)"
)
_CODES = "USD|CAD|AUD|NZD|SGD|HKD|MXN|EUR|GBP|INR|JPY|CHF"
_MARK = rf"(?:(?:US|CA|C|AU|A|NZ|HK|S)\$|\$|£|€|¥|₹|\b(?:{_CODES})\s?\$?)"
# Any "/ word" or "per word" is caught, so "$40 - $60 per class" can be told apart from pay.
_UNIT = (
    r"\s*(?:(?:/|\bper\b)\s*[a-z]+|\ban?\s+(?:hour|day|week|month|year)"
    r"|hourly|daily|weekly|monthly|annually|yearly)\b"
)
_RANGE = re.compile(
    rf"(?P<mark>{_MARK})\s?(?P<low>{_AMOUNT})(?P<low_unit>{_UNIT})?\s*"
    rf"(?:-|\u2013|\u2014|\bto\b)\s*{_MARK}?\s?(?P<high>{_AMOUNT})"
    rf"(?P<code>\s*\b(?:{_CODES})\b)?(?P<unit>{_UNIT})?(?P<code_after>\s*\b(?:{_CODES})\b)?"
    r"(?P<scale>\s*(?:million|billion|mm|bn|m|b)\b)?",
    re.IGNORECASE,
)
# A question often follows the employer's own statement ("Our target range is ... Is this ok?").
_LABEL_BREAK = re.compile(r"[.?!;:\n]+")
_STATED_FIGURE = re.compile(rf"{_MARK}\s?\d")
_BARE_FIGURE = re.compile(r"\b\d{2,3}(?:,\d{3}|\s?k\b)", re.IGNORECASE)
# "(e.g. 85,000)" shows the format wanted, not the employer's figure.
_FORMAT_HINT = re.compile(r"\((?:e\.?g\b|eg\b|example|format)[^)]*\)", re.IGNORECASE)
_TARGET_WHATS = "|".join(
    re.escape(t.removeprefix("target ")) for t in sorted(_TARGET, key=len, reverse=True)
)
_TARGET_TAIL = (
    r"(?: (?:range|per|an?|hour|hourly|day|daily|week|weekly|month|monthly|year|yearly|annual"
    rf"|annually|annum|{_CODES.lower()}))*"
)
# "Target salary range: competitive. Please confirm" opens with the phrase but states the
# employer's pay, so a label that starts with it only asks when that phrase is all it says.
_ASKS_TARGET = re.compile(
    rf"^target (?:{_TARGET_WHATS}){_TARGET_TAIL}$|.*\byour target (?:{_TARGET_WHATS})\b"
)
_UNIT_PERIODS = (
    ("hour", r"hour|hr|hourly"),
    ("day", r"day|daily"),
    ("week", r"week|wk|weekly"),
    ("month", r"month|mo|monthly"),
    ("year", r"year|yr|annum|annually|yearly"),
)
_MARK_CODES = {
    "$": "USD",
    "us$": "USD",
    "ca$": "CAD",
    "c$": "CAD",
    "au$": "AUD",
    "a$": "AUD",
    "nz$": "NZD",
    "hk$": "HKD",
    "s$": "SGD",
    "£": "GBP",
    "€": "EUR",
    "¥": "JPY",
    "₹": "INR",
}
_LABEL_CURRENCIES = {
    "usd": "USD",
    "cad": "CAD",
    "aud": "AUD",
    "eur": "EUR",
    "euro": "EUR",
    "euros": "EUR",
    "gbp": "GBP",
    "pounds": "GBP",
    "sterling": "GBP",
    "inr": "INR",
    "rupees": "INR",
    "jpy": "JPY",
    "yen": "JPY",
    "chf": "CHF",
}
# The lowest pay each period plausibly has (the US minimum wage), and the highest.
_LIMITS = {
    "hour": (7.25, 1_000),
    "day": (58, 10_000),
    "week": (290, 40_000),
    "month": (1_250, 200_000),
    "year": (15_000, 2_000_000),
}
# Working periods a year is split into, to turn his yearly minimum into the posting's period.
_PER_YEAR = {"hour": 2080, "day": 260, "week": 52, "month": 12, "year": 1}
# Only nouns name the pay: "We pay $50 - $100 toward your gym" is a benefit. "Pay:" is a heading.
_MONEY_WORD = re.compile(
    r"\b(?:(?P<pay>(?:salary|salaries|compensation|wages?|base pay|pay range|pay rate|pay band"
    r"|pay scale|hourly rate)\b|pay\s?:)"
    r"|(?P<other>(?:bonus\w*|stipends?|signing|sign on|relocation|equity|rsus?|stock|allowance"
    r"|reimburse\w*|commissions?|tuition|budgets?|funding|revenue|contracts?|projects?|worth"
    r"|valued?|raised|deals?|sales|spend)\b))"
)
_SENTENCE_END = re.compile(r"[.!?;](?:\s|$)|\n")
# "$90,000 - $120,000 plus bonus": the bonus is beside the range, not it.
_ALONGSIDE = re.compile(r"[+&,(]|\b(?:plus|and|with|or)\b", re.IGNORECASE)
_LEAD_CHARS = 80
_MAX_SPREAD = 3
_LOWEST_YEARLY = _LIMITS["year"][0]
# A label naming no period asks for a yearly salary, or an hourly rate if that's what is posted.
_UNSTATED_PERIODS = ("year", "hour")


@dataclass(frozen=True, slots=True)
class _Posted:
    text: str
    low: float
    high: float
    period: str
    unit: str
    currency: str

    def middle(self) -> float:
        middle = (self.low + self.high) / 2
        if self.high < 1000:
            return int(middle * 100 + 0.5) / 100
        if self.high >= _LOWEST_YEARLY:
            return min(int(middle / 1000 + 0.5) * 1000.0, self.high)
        return float(int(middle + 0.5))

    def upper_half(self) -> str:
        symbol = _symbol(self.currency)
        return f"{_money(symbol, self.middle())} - {_money(symbol, self.high)}{self.unit}"


def _symbol(currency: str) -> str:
    return "$" if currency == "USD" else f"{currency} "


def _money(symbol: str, amount: float) -> str:
    return f"{symbol}{amount:,.0f}" if amount == int(amount) else f"{symbol}{amount:,.2f}"


def _amount(figure: str) -> float:
    digits = re.sub(r"[,\s]", "", figure)
    return float(digits[:-1]) * 1000 if digits[-1] in "kK" else float(digits)


def _says(text: str) -> str | None:
    found = list(_MONEY_WORD.finditer(" ".join(re.sub(r"[^a-z0-9:]+", " ", text.lower()).split())))
    return found[-1].lastgroup if found else None


def _currency(match: re.Match[str]) -> str:
    if code := (match["code"] or match["code_after"] or "").strip():
        return code.upper()
    mark = match["mark"].lower().replace(" ", "")
    return _MARK_CODES.get(mark) or mark.rstrip("$").upper()


def _read(match: re.Match[str]) -> _Posted | None:
    if match["scale"]:
        return None
    low, high = _amount(match["low"]), _amount(match["high"])
    # "$90-120K": the k is written once, on the top.
    if match["high"][-1] in "kK" and match["low"][-1] not in "kK" and low < 1000:
        low *= 1000
    if not 0 < low <= high <= low * _MAX_SPREAD:
        return None
    unit = " ".join((match["unit"] or match["low_unit"] or "").split())
    if unit:
        stated = [
            p for p, w in _UNIT_PERIODS if re.fullmatch(rf"(?:/|per|an?)?\s*(?:{w})", unit, re.I)
        ]
        if not stated:
            return None
        period = stated[0]
    elif high >= _LOWEST_YEARLY:
        period = "year"
    else:
        return None
    floor, ceiling = _LIMITS[period]
    if low < floor or high > ceiling:
        return None
    unit = unit if not unit or unit.startswith("/") else f" {unit}"
    mark = match["mark"].strip()
    text = f"{mark}{match['low'].strip()} - {mark}{match['high'].strip()}{unit}"
    return _Posted(text, low, high, period, unit, _currency(match))


def _named_ranges(description: str) -> Iterator[_Posted]:
    """The posting's dollar ranges a pay word names. An unnamed one is as likely a budget, a
    contract or a project's value as the pay."""
    previous_end = 0
    for match in _RANGE.finditer(description):
        ends = list(_SENTENCE_END.finditer(description, previous_end, match.start()))
        lead = description[ends[-1].end() if ends else previous_end : match.start()]
        previous_end = match.end()
        end = _SENTENCE_END.search(description, match.end())
        tail = description[match.end() : end.start() if end else len(description)]
        tail = " ".join(norm(_ALONGSIDE.split(tail, maxsplit=1)[0]).split()[:3])
        lead_says, tail_says = _says(lead[-_LEAD_CHARS:]), _says(tail)
        if "other" in (lead_says, tail_says) or "pay" not in (lead_says, tail_says):
            continue
        if posted := _read(match):
            yield posted


def posted_pay_range(description: str) -> str | None:
    return next((p.text for p in _named_ranges(description)), None)


def _label_period(label: str) -> str | None:
    # "(Salary or Hourly)" lets the person pick the basis, so it doesn't pin the period.
    label = re.sub(r"\bsalary or (?:hourly|hour|hr)\b|\b(?:hourly|hour|hr) or salary\b", " ", label)
    stated = {period for period, words in _LABEL_PERIODS if has(label, words)}
    return stated.pop() if len(stated) == 1 else None


def _label_currency(label: str) -> str | None:
    if found := re.search("[\u00a3\u20ac\u00a5\u20b9]", label):
        return _MARK_CODES[found[0]]
    return next(
        (code for word, code in _LABEL_CURRENCIES.items() if has(norm(label), (word,))), None
    )


def _states_a_figure(raw: str) -> bool:
    raw = _FORMAT_HINT.sub("", raw)
    if norm(raw).startswith("target ") and re.search(r"\d", raw):
        return True
    return bool(_STATED_FIGURE.search(raw) or _BARE_FIGURE.search(raw))


def _asks_target(label: str, raw: str) -> bool:
    return not _states_a_figure(raw) and bool(_ASKS_TARGET.match(label))


def _left_for_the_person(field: FormField, label: str) -> str | None:
    if has(norm(f"{field.label} {field.help_text or ''}"), _PAST):
        return "current or past pay is the person's to give"
    if field.is_choice:
        return "a pay question with options is the person's to pick"
    sentences = (re.sub(r"^\d+\s*", "", norm(s)) for s in _LABEL_BREAK.split(field.label))
    if any(s.split(" ", 1)[0] in _YES_NO_START for s in sentences) or has(label, _YES_NO):
        return "a yes/no pay question is the person's to answer"
    # A figure in the label is the employer's own pay, so it isn't asking for his.
    if _states_a_figure(field.label):
        return "a pay question that states its own figure is the person's to answer"
    if has(label, _MINIMUM) and not has(label, _MAXIMUM):
        return "the lowest pay the person would take is theirs to give"
    return None


def _salary(ctx: _Context, field: FormField) -> _Fact:
    label = norm(field.label)
    if missing := _left_for_the_person(field, label):
        return _Fact(None, missing=missing)
    if not (has(label, _DESIRED) or _asks_target(label, field.label)):
        return _Fact(None, missing="only a desired-salary question is filled in")
    posted = next(_named_ranges(ctx.job.description), None) if ctx.job else None
    pay = ctx.profile.salary_expectation
    if pay is None:
        # Left for the person, but with the posting's own range beside it to decide from.
        note = f"; the posting lists {posted.text}" if posted else ""
        return _Fact(None, missing=f"the profile has no salary expectation{note}")
    if posted:
        ask, period = posted.upper_half(), posted.period
        figure = max(posted.middle(), pay.min)
    else:
        symbol = _symbol(pay.currency)
        ask, period = f"{symbol}{pay.min + 10_000:,} - {symbol}{pay.min + 15_000:,}", "year"
        figure = pay.min + 10_000
    currency = _label_currency(field.label) or (posted and posted.currency) or pay.currency
    wanted = _label_period(label)
    if currency != pay.currency:
        missing = f"the pay asked for is in {currency}, not {pay.currency}"
    elif period not in ((wanted,) if wanted else _UNSTATED_PERIODS):
        missing = f"the question asks for {wanted or 'yearly'} pay, not {ask}"
    else:
        # A box that takes one number gets the figure through the alias; the answer itself is
        # the range unless the label asks for whole numbers. His minimum is yearly, so no
        # alias is offered for hourly or monthly pay; a whole-number ask there gets one figure
        # in the posting's own period, with the minimum converted and rounded up.
        yearly = period == "year"
        whole = has(norm(f"{field.label} {field.help_text or ''}"), _WHOLE_NUMBER)
        plain = f"{figure:.0f}"
        answer = plain if yearly and whole else ask
        if whole and posted and not yearly:
            answer = f"{max(int(posted.middle() + 0.5), math.ceil(pay.min / _PER_YEAR[period]))}"
        return _Fact(answer, aliases=(plain,) if yearly else ())
    return _Fact(None, missing=missing)
