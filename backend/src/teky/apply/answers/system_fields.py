import re

from teky.apply.form import FormField

# Ashby system fields whose answer is his own to give once and then reuse. Their label is too
# short to remember by wording, and the key is the same on every Ashby form.
SYSTEM_FIELDS = ("_systemfield_recording_consent",)


def system_field(field: FormField) -> str | None:
    """The system field this form field is, read from its key."""
    return next(
        (
            path
            for path in SYSTEM_FIELDS
            if re.search(f"{re.escape(path)}(?![A-Za-z0-9])", field.key)
        ),
        None,
    )
