from teky.apply.form import FormField
from teky.apply.profile import Profile
from teky.apply.sheet import DETERMINISTIC_CONFIDENCE, Answer, Unanswered, norm
from teky.apply.sheet import has as _has

_DECLINE = (
    "decline",
    "don t wish",
    "do not wish",
    "prefer not",
    "not to answer",
    "do not want to answer",
    "choose not",
    "not to disclose",
    "rather not",
)
# Per answer: phrases that pick the option, and words that rule it out ("I am not a protected
# veteran" contains "protected veteran").
_EEO_OPTIONS: dict[str, dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
    "gender": {
        "male": (("male", "man"), ()),
        "female": (("female", "woman"), ()),
        "non_binary": (("non binary", "nonbinary", "genderqueer"), ()),
    },
    # Yes/No, or IBM's "Ethnicity: Hispanic / Non-Hispanic".
    "hispanic_latino": {
        "yes": (("yes", "hispanic", "latino", "hispanic or latino"), ("non", "not")),
        "no": (("no", "non hispanic", "not hispanic", "not hispanic or latino"), ()),
    },
    "race": {
        "american_indian": (("american indian", "alaska native"), ()),
        "asian": (("asian",), ()),
        "black": (("black", "african american"), ()),
        # OFCCP lists say "Asian (Not Hispanic or Latino)" and so on for every other race.
        "hispanic": (("hispanic or latino", "hispanic", "latino"), ("not",)),
        "pacific_islander": (("pacific islander", "native hawaiian"), ()),
        "white": (("white",), ()),
        "two_or_more": (("two or more",), ()),
    },
    "veteran": {
        # "I identify as a veteran, just not a protected veteran" is a veteran all the same.
        "not_veteran": (
            ("not a protected veteran", "not a veteran", "i am not", "non veteran"),
            ("identify as",),
        ),
        "protected_veteran": (("protected veteran", "identify as one or more"), ("not",)),
    },
    "disability": {"yes": (("yes",), ()), "no": (("no",), ())},
}
_ASKS_VETERAN = ("are you a veteran", "are you a protected veteran")
_EEO_QUESTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("gender", ("gender", "sex", "gender identity")),
    ("hispanic_latino", ("hispanic", "latino", "latinx")),
    ("race", ("race", "races", "ethnicity", "racial")),
    ("veteran", ("veteran", "military")),
    ("disability", ("disability", "disabled")),
)


# Self-identification questions Teky never answers itself, and the sections forms put them in.
_SELF_ID = ("sexual orientation", "transgender", "lgbtq", "lgbtqia", "pronoun", "pronouns")
_SELF_ID_SECTIONS = (
    "self identification",
    "self identify",
    "equal employment",
    "equal opportunity",
    "eeo",
    "demographic",
    "demographics",
    "voluntary disclosure",
    "voluntary disclosures",
)


def asks_eeo(field: FormField) -> bool:
    """Whether the field asks a voluntary self-identification question."""
    label = norm(field.label)
    return (
        any(_has(label, phrases) for _, phrases in _EEO_QUESTIONS)
        or _has(label, _SELF_ID)
        or _has(norm(field.section or ""), _SELF_ID_SECTIONS)
        or (field.is_choice and _asked_by_options(field) is not None)
    )


def _asked_by_options(field: FormField) -> str | None:
    """The question every option names when the label names none, as on a Workday CC-305
    whose legend only says "Please check one of the boxes below"."""
    offered = [norm(o) for o in field.options if not _has(norm(o), _DECLINE)]
    if len(offered) < 2:
        return None
    return next(
        (a for a, phrases in _EEO_QUESTIONS if all(_has(o, phrases) for o in offered)), None
    )


def _eeo_answer(field: FormField, profile: Profile) -> Answer | Unanswered | None:
    label = norm(field.label)
    attr = next((a for a, phrases in _EEO_QUESTIONS if _has(label, phrases)), None)
    if attr is None and field.is_choice:
        attr = _asked_by_options(field)
    if attr is None or not field.is_choice:
        return None
    # "Ethnicity" offering only Hispanic and Non-Hispanic asks the Hispanic question.
    # Lever adds "I do not wish to disclose", which doesn't change what it's asking.
    offered = [norm(o) for o in field.options if not _has(norm(o), _DECLINE)]
    races = [
        p
        for race, (phrases, _) in _EEO_OPTIONS["race"].items()
        if race != "hispanic"
        for p in phrases
    ]
    if (
        attr == "race"
        and offered
        and all(_has(o, ("hispanic", "latino")) and not _has(o, races) for o in offered)
    ):
        attr = "hispanic_latino"
    choice: str = getattr(profile.eeo, attr)
    options = _EEO_OPTIONS[attr]
    if attr == "veteran" and _has(label, _ASKS_VETERAN):
        # IBM asks "Are you a veteran?" and "Are you a protected veteran?" with Yes and No.
        options = {"not_veteran": (("no",), ()), "protected_veteran": (("yes",), ())}
    # "I am a spouse of someone who served in the U.S. Military", answered Yes or No, isn't the
    # veteran question: that one's options say "protected veteran" and the like.
    known = [p for phrases, _ in options.values() for p in phrases]
    if not any(_has(norm(o), known) for o in field.options):
        return None
    if (
        attr == "hispanic_latino"
        and choice == "no"
        and field.kind == "checkbox"
        and len(field.options) == 1
        and norm(field.label) != norm(field.options[0])
        and _has(norm(field.options[0]), options["yes"][0])
        and not _has(norm(field.options[0]), options["yes"][1])
    ):
        # One box saying he is Hispanic, under its own question: "no" is that box left empty.
        return Answer(
            field_key=field.key,
            value=[],
            source="profile" if attr in profile.eeo.model_fields_set else "default",
            confidence=DETERMINISTIC_CONFIDENCE,
            rationale=f"eeo.{attr} is {choice}",
        )
    phrases, excluded = (_DECLINE, ()) if choice == "decline" else options[choice]
    fitting = [o for o in field.options if _has(norm(o), phrases) and not _has(norm(o), excluded)]
    option = next((o for o in fitting if norm(o) in phrases), fitting[0] if fitting else None)
    if option is None:
        return Unanswered(field_key=field.key, reason=f"no option matches eeo.{attr}={choice}")
    return Answer(
        field_key=field.key,
        value=[option] if field.kind == "checkbox" and len(field.options) > 1 else option,
        source="profile" if attr in profile.eeo.model_fields_set else "default",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"eeo.{attr} is {choice}",
    )
