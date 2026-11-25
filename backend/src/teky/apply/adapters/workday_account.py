WORKDAY_ACCOUNT = "workday requires an account"
VERIFY_EMAIL = "workday wants the account's email address confirmed first"
# Where Teky can't or may not press Resend itself, the stop says where the person does.
VERIFY_EMAIL_HELP = (
    "sign in on the company's Workday site with Teky's password for it (Settings, "
    "Accounts Teky created, Show password), click 'Resend Account Verification', "
    "confirm the new email, then re-prepare"
)
# No link opened yet, so Resend isn't the advice. A re-prepare doesn't read that email (it
# only reads mail newer than its own Create Account click), so the person opens it.
VERIFY_EMAIL_SENT_HELP = (
    "Workday emailed the account's address a link to confirm it, which Teky didn't find "
    "yet; open that email's link yourself (check spam), then re-prepare"
)


SIGN_IN_FAILED = "workday wouldn't sign in with the account Teky made for it"
# Where a person finds the password Teky keeps for a site, the one a reset sets included.
_SAVED = "Settings, Accounts Teky created"


def reset_waiting(site: str) -> str:
    return (
        f"Teky asked {site} to email a password reset, and the email with its link hasn't come "
        "yet; Teky asks once a day at most, so re-prepare tomorrow"
    )


def reset_recent(site: str) -> str:
    return (
        f"(Teky asked {site} for a password reset in the last day already, and asks once a day "
        "at most; re-prepare tomorrow, or sign in there yourself)"
    )


def resend_waiting(site: str) -> str:
    return (
        f"Teky asked {site} for a new confirmation link and it hasn't come yet; it asks once a "
        f"day at most, so re-prepare tomorrow, or sign in there yourself ({_SAVED}, Show "
        "password), click 'Resend Account Verification', confirm the new email, then re-prepare"
    )


def resend_recent(site: str) -> str:
    return (
        f"(Teky asked {site} for a new confirmation link in the last day already, and asks "
        "once a day at most; re-prepare tomorrow, or do it yourself as above)"
    )


def reset_failed(site: str, *, set_one: bool) -> str:
    kept = "the password Teky set there" if set_one else "Teky's password from before the reset"
    return (
        f"Teky tried resetting the password on {site} and still couldn't sign in, so it won't "
        f"try {site} again until you mark it fixed ({_SAVED}, which has {kept})"
    )


def reset_stopped(site: str) -> str:
    return (
        f"a password reset on {site} didn't get Teky signed in, so it stopped trying there; "
        f"sign in yourself with the password in {_SAVED} (Show password), then mark it fixed there"
    )


ALREADY_APPLIED = "workday says this job was already applied for"

# Workday's own sign-in controls, rather than its data-automation-id attributes in general,
# which other sites use as test hooks too. Kept apart from the Workday adapter because a
# tenant on a domain of its own lands on the generic one, which still has to say what it met.
SIGN_IN = (
    "[data-automation-id=signInContent], [data-automation-id=signInLink], "
    "[data-automation-id=utilityButtonSignIn], [data-automation-id=createAccountLink]"
)
