import re
from collections.abc import Mapping

from teky.apply.form import FormField
from teky.apply.sheet import Answer, Unanswered

# Ashby system fields whose answer is his own to give once and then reuse. Their label is too
# short to remember by wording, and the key is the same on every Ashby form.
SYSTEM_FIELDS = ("_systemfield_recording_consent",)

# Ticking an education entry's "Still Student?" makes Ashby empty its End Date and turn it off.
_STILL_STUDENT = "_systemfield_education_history-isCurrent"
_END_DATE = "_systemfield_education_history-endDate"
_NO_END_DATE = "Ashby turns End Date off while Still Student? is ticked"


def _keyed(key: str, path: str) -> bool:
    return bool(re.search(f"{re.escape(path)}(?![A-Za-z0-9])", key))


def system_field(field: FormField) -> str | None:
    """The system field this form field is, read from its key."""
    return next((path for path in SYSTEM_FIELDS if _keyed(field.key, path)), None)


def end_dates_left_off(results: Mapping[str, Answer | Unanswered]) -> dict[str, Unanswered]:
    """End Date answers Ashby would only empty again, as Still Student? is ticked."""
    still = any(
        _keyed(key, _STILL_STUDENT) and isinstance(r, Answer) and r.value
        for key, r in results.items()
    )
    if not still:
        return {}
    return {
        key: Unanswered(field_key=key, reason=_NO_END_DATE)
        for key, r in results.items()
        if _keyed(key, _END_DATE) and isinstance(r, Answer)
    }
