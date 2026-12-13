import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum

from rapidfuzz import fuzz

from teky.ats.base import AtsJob
from teky.config import get_settings
from teky.domain.enums import Workplace
from teky.domain.jobs import JobPosting, normalize_text, same_url

TITLE_WEIGHT = 0.65
LOCATION_WEIGHT = 0.25
RECENCY_WEIGHT = 0.10
# Two near-equal candidates mean the posting can't tell them apart, e.g. one title in two cities.
AMBIGUITY_MARGIN = 0.03
AMBIGUITY_PENALTY = 0.10
# Location and recency can't rescue a title below this; on their own they are worth 0.35.
MIN_TITLE = 0.92


class Level(IntEnum):
    INTERN = 0
    ENTRY = 1
    MID = 2
    SENIOR = 3
    STAFF = 4
    PRINCIPAL = 5
    LEAD = 6
    # Numbered grades past 3, the way Capital One titles "Full Stack Engineer 4" and "5".
    GRADE_4 = 7
    GRADE_5 = 8
    GRADE_6 = 9


# Longest phrases first so "new grad" is consumed before "grad" could be.
_LEVEL_PHRASES: tuple[tuple[str, Level], ...] = (
    ("university graduate", Level.ENTRY),
    ("new graduate", Level.ENTRY),
    ("early career", Level.ENTRY),
    ("entry level", Level.ENTRY),
    ("new grad", Level.ENTRY),
    ("mid level", Level.MID),
    ("internship", Level.INTERN),
    ("intern", Level.INTERN),
    ("co op", Level.INTERN),
    ("coop", Level.INTERN),
    ("graduate", Level.ENTRY),
    ("junior", Level.ENTRY),
    ("jr", Level.ENTRY),
    ("i", Level.ENTRY),
    ("1", Level.ENTRY),
    ("ii", Level.MID),
    ("2", Level.MID),
    ("intermediate", Level.MID),
    ("senior", Level.SENIOR),
    ("sr", Level.SENIOR),
    ("iii", Level.SENIOR),
    ("3", Level.SENIOR),
    ("4", Level.GRADE_4),
    ("5", Level.GRADE_5),
    ("6", Level.GRADE_6),
    ("staff", Level.STAFF),
    ("principal", Level.PRINCIPAL),
    ("distinguished", Level.PRINCIPAL),
    ("lead", Level.LEAD),
)
_LEVEL_PATTERNS = tuple(
    (re.compile(rf"\b{re.escape(phrase)}\b"), level) for phrase, level in _LEVEL_PHRASES
)

# Missing on one side is weaker evidence than a clash, and alerts drop "I" far more often than
# they drop "Intern".
_ONE_SIDED_LEVEL_PENALTY = {
    Level.INTERN: 0.30,
    Level.ENTRY: 0.04,
    Level.MID: 0.04,
    Level.SENIOR: 0.15,
    Level.STAFF: 0.18,
    Level.PRINCIPAL: 0.18,
    Level.LEAD: 0.15,
    Level.GRADE_4: 0.15,
    Level.GRADE_5: 0.15,
    Level.GRADE_6: 0.15,
}
_LEVEL_CLASH_FACTOR = 0.55

# Words that make another role out of the same title, like levels do: "Security Engineer" and
# "Security Engineer Manager" are different jobs.
_ROLE_WORDS = frozenset(
    {
        "manager", "management", "director", "head", "vp", "president", "chief", "contract",
        "contractor", "freelance", "temporary", "android", "ios", "mobile",
    }
)  # fmt: skip

_ABBREVIATIONS = {
    "swe": "software engineer",
    "sde": "software development engineer",
    "eng": "engineer",
    "engr": "engineer",
    "ml": "machine learning",
    "ai": "artificial intelligence",
    "mgr": "manager",
    "dev": "developer",
    "fullstack": "full stack",
    "ba": "business analyst",
    "bsa": "business systems analyst",
    "sr": "senior",
}
_TITLE_NOISE = frozenset(
    {"remote", "hybrid", "onsite", "us", "usa", "full", "time", "fulltime", "m", "f", "d", "w"}
)

