from teky.apply.escalation import Reason, decide
from teky.apply.form import FormField
from teky.apply.sheet import Answer, AnswerSheet, Unanswered

NAME = FormField(key="#name", label="Name", kind="text", required=True)
WHY = FormField(key="#why", label="Why us?", kind="textarea", required=True)
NOTES = FormField(key="#notes", label="Anything else?", kind="textarea")
RESUME = FormField(key="#resume", label="Resume", kind="file", required=True)
FIELDS = [NAME, WHY, NOTES, RESUME]


def sure(key: str, confidence: float = 0.95) -> Answer:
    return Answer(field_key=key, value="x", source="profile", confidence=confidence)


ALL_ANSWERED = AnswerSheet(
    answers=[sure(NAME.key), sure(WHY.key), sure(RESUME.key)],
    unanswered=[Unanswered(field_key=NOTES.key, reason="no rule or saved answer fits")],
)


def reasons(
    sheet: AnswerSheet = ALL_ANSWERED,
    *,
    min_confidence: float = 0.75,
    failed_uploads: dict[str, str] | None = None,
) -> list[tuple[Reason, str | None]]:
    verdict = decide(
        FIELDS,
        sheet,
        min_confidence=min_confidence,
        failed_uploads=failed_uploads,
    )
    return [(r.reason, r.field_key) for r in verdict.reasons]


def test_a_confident_complete_sheet_goes_ahead() -> None:
    verdict = decide(FIELDS, ALL_ANSWERED, min_confidence=0.75)
    assert not verdict.needs_human
    assert verdict.reasons == []


def test_unanswered_required_fields_escalate_with_the_reason() -> None:
    sheet = AnswerSheet(
        answers=[sure(NAME.key)],
        unanswered=[Unanswered(field_key=WHY.key, reason="needs a human: no resume fact")],
    )
    verdict = decide(FIELDS, sheet, min_confidence=0.75)
    assert verdict.needs_human
    assert [(r.reason, r.field_key) for r in verdict.reasons] == [
        (Reason.REQUIRED_UNANSWERED, WHY.key),
        (Reason.REQUIRED_UNANSWERED, RESUME.key),
    ]
    assert verdict.reasons[0].detail == "Why us?: needs a human: no resume fact"
    assert verdict.reasons[1].detail == "Resume: no answer"


def test_low_confidence_escalates_even_on_optional_fields() -> None:
    sheet = AnswerSheet(
        answers=[sure(NAME.key), sure(WHY.key, 0.6), sure(NOTES.key, 0.5), sure(RESUME.key)],
        unanswered=[],
    )
    assert reasons(sheet) == [(Reason.LOW_CONFIDENCE, WHY.key), (Reason.LOW_CONFIDENCE, NOTES.key)]
    assert reasons(sheet, min_confidence=0.55) == [(Reason.LOW_CONFIDENCE, NOTES.key)]


def draft(key: str, confidence: float) -> Answer:
    return Answer(field_key=key, value="x", source="llm", confidence=confidence)


AUTHORIZED = FormField(
    key="#authorized", label="Authorized to work?", kind="select", options=["Yes", "No"]
)


def test_essay_drafts_are_filled_when_asked_and_facts_still_stop() -> None:
    sheet = AnswerSheet(
        answers=[
            sure(NAME.key),
            draft(WHY.key, 0.6),
            # A saved answer that barely matched is a guess at a fact, not a draft.
            Answer(field_key=NOTES.key, value="x", source="answer_bank", confidence=0.5),
            draft(AUTHORIZED.key, 0.6),
            sure(RESUME.key),
        ],
        unanswered=[],
    )
    fields = [*FIELDS, AUTHORIZED]

    def stops(fill_essay_drafts: bool) -> list[tuple[Reason, str | None]]:
        verdict = decide(fields, sheet, min_confidence=0.75, fill_essay_drafts=fill_essay_drafts)
        return [(r.reason, r.field_key) for r in verdict.reasons]

    assert stops(False) == [
        (Reason.LOW_CONFIDENCE, WHY.key),
        (Reason.LOW_CONFIDENCE, NOTES.key),
        (Reason.LOW_CONFIDENCE, AUTHORIZED.key),
    ]
    assert stops(True) == [
        (Reason.LOW_CONFIDENCE, NOTES.key),
        (Reason.LOW_CONFIDENCE, AUTHORIZED.key),
    ]


def test_an_essay_draft_the_model_barely_trusts_still_stops() -> None:
    sheet = AnswerSheet(
        answers=[sure(NAME.key), draft(WHY.key, 0.3), sure(RESUME.key)], unanswered=[]
    )
    verdict = decide(FIELDS, sheet, min_confidence=0.75, fill_essay_drafts=True)
    assert [(r.reason, r.field_key) for r in verdict.reasons] == [(Reason.LOW_CONFIDENCE, WHY.key)]


def test_failed_uploads_escalate() -> None:
    assert reasons(failed_uploads={RESUME.key: "the board rejected the PDF"}) == [
        (Reason.UPLOAD_FAILED, RESUME.key)
    ]
