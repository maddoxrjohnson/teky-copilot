from pydantic import BaseModel

from teky.apply.answers.questionnaire import QuestionKind, QuestionStatus
from teky.apply.profile import SalaryRange


class QuestionOut(BaseModel):
    id: str
    prompt: str
    kind: QuestionKind
    options: list[str]
    suggested: str | None
    hint: str | None
    added: int
    status: QuestionStatus
    # A date as an ISO string; a salary range as its own object.
    answer: str | SalaryRange | None
    # Relocation is a yes or no in the profile, so it can't be left for each form.
    can_ask_each_time: bool


class RememberedOut(BaseModel):
    # As saved: lowercase, without punctuation.
    wording: str
    answer: str


class QuestionsOut(BaseModel):
    questions: list[QuestionOut]
    unanswered: int
    # The newest question's version; the banner comes back when it grows.
    latest: int
    # Answers saved from review, each filling only its exact wording.
    remembered: list[RememberedOut]


class AnswerIn(BaseModel):
    # Null without ask_each_time clears the answer.
    answer: str | SalaryRange | None = None
    ask_each_time: bool = False