# fmt: off
_US_STATES = {
    "al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas", "ca": "california",
    "co": "colorado", "ct": "connecticut", "de": "delaware", "fl": "florida", "ga": "georgia",
    "hi": "hawaii", "id": "idaho", "il": "illinois", "in": "indiana", "ia": "iowa",
    "ks": "kansas", "ky": "kentucky", "la": "louisiana", "me": "maine", "md": "maryland",
    "ma": "massachusetts", "mi": "michigan", "mn": "minnesota", "ms": "mississippi",
    "mo": "missouri", "mt": "montana", "ne": "nebraska", "nv": "nevada", "nh": "new hampshire",
    "nj": "new jersey", "nm": "new mexico", "ny": "new york", "nc": "north carolina",
    "nd": "north dakota", "oh": "ohio", "ok": "oklahoma", "or": "oregon", "pa": "pennsylvania",
    "ri": "rhode island", "sc": "south carolina", "sd": "south dakota", "tn": "tennessee",
    "tx": "texas", "ut": "utah", "vt": "vermont", "va": "virginia", "wa": "washington",
    "wv": "west virginia", "wi": "wisconsin", "wy": "wyoming", "dc": "district of columbia",
}
# fmt: on
_STATE_NAMES = frozenset(_US_STATES.values())
_CITY_ALIASES = {
    "nyc": "new york",
    "new york city": "new york",
    "sf": "san francisco",
    "washington d c": "washington",
    "washington dc": "washington",
}
# Big US cities whose Canadian namesakes are too small to post jobs; London, Kingston, Waterloo
# and the like are left out because their Canadian towns do. Each has its state, for a posting
# that leaves it off ("San Francisco").
_US_CITY_STATES = {
    "seattle": "washington", "san francisco": "california", "new york": "new york",
    "los angeles": "california", "san jose": "california", "san diego": "california",
    "austin": "texas", "boston": "massachusetts", "chicago": "illinois", "denver": "colorado",
    "atlanta": "georgia", "dallas": "texas", "houston": "texas", "phoenix": "arizona",
    "philadelphia": "pennsylvania", "pittsburgh": "pennsylvania", "minneapolis": "minnesota",
    "detroit": "michigan", "nashville": "tennessee", "raleigh": "north carolina",
    "charlotte": "north carolina", "salt lake city": "utah", "miami": "florida",
    "baltimore": "maryland", "sunnyvale": "california", "mountain view": "california",
    "palo alto": "california", "redmond": "washington",
}  # fmt: skip
_US_CITIES = frozenset(_US_CITY_STATES)
# Areas a posting names where a town would go.
_AREAS = frozenset(
    {"europe", "asia", "africa", "north america", "south america", "latin america", "americas"}
    | {"bay area", "east coast", "west coast", "midwest", "northeast", "southwest", "southeast"}
)
_COUNTRIES = frozenset({"us", "usa", "united states", "united states of america", "america"})
# Boards list one role once per country it hires in, and an alert from the US means the US one.
# Maps each spelling to one name, so "UK" and "England" are the same country.
_FOREIGN = {
    "united kingdom": "united kingdom", "uk": "united kingdom", "u k": "united kingdom",
    "england": "united kingdom", "great britain": "united kingdom", "scotland": "united kingdom",
    "wales": "united kingdom", "northern ireland": "united kingdom",
    "germany": "germany", "deutschland": "germany",
    "south korea": "south korea", "korea": "south korea", "republic of korea": "south korea",
    "uae": "united arab emirates", "united arab emirates": "united arab emirates",
    "czechia": "czech republic", "czech republic": "czech republic", "turkiye": "turkey",
    **{
        name: name
        for name in (
            "canada", "mexico", "brazil", "argentina", "colombia", "chile", "uruguay",
            "costa rica", "ireland", "france", "spain", "portugal", "netherlands", "belgium",
            "luxembourg", "switzerland", "austria", "italy", "greece", "poland", "romania",
            "bulgaria", "hungary", "ukraine", "lithuania", "latvia", "estonia", "serbia",
            "croatia", "slovakia", "slovenia", "sweden", "norway", "denmark", "finland",
            "iceland", "turkey", "israel", "egypt", "nigeria", "kenya", "south africa",
            "morocco", "saudi arabia", "qatar", "india", "pakistan", "bangladesh", "sri lanka",
            "china", "hong kong", "taiwan", "japan", "vietnam", "thailand", "indonesia",
            "malaysia", "philippines", "singapore", "australia", "new zealand",
        )
    },
}  # fmt: skip
FOREIGN_COUNTRY_NAMES = frozenset(_FOREIGN)
# Towns that are only ever abroad. Names a US town shares (Cambridge, Vancouver, Birmingham,
# Manchester, Athens, Rome, Dublin, Melbourne, Vienna, Paris, Warsaw, Amsterdam, Hamburg, Cairo,
# Lisbon, Milan, Delhi, Brisbane, Cologne, Stockholm, Brussels, Prague, Manila) are left out; a
# country word still rejects them ("Dublin, Ireland") and "Paris, TX" keeps its state first.
_FOREIGN_CITIES = {
    **dict.fromkeys(("london", "edinburgh", "glasgow", "belfast"), "united kingdom"),
    **dict.fromkeys(
        ("bangalore", "bengaluru", "hyderabad", "pune", "chennai", "mumbai", "new delhi",
         "gurgaon", "gurugram", "noida", "kolkata"), "india"),
    **dict.fromkeys(("berlin", "munich", "frankfurt"), "germany"),
    "lyon": "france",
    **dict.fromkeys(("toronto", "montreal", "ottawa", "calgary"), "canada"),
    **dict.fromkeys(("sydney",), "australia"),
    **dict.fromkeys(("krakow", "wroclaw"), "poland"),
    **dict.fromkeys(("madrid", "barcelona"), "spain"),
    **dict.fromkeys(("tokyo", "osaka"), "japan"),
    **dict.fromkeys(("shanghai", "beijing", "shenzhen"), "china"),
    **dict.fromkeys(("mexico city", "guadalajara"), "mexico"),
    "tel aviv": "israel", "zurich": "switzerland", "copenhagen": "denmark", "oslo": "norway",
    "helsinki": "finland", "budapest": "hungary", "bucharest": "romania", "istanbul": "turkey",
    "sao paulo": "brazil", "bogota": "colombia", "buenos aires": "argentina",
    "jakarta": "indonesia", "kuala lumpur": "malaysia", "bangkok": "thailand",
    "seoul": "south korea", "taipei": "taiwan", "dubai": "united arab emirates",
    "lagos": "nigeria", "nairobi": "kenya", "cape town": "south africa",
    "johannesburg": "south africa", "kyiv": "ukraine", "vilnius": "lithuania",
}  # fmt: skip
# Regions that only exist abroad; "Ontario" and "Alberta" are left out, US towns share them.
_FOREIGN_REGIONS = {
    **dict.fromkeys(("karnataka", "maharashtra", "telangana", "tamil nadu", "haryana"), "india"),
    "quebec": "canada",
    "british columbia": "canada",
}
_FOREIGN_PLACES = {**_FOREIGN_CITIES, **_FOREIGN_REGIONS}
# Written after the town ("Toronto, ON"); none is a US state code, but "ON-SITE" is a word, so
# the code must be a whole piece: capitals, then a comma, a bracket, a dash (not before
# "site"; an unspaced hyphen only before remote or hybrid), remote or hybrid, a postal code or
# the end.
_PROVINCE_CODES = r"(?:ON|BC|QC|AB|MB|NS|NB|NL|PE|SK|YT|NT|NU)"
_PROVINCE = re.compile(
    rf",\s*{_PROVINCE_CODES}"
    r"(?=\s*$|\s*,|\s*\)|\s*\(|\s+-(?!\s*(?i:site)\b)|\s*[\u2013\u2014](?!\s*(?i:site)\b)"
    r"|-(?=(?i:remote|hybrid)\b)|\s+(?=(?i:remote|hybrid)\b)"
    r"|\s*[A-Z]\d[A-Z]\s?\d[A-Z]\d|\s+[A-Z]\d[A-Z]\b)"
)
# "Toronto, ON, CA": after a province the CA is Canada's code, not California's.
_PROVINCE_CA = re.compile(
    rf"(,\s*{_PROVINCE_CODES}\s*),\s*CAN?"
    r"(?=\s*$|\s*[,()\-\u2013\u2014]|\s+(?=(?i:remote|hybrid)\b))"
)
# Workday writes the country as a code ("GB-LND-London"). Only there: "IN", "CA" and "DE" are
# US states everywhere else.
_ISO_COUNTRIES = {
    "gb": "united kingdom", "ie": "ireland", "de": "germany", "fr": "france", "es": "spain",
    "pt": "portugal", "nl": "netherlands", "be": "belgium", "ch": "switzerland",
    "at": "austria", "it": "italy", "se": "sweden", "no": "norway", "dk": "denmark",
    "fi": "finland", "pl": "poland", "ro": "romania", "cz": "czech republic",
    "hu": "hungary", "tr": "turkey", "il": "israel", "in": "india", "cn": "china",
    "jp": "japan", "kr": "south korea", "sg": "singapore", "my": "malaysia", "ph": "philippines",
    "id": "indonesia", "th": "thailand", "vn": "vietnam", "tw": "taiwan", "hk": "hong kong",
    "au": "australia", "nz": "new zealand", "ca": "canada", "mx": "mexico", "br": "brazil",
    "ar": "argentina", "co": "colombia", "cl": "chile", "ae": "united arab emirates",
    "sa": "saudi arabia", "za": "south africa", "eg": "egypt", "ng": "nigeria", "ke": "kenya",
    "gr": "greece", "uy": "uruguay", "cr": "costa rica", "lt": "lithuania", "lv": "latvia",
    "ee": "estonia", "rs": "serbia", "hr": "croatia", "sk": "slovakia", "si": "slovenia",
    "bg": "bulgaria", "ua": "ukraine", "lu": "luxembourg", "is": "iceland", "pk": "pakistan",
    "bd": "bangladesh", "lk": "sri lanka", "qa": "qatar",
}  # fmt: skip
_ZIP = re.compile(r"\b\d{5}(?:\s\d{4})?\b")
# LinkedIn's "Greater Richmond Region" is the metro area around the city.
_METRO = re.compile(r"^greater (.+?)(?: (?:metropolitan|metro|region|area))*$")
_REMOTE = re.compile(r"\b(remote|anywhere|work from home)\b", re.IGNORECASE)
_ALTERNATIVES = re.compile(r";|\||\s/\s|\bor\b|\n")
_WORKDAY_LOCATION = re.compile(r"^([A-Z]{2})-([A-Z0-9]{1,3})-(.+)$")


