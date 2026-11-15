from pydantic import BaseModel


class OnboardingOut(BaseModel):
    """Which setup steps are done; a file that is there but invalid counts as not done."""

    resume: bool
    profile: bool
    preferences: bool
    # Connected, and the token hasn't run out or been refused.
    gmail: bool
    # A browser extension is paired and not revoked.
    extension: bool
    # The uploaded PDF is on disk, so it can be sent as it is.
    resume_pdf: bool
