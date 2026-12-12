"""Filling in and submitting ATS application forms, in two stages with a person in between.

prepare_application fills the form without submitting it, so the reviewer sees exactly what
will be sent. submit_application fills it again from the reviewed answers and only clicks
submit once the page reads back the same.
"""

from teky.apply.form import FormField
from teky.apply.sheet import AnswerSheet
from teky.services.applying.handoff import hand_off
from teky.services.applying.prepared_forms import (
    company_name,
    dump_items,
    edit_answers,
    form_fields,
    form_sheet,
    get_prepared,
    missing_required,
    remove_drafted_letters,
    savable_starts,
)
from teky.services.applying.preparing import (
    due_for_prepare,
    prepare_application,
    ticks_terms_boxes,
)
from teky.services.applying.refilling import with_reviewed_options
from teky.services.applying.submitting import (
    captcha_held,
    due_for_submit,
    recover_stuck_submits,
    submit_application,
    submitted_today,
)
from teky.services.applying.target import CHROME_ONLY, CURRENT_EMPLOYER, NO_COMPANY_LINK
from teky.services.applying.types import (
    DRY_RUN_REASON,
    EDITABLE,
    MAIL_WAIT_S,
    PREPARABLE,
    AdapterFor,
    AlreadyClicked,
    AnswerEdit,
    AnswersLocked,
    Blocker,
    CodeSource,
    HandoffOutcome,
    InvalidAnswer,
    MailUnavailable,
    NothingPrepared,
    NotRememberable,
    OpenWorkspace,
    Resend,
    StartSave,
    SubmitOutcome,
    VerifySource,
    Workspace,
    WrongChannel,
    already_clicked,
)

__all__ = [
    "CHROME_ONLY",
    "CURRENT_EMPLOYER",
    "DRY_RUN_REASON",
    "EDITABLE",
    "MAIL_WAIT_S",
    "NO_COMPANY_LINK",
    "PREPARABLE",
    "AdapterFor",
    "AlreadyClicked",
    "AnswerEdit",
    "AnswerSheet",
    "AnswersLocked",
    "Blocker",
    "CodeSource",
    "FormField",
    "HandoffOutcome",
    "InvalidAnswer",
    "MailUnavailable",
    "NotRememberable",
    "NothingPrepared",
    "OpenWorkspace",
    "Resend",
    "StartSave",
    "SubmitOutcome",
    "VerifySource",
    "Workspace",
    "WrongChannel",
    "already_clicked",
    "captcha_held",
    "company_name",
    "due_for_prepare",
    "due_for_submit",
    "dump_items",
    "edit_answers",
    "form_fields",
    "form_sheet",
    "get_prepared",
    "hand_off",
    "missing_required",
    "prepare_application",
    "recover_stuck_submits",
    "remove_drafted_letters",
    "savable_starts",
    "submit_application",
    "submitted_today",
    "ticks_terms_boxes",
    "with_reviewed_options",
]