@dataclass(frozen=True, slots=True)
class Resolution:
    job: AtsJob | None
    confidence: float
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Place:
    remote: bool = False
    city: str | None = None
    region: str | None = None
    country: str | None = None
    # Every country the piece names; country keeps one, for matching.
    countries: frozenset[str] = frozenset()


def resolve(
    posting: JobPosting, ats_jobs: Iterable[AtsJob], *, threshold: float | None = None
) -> Resolution:
    threshold = get_settings().ats_match_threshold if threshold is None else threshold
    scored = sorted(
        (_score(posting, job) for job in ats_jobs), key=lambda r: r.confidence, reverse=True
    )
    if not scored:
        return Resolution(None, 0.0, ("no ATS jobs to compare",))

    best = scored[0]
    assert best.job is not None
    confidence, reasons = best.confidence, list(best.reasons)
    runner_up = next((r for r in scored[1:] if r.job and r.job.job_id != best.job.job_id), None)
    if (
        confidence < 1.0
        and runner_up is not None
        and runner_up.job is not None
        and confidence - runner_up.confidence < AMBIGUITY_MARGIN
    ):
        confidence -= AMBIGUITY_PENALTY
        reasons.append(f"ambiguous with {runner_up.job.title!r} ({runner_up.job.location})")

    if confidence < threshold:
        reasons.append(f"best candidate {best.job.title!r} is below {threshold:.2f}")
        return Resolution(None, round(confidence, 3), tuple(reasons))
    return Resolution(best.job, round(confidence, 3), tuple(reasons))


