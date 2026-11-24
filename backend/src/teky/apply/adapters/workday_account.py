WORKDAY_ACCOUNT = "workday requires an account"
VERIFY_EMAIL = "workday wants the account's email address confirmed first"
# Teky never presses Resend itself; the stop says where the person does.
VERIFY_EMAIL_HELP = (
    "sign in on the company's Workday site with Teky's password for it (Settings, "
    "Accounts Teky created, Show password), click 'Resend Account Verification', "
    "confirm the new email, then re-prepare"
)
SIGN_IN_FAILED = "workday wouldn't sign in with the account Teky made for it"
ALREADY_APPLIED = "workday says this job was already applied for"

# Workday's own sign-in controls, rather than its data-automation-id attributes in general,
# which other sites use as test hooks too. Kept apart from the Workday adapter because a
# tenant on a domain of its own lands on the generic one, which still has to say what it met.
SIGN_IN = (
    "[data-automation-id=signInContent], [data-automation-id=signInLink], "
    "[data-automation-id=utilityButtonSignIn], [data-automation-id=createAccountLink]"
)
