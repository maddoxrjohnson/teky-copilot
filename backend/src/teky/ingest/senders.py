# The mail domains Teky searches Gmail for. Every search for application mail goes through
# these, so what Teky can read of the inbox is decided in one place.
GREENHOUSE = ("greenhouse-mail.io", "greenhouse.io")
# Workday tenants send as <tenant>@myworkday.com.
WORKDAY = ("myworkday.com", "myworkdayjobs.com")
IBM = ("iam.ibm.com",)

CONFIRMATIONS = (
    "ashbyhq.com",
    *GREENHOUSE,
    "lever.co",
    "smartrecruiters.com",
    "myworkday.com",
)