def _score(posting: JobPosting, job: AtsJob) -> Resolution:
    if posting.ats_provider is job.provider and posting.ats_job_id == job.job_id:
        return Resolution(job, 1.0, ("same ATS job id",))
    if any(
        same_url(seen, known)
        for seen in (posting.apply_url, posting.url)
        for known in (job.apply_url, *job.other_urls)
    ):
        return Resolution(job, 1.0, ("same apply URL",))

    title, title_reasons = title_similarity(posting.title, job.title)
    place, place_reason = location_agreement(
        posting.location, posting.workplace, job.location, job.workplace
    )
    recent, recent_reason = recency_agreement(posting.posted_at, job.posted_at)
    if title < MIN_TITLE:
        title_reasons.append(f"title below {MIN_TITLE:.2f}")
        title = 0.0
    # Squaring the title score keeps a strong location from carrying a merely similar title.
    confidence = TITLE_WEIGHT * title**2 + LOCATION_WEIGHT * place + RECENCY_WEIGHT * recent
    reasons = (*title_reasons, place_reason, recent_reason)
    return Resolution(job, max(0.0, min(confidence, 1.0)), reasons)


def title_similarity(a: str, b: str) -> tuple[float, list[str]]:
    core_a, levels_a = _split_title(a)
    core_b, levels_b = _split_title(b)
    # Not token_set_ratio: it scores a title contained in a longer one as identical, and the
    # extra words ("Android", "Infrastructure") are usually what make it a different job.
    score = fuzz.token_sort_ratio(core_a, core_b) / 100
    reasons = [f"title words {score:.2f}: {a!r} vs {b!r}"]

    roles_a, roles_b = (
        _ROLE_WORDS.intersection(core_a.split()),
        _ROLE_WORDS.intersection(core_b.split()),
    )
    if roles_a != roles_b:
        score *= _LEVEL_CLASH_FACTOR
        reasons.append(f"role clash: {sorted(roles_a)} vs {sorted(roles_b)}")

    if levels_a and levels_b:
        if levels_a.isdisjoint(levels_b):
            score *= _LEVEL_CLASH_FACTOR
            reasons.append(f"level clash: {_names(levels_a)} vs {_names(levels_b)}")
    elif levels_a or levels_b:
        one_sided = levels_a or levels_b
        score -= max(_ONE_SIDED_LEVEL_PENALTY[level] for level in one_sided)
        reasons.append(f"level only on one side: {_names(one_sided)}")
    return max(score, 0.0), reasons


