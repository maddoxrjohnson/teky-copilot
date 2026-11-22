# The mail domains Teky searches Gmail for. Every search for application mail goes through
# these, so what Teky can read of the inbox is decided in one place.
GREENHOUSE = ("greenhouse-mail.io", "greenhouse.io")
# Workday tenants send as <tenant>@myworkday.com.
WORKDAY = ("myworkday.com", "myworkdayjobs.com")
# Account mail ("Verify your candidate account") comes from <tenant>@otp.workday.com. Only the
# verification search reads it; it says nothing about an application.
WORKDAY_ACCOUNTS = ("otp.workday.com",)
IBM = ("iam.ibm.com",)

CONFIRMATIONS = (
    "ashbyhq.com",
    *GREENHOUSE,
    "lever.co",
    "smartrecruiters.com",
    "myworkday.com",
)

# Mail about an application: the senders above plus the other applicant tracking systems. No
# payroll or HR suites, which also send an employer's own mail to its staff.
APPLICATION_MAIL = tuple(
    dict.fromkeys(
        (
            *GREENHOUSE,
            *WORKDAY,
            *IBM,
            *CONFIRMATIONS,
            "icims.com",
            "successfactors.com",
            "successfactors.eu",
            "taleo.net",
            "oraclecloud.com",
            "eightfold.ai",
            "jobvite.com",
            "workablemail.com",
        )
    )
)