def _split_title(title: str) -> tuple[str, set[Level]]:
    words = []
    for word in normalize_text(title).split():
        words.extend(_ABBREVIATIONS.get(word, word).split())
    text = " ".join(w for w in words if w not in _TITLE_NOISE)
    levels: set[Level] = set()
    for pattern, level in _LEVEL_PATTERNS:
        text, found = pattern.subn(" ", text)
        if found:
            levels.add(level)
    return " ".join(text.split()), levels


def _names(levels: set[Level]) -> str:
    return "/".join(sorted(level.name.lower() for level in levels))


def location_agreement(
    a: str | None, workplace_a: Workplace, b: str | None, workplace_b: Workplace
) -> tuple[float, str]:
    places_a = _places(a, workplace_a)
    places_b = _places(b, workplace_b)
    if not places_a or not places_b:
        return 0.7, "location unknown on one side"

    best, reason = 0.0, f"location clash: {a!r} vs {b!r}"
    for pa in places_a:
        for pb in places_b:
            if pa.country and pb.country and pa.country != pb.country:
                continue
            score, why = _place_agreement(pa, pb)
            if score > best:
                best, reason = score, why
    return best, reason


def countries(location: str | None, workplace: Workplace) -> set[str | None]:
    """The countries a location names; None for a place that names none."""
    named: set[str | None] = set()
    for place in _places(location, workplace):
        named |= place.countries or {None}
    return named


def same_city(a: str | None, workplace_a: Workplace, b: str | None, workplace_b: Workplace) -> bool:
    return any(
        pa.city and pb.city and _city_agreement(pa, pb)[0] == 1.0
        for pa in _places(a, workplace_a)
        for pb in _places(b, workplace_b)
        if not (pa.country and pb.country and pa.country != pb.country)
    )


def _place_agreement(a: _Place, b: _Place) -> tuple[float, str]:
    if a.city and b.city:
        return _city_agreement(a, b)
    if a.remote and b.remote:
        return 1.0, "both remote"
    if a.region and b.region:
        if a.region == b.region:
            return 0.85, f"same state ({a.region})"
        return 0.0, f"different states ({a.region} vs {b.region})"
    # A remote role often lists the office it reports to, and job sites show a remote role
    # in the reader's own city, so this is weak, not a clash.
    if a.remote or b.remote:
        same_country = a.country is not None and a.country == b.country
        return (0.5 if same_country else 0.4), "remote on one side only"
    return 0.7, "location too coarse to compare"


def _city_agreement(a: _Place, b: _Place) -> tuple[float, str]:
    if a.city == b.city and (not a.region or not b.region or a.region == b.region):
        return 1.0, f"same city ({a.city})"
    if a.region and a.region == b.region:
        return 0.2, f"same state ({a.region}), different city"
    return 0.0, f"different cities ({a.city} vs {b.city})"


def _places(location: str | None, workplace: Workplace) -> list[_Place]:
    places = [p for part in _ALTERNATIVES.split(location or "") if (p := _place(part))]
    if workplace is Workplace.REMOTE and not any(p.remote for p in places):
        country = next((p.country for p in places if p.country), None)
        named = frozenset(c for p in places for c in p.countries)
        places.append(_Place(remote=True, country=country, countries=named))
    return places


def _place(text: str) -> _Place | None:
    text = _PROVINCE_CA.sub(r"\1, Canada", text.strip())
    iso_country = False
    # A digit or one-letter middle code ("FR-75-Paris") reads abroad only when the country
    # code isn't also a US state: "CA-123-San Diego" stays in California.
    if (workday := _WORKDAY_LOCATION.match(text)) and (
        (workday[2].isalpha() and len(workday[2]) >= 2) or workday[1].lower() not in _US_STATES
    ):
        country, state, town = workday.groups()
        text = f"{town}, {state}, {_ISO_COUNTRIES.get(country.lower(), country)}"
        iso_country = True
    remote = bool(_REMOTE.search(text))
    # "Remote US" and "Remote - Canada" put the country in the same piece as the word remote.
    parts = [normalize_text(_REMOTE.sub(" ", p)) for p in re.split(r"[,()\-\u2013\u2014]", text)]
    us_named = any(p in _COUNTRIES for p in parts)
    abroad = [_FOREIGN[p] for p in parts if p in _FOREIGN]
    parts = [p for p in parts if p and p not in _COUNTRIES and p not in _FOREIGN]

    parts = [_METRO.sub(r"\1", _ZIP.sub("", p)).strip() for p in parts]
    parts = [p for p in parts if p]

    # The state comes after the city ("Richmond, VA") or before it ("VA - Richmond"), and in
    # "Washington, DC" both could be one.
    states = [i for i, p in enumerate(parts) if _state(p)]
    region = _state(parts.pop(states[-1])) if states else None
    # The first part is the city ("Richmond (Innsbrook), VA"), unless it is a foreign town in an
    # office list ("London, UK, Austin, TX"): then it is the part just before the US state.
    city_at = (
        states[-1] - 1
        if states and states[-1] > 0 and _CITY_ALIASES.get(parts[0], parts[0]) in _FOREIGN_PLACES
        else 0
    )
    # A US state beats a province or country word in the same piece ("Columbus, OH, ON-SITE",
    # "Mexico, MO"), except in Workday's code form, whose ISO country is exact.
    state_wins = region is not None and not iso_country
    city = _CITY_ALIASES.get(parts[city_at], parts[city_at]) if parts else None
    if _PROVINCE.search(text) and not state_wins and city not in _US_CITIES:
        abroad.append("canada")
    named = frozenset({"us"} if us_named or state_wins else set()) | set(abroad)
    country = "us" if us_named else None
    if state_wins:
        named = frozenset({"us"})
        country = "us"
    elif abroad:
        country = abroad[0]
    if region and country is None:
        country = "us"
    elif country is None and parts:
        # Only when every part is abroad: "London, San Francisco" may be two US-bound towns.
        abroad_towns = [_FOREIGN_PLACES.get(_CITY_ALIASES.get(p, p)) for p in parts]
        if all(abroad_towns):
            country = abroad_towns[0]
            named = frozenset(t for t in abroad_towns if t)
    if city is None and region is None and not remote and country is None:
        return None
    if country and not named:
        named = frozenset({country})
    return _Place(remote=remote, city=city, region=region, country=country, countries=named)


def _names_one_town(location: str) -> bool:
    if (
        _REMOTE.search(location)
        or len([p for p in _ALTERNATIVES.split(location) if p.strip()]) != 1
    ):
        return False
    pieces = [p.strip() for p in location.split(",")]
    # More pieces than town, state, country: "SF, CA, New York, NY" is two offices that
    # _place would read as one.
    if (
        not 1 <= len(pieces) <= 3
        or not all(pieces)
        or re.search(r"[()\-\u2013\u2014\d]", pieces[0])
    ):
        return False
    # "EMEA" and "APAC" read as a town to _place; "SF" and "NYC" are towns.
    first = normalize_text(pieces[0])
    if first in _AREAS or (pieces[0].isupper() and first not in _CITY_ALIASES):
        return False
    tail = [normalize_text(p) for p in pieces[1:]]
    countries = _COUNTRIES | _FOREIGN.keys()
    if len(tail) == 1:
        return bool(_state(tail[0])) or tail[0] in countries
    if len(tail) == 2:
        return _state(tail[0]) is not None and tail[1] in countries
    return True


def one_city(location: str | None) -> tuple[str, str | None, str | None] | None:
    """(city, state, country) when the location names exactly one town, else None: a country,
    a state, a region, remote work or a list of offices has no single place to compare."""
    place = _place(location) if location and _names_one_town(location) else None
    if place is None or place.remote or place.city is None:
        return None
    if not location or "," not in location:
        # A bare name is too ambiguous to place abroad ("London", "Dublin", "Paris"); only a
        # known US city gets its state.
        state = _US_CITY_STATES.get(place.city)
        return place.city, state, "us" if state else None
    return place.city, place.region or _US_CITY_STATES.get(place.city), place.country


def us_state(text: str) -> str | None:
    return _state(normalize_text(text))


# fmt: off
_BORDERS = [
    "al fl", "al ga", "al ms", "al tn", "ak", "az ca", "az nm", "az nv", "az ut", "ar la",
    "ar mo", "ar ms", "ar ok", "ar tn", "ar tx", "ca nv", "ca or", "co ks", "co ne", "co nm",
    "co ok", "co ut", "co wy", "ct ma", "ct ny", "ct ri", "de md", "de nj", "de pa", "dc md",
    "dc va", "fl ga", "ga nc", "ga sc", "ga tn", "hi", "id mt", "id nv", "id or", "id ut",
    "id wa", "id wy", "il ia", "il in", "il ky", "il mi", "il mo", "il wi", "in ky", "in mi",
    "in oh", "ia mn", "ia mo", "ia ne", "ia sd", "ia wi", "ks mo", "ks ne", "ks ok", "ky mo",
    "ky oh", "ky tn", "ky va", "ky wv", "la ms", "la tx", "me nh", "md pa", "md va", "md wv",
    "ma nh", "ma ny", "ma ri", "ma vt", "mi mn", "mi oh", "mi wi", "mn nd", "mn sd", "mn wi",
    "ms tn", "mo ne", "mo ok", "mo tn", "mt nd", "mt sd", "mt wy", "ne sd", "ne wy", "nv or",
    "nv ut", "nh vt", "nj ny", "nj pa", "nm ok", "nm tx", "nm ut", "ny pa", "ny ri", "ny vt",
    "nc sc", "nc tn", "nc va", "nd sd", "oh pa", "oh wv", "ok tx", "or wa", "pa wv", "sd wy",
    "tn va", "ut wy", "va wv",
]
# fmt: on
_NEIGHBOURS: dict[str, set[str]] = {}
for _pair in _BORDERS:
    _codes = _pair.split()
    for _code in _codes:
        _NEIGHBOURS.setdefault(_US_STATES[_code], set())
    if len(_codes) == 2:
        _NEIGHBOURS[_US_STATES[_codes[0]]].add(_US_STATES[_codes[1]])
        _NEIGHBOURS[_US_STATES[_codes[1]]].add(_US_STATES[_codes[0]])


def states_border(a: str, b: str) -> bool:
    """Whether two states (full names, as us_state gives them) share a border, water ones
    included: a commute can cross it."""
    return b in _NEIGHBOURS.get(a, ())


def _state(part: str) -> str | None:
    # "D.C." normalizes to "d c".
    code = part.replace(" ", "") if len(part) == 3 else part
    return _US_STATES.get(code) or (part if part in _STATE_NAMES else None)


def recency_agreement(a: datetime | None, b: datetime | None) -> tuple[float, str]:
    if a is None or b is None:
        return 0.8, "posting date unknown on one side"
    days = abs((a - b).total_seconds()) / 86400
    if days <= 3:
        return 1.0, "posted within 3 days of each other"
    if days <= 14:
        return 0.9, f"posted {days:.0f} days apart"
    if days <= 45:
        return 0.7, f"posted {days:.0f} days apart"
    return 0.4, f"posted {days:.0f} days apart"
