# ruff: noqa: E501  (page markup, kept the way IBM writes it)
from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright._impl._api_structures import SetCookieParam
from playwright.async_api import Cookie, Page, Route

from teky.apply.adapters import IbmAdapter, adapter_for
from teky.apply.adapters.base import FillReport, StepError
from teky.apply.adapters.ibm import CODE_MISSING, GOOGLE_SIGN_IN
from teky.apply.answers import map_answers
from teky.apply.escalation import decide
from teky.apply.form import extract_fields
from teky.apply.profile import Profile
from teky.apply.sheet import Answer, Documents
from tests.apply.mock_ats import MockATS
from tests.fakes import no_pause

pytestmark = pytest.mark.browser

POSTING = "https://careers.ibm.com/en_US/careers/JobDetail?jobId=133630"
LOGIN = "https://careers.ibm.com/en_US/careers/Login?jobId=133630"
IBM_LOGIN = "https://login.ibm.com/authsvc/mtfim/sps/authsvc?PolicyId=basic"
GOOGLE = "https://login.ibm.com/idaas/mtfim/sps/idaas/login/enterpriseoidc?identity_source_id=x"
CODE_PAGE = "https://login.ibm.com/authsvc/mtfim/sps/authsvc?StateId=otp"
METHODS = "https://careers.ibm.com/en_US/careers/ApplicationMethods?jobId=133630"
APPLICATION = "https://careers.ibm.com/en_US/careers/JobApplication?jobId=133630"

POSTING_HTML = f"""<html><body>
<nav><a href="https://careers.ibm.com/en_US/careers/Login" style="display:none">Sign in</a></nav>
<h1>Entry Level Software Developer</h1><a href="{LOGIN}">Apply now</a>
</body></html>"""
IBM_LOGIN_HTML = f"""<html><body><h1>Log in to IBM</h1>
<input id="username"><a id="google-button" href="{GOOGLE}">Continue with Google</a>
</body></html>"""
CODE_HTML = """<html><body><p>Enter the code sent to your email</p>
<form method="post" action="/authsvc/mtfim/sps/authsvc?StateId=done">
<span>V5331-</span><input id="otp" type="password" name="otp.user.otp">
<button type="submit">Verify</button></form></body></html>"""
METHODS_HTML = """<html><body><h2>Choose an option to apply</h2>
<a id="methodButton--file" href="javascript:void(0)" onclick="document.getElementById('upload').hidden=false">
From Device</a>
<div id="upload" hidden><p>Upload CV file</p>
<label for="resumeFile">From Device</label><input type="file" id="resumeFile" name="resumeFile">
<button type="submit" id="uploadFileResume">Continue</button></div>
</body></html>"""
BAD_REQUEST_HTML = "<html><body><h1>Bad request</h1><p>Oops...</p></body></html>"

# Avature's select2 widgets: a hidden empty <select>, and a span that opens a list on click.
SELECT2_SCRIPT = """
const lists = {
  "9007": ["Afghanistan", "United States", "United States Minor Outlying Islands"],
  "9008": ["Vermont", "Virginia", "Nevada"],
  "9016": ["Yes", "No"],
  "10478": ["Agency", "IBM Careers website", "Job Board", "Social"],
};
function close() { document.querySelector(".select2-container--open")?.remove(); }
document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
document.querySelectorAll(".select2-selection").forEach((box) => box.addEventListener("click", () => {
  close();
  const id = box.dataset.id;
  const drop = document.createElement("span");
  drop.className = "select2-container select2-container--open";
  drop.innerHTML = '<input class="select2-search__field"><ul class="select2-results"></ul>';
  document.body.append(drop);
  const draw = (term) => {
    const hits = lists[id].filter((o) => o.toLowerCase().includes(term.toLowerCase()));
    drop.querySelector("ul").innerHTML = hits.length
      ? hits.map((o) => `<li class="select2-results__option" role="option">${o}</li>`).join("")
      : '<li class="select2-results__option select2-results__message" role="option">No results found</li>';
    drop.querySelectorAll("li:not(.select2-results__message)").forEach((li) => li.addEventListener("click", () => {
      const shown = document.getElementById(`select2-${id}-container`);
      shown.title = li.textContent;
      shown.textContent = li.textContent;
      close();
    }));
  };
  // Like IBM's, the list is fetched again a moment after typing stops.
  let timer;
  drop.querySelector("input").addEventListener("input", (e) => {
    clearTimeout(timer);
    timer = setTimeout(() => draw(e.target.value), 400);
  });
  draw("");
  drop.querySelector("input").focus();
}));
"""


def select2(field_id: str, label: str) -> str:
    return f"""<div class="fieldSpec SelectFormField" id="fieldSpecContainer{field_id}">
<label class="WizardFieldLabel" id="{field_id}-label">{label}<span class="labelRequiredIcon"> *</span>
<span class="screenReaderVisibility">Select an option</span></label>
<select name="{field_id}" id="{field_id}" class="select2-hidden-accessible" aria-hidden="true"
 tabindex="-1"><option></option></select>
<span class="select2 select2-container"><span class="selection">
<span class="select2-selection select2-selection--single select2Container{field_id}"
 data-id="{field_id}" role="combobox" aria-labelledby="{field_id}-label" aria-required="true"
 tabindex="0"><span class="select2-selection__rendered" id="select2-{field_id}-container">
<span class="select2-selection__placeholder">Select an option</span></span></span></span></span>
</div>"""


WORK_ROW = """<fieldset class="datasetField__row" id="datasetField__row--9017_{n}">
<div class="fieldSpec TextField fieldSpec--in-dataset"><label for="9017-1-{n}">Company</label>
<input type="text" id="9017-1-{n}" name="9017-1-{n}"></div>
<div class="fieldSpec TextField fieldSpec--in-dataset"><label for="9017-2-{n}">Position title</label>
<input type="text" id="9017-2-{n}" name="9017-2-{n}"></div></fieldset>"""
APPLICATION_HTML = f"""<html><body><form>
<div class="fieldSpec"><p>By checking this box, I confirm that I have read and understand IBM
Talent Acquisition Privacy Notice.</p></div>
<div class="fieldSpec RadioButtonListFormField"><fieldset><legend class="WizardFieldLabel">
<span class="labelRequiredIcon"> *</span></legend>
<input type="radio" name="20527" value="1" id="20527_1"><label for="20527_1">I agree</label>
</fieldset></div>
{select2("9007", "Country")}
{select2("9008", "State/Province")}
{select2("9016", "Do you have past working experience?")}
{select2("10478", "How did you hear about this opportunity?")}
<div class="fieldSpec"><p>Please indicate your day and month of birth.</p></div>
<div class="fieldSpec datasetField" id="fieldSpecContainer9017">
<p class="WizardFieldLabel" id="9017-label">Work history<span class="labelRequiredIcon"> *</span></p>
<div class="datasetcontent" id="9017">
<fieldset class="datasetField__row datasetField__row--sample" hidden></fieldset>
{WORK_ROW.format(n=0)}
</div>
<a href="#" id="addRowFor_9017" onclick="event.preventDefault();
 const rows = document.getElementById('9017');
 const n = rows.querySelectorAll('fieldset:not([hidden])').length;
 rows.insertAdjacentHTML('beforeend', window.row.replaceAll('{{n}}', n));">add another</a>
</div>
<button type="submit">Continue</button>
</form>
<script>window.row = {WORK_ROW!r};</script>
<script>{SELECT2_SCRIPT}</script>
</body></html>"""


class FakeSignIns:
    def __init__(self, cookies: list[SetCookieParam]) -> None:
        self.cookies = cookies
        self.saved: list[list[Cookie]] = []

    def load(self, name: str) -> list[SetCookieParam]:
        return self.cookies if name == "google" else []

    def save(self, name: str, cookies: list[Cookie]) -> None:
        self.saved.append(cookies)


GOOGLE_COOKIE = SetCookieParam(
    name="SID", value="kept", domain=".google.com", path="/", expires=4_000_000_000
)


def html(body: str):  # type: ignore[no-untyped-def]
    async def handler(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    return handler


def redirect(to: str):  # type: ignore[no-untyped-def]
    # A page that moves on by script: Playwright doesn't route the target of a real redirect,
    # which would then go out to the actual site.
    async def handler(route: Route) -> None:
        await route.fulfill(
            content_type="text/html", body=f"<script>location.replace({to!r})</script>"
        )

    return handler


def exactly(url: str):  # type: ignore[no-untyped-def]
    # Route globs read "?" as a wildcard, and these addresses all have a query string.
    return lambda requested: requested == url


async def ibm_site(page: Page, *, after_google: str = METHODS) -> None:
    # Anything not mocked below is refused, so a test never reaches the real IBM or Google.
    await page.route("**/*", lambda route: route.abort())
    await page.route(exactly(POSTING), html(POSTING_HTML))
    await page.route(exactly(LOGIN), redirect(IBM_LOGIN))
    await page.route(exactly(IBM_LOGIN), html(IBM_LOGIN_HTML))
    await page.route(exactly(GOOGLE), redirect(after_google))
    await page.route(exactly(METHODS), html(METHODS_HTML))
    await page.route(exactly(APPLICATION), html(APPLICATION_HTML))


def test_ibm_postings_get_the_ibm_adapter_on_both_hosts() -> None:
    assert adapter_for(POSTING).name == "ibm"
    avature = "https://ibmglobal.avature.net/en_US/careers/JobDetail?jobId=133630&src=SN_LinkedIn"
    assert adapter_for(avature).name == "ibm"
    # Signing in returns to careers.ibm.com, so starting on the other name breaks it.
    assert IbmAdapter().application_url(avature) == (
        "https://careers.ibm.com/en_US/careers/JobDetail?jobId=133630&src=SN_LinkedIn"
    )


async def test_open_signs_in_with_the_kept_google_login(page: Page) -> None:
    await ibm_site(page)
    sign_ins = FakeSignIns([GOOGLE_COOKIE])
    adapter = IbmAdapter(pace=no_pause, sign_ins=sign_ins, page_timeout_ms=5000)

    await adapter.open(page, POSTING)

    assert page.url == METHODS
    assert await adapter.detect_blockers(page) == []
    assert [c["name"] for c in sign_ins.saved[-1]] == ["SID"]
    fields = await adapter.fields(page)
    # Its own label is the option picked; the résumé rule needs to see "CV".
    assert [(f.key, f.label) for f in fields] == [("#resumeFile", "Upload CV file")]


async def test_without_a_kept_login_ibm_is_a_blocker(page: Page) -> None:
    await ibm_site(page)
    adapter = IbmAdapter(pace=no_pause, page_timeout_ms=2000)

    await adapter.open(page, POSTING)

    assert page.url == IBM_LOGIN
    assert await adapter.detect_blockers(page) == [GOOGLE_SIGN_IN]


async def test_an_emailed_code_finishes_the_sign_in(page: Page) -> None:
    await ibm_site(page, after_google=CODE_PAGE)
    await page.route(exactly(CODE_PAGE), html(CODE_HTML))
    typed: list[str] = []

    async def done(route: Route) -> None:
        typed.append(route.request.post_data or "")
        await redirect(METHODS)(route)

    await page.route(exactly("https://login.ibm.com/authsvc/mtfim/sps/authsvc?StateId=done"), done)
    adapter = IbmAdapter(pace=no_pause, sign_ins=FakeSignIns([GOOGLE_COOKIE]))
    before = datetime.now(UTC)

    await adapter.open(page, POSTING)
    check = await adapter.email_check(page)
    assert check is not None
    assert check.tenant == "login.ibm.com"
    assert check.since >= before
    assert await adapter.detect_blockers(page) == [CODE_MISSING]

    await adapter.verify_email(page, "482913")

    assert "482913" in typed[0]
    assert page.url == METHODS
    assert await adapter.email_check(page) is None


async def test_a_bad_request_after_sign_in_asks_again(page: Page) -> None:
    bad = "https://careers.ibm.com/_portalOidc?code=abc"
    await ibm_site(page, after_google=bad)
    await page.route(exactly(bad), html(BAD_REQUEST_HTML))
    adapter = IbmAdapter(pace=no_pause, sign_ins=FakeSignIns([GOOGLE_COOKIE]))
    # Playwright tries the newest route first: the sign-in once, then straight through.
    await page.route(exactly(LOGIN), redirect(METHODS))
    await page.route(exactly(LOGIN), redirect(IBM_LOGIN), times=1)

    await adapter.open(page, POSTING)

    # Asked again, IBMid is already signed in and goes straight through.
    assert page.url == METHODS
    assert await page.locator("#resumeFile").count()


async def test_select2_dropdowns_are_read_and_filled(page: Page, tmp_path: Path) -> None:
    await page.route(exactly(APPLICATION), html(APPLICATION_HTML))
    await page.goto(APPLICATION)
    adapter = IbmAdapter(pace=no_pause)

    fields = {f.label: f for f in await adapter.fields(page)}

    assert fields["Country"].kind == "combobox"
    assert fields["Country"].required
    assert fields["Do you have past working experience?"].options == ["Yes", "No"]
    answers = [
        Answer(
            field_key=fields["Country"].key, value="United States", source="profile", confidence=1.0
        ),
        # The profile's "VA" is Virginia in IBM's list.
        Answer(
            field_key=fields["State/Province"].key, value="VA", source="profile", confidence=1.0
        ),
        Answer(
            field_key=fields["Do you have past working experience?"].key,
            value="Yes",
            source="llm",
            confidence=0.9,
        ),
        # A Workday menu path; IBM's literal search finds nothing for "Job Boards".
        Answer(
            field_key=fields["How did you hear about this opportunity?"].key,
            value="Job Boards > Internet - Job Boards/Search Engines",
            source="answer_bank",
            confidence=1.0,
        ),
    ]
    report = await adapter.fill(
        page, answers, Documents(resume=tmp_path / "r.pdf"), fields=list(fields.values())
    )

    assert {f.label: (f.actual, f.ok) for f in report.fields} == {
        "Country": ("United States", True),
        "State/Province": ("Virginia", True),
        "Do you have past working experience?": ("Yes", True),
        "How did you hear about this opportunity?": ("Job Board", True),
    }


async def _only_yes_or_no(page: Page, tmp_path: Path, rows: list[str], value: str) -> FillReport:
    await page.route(exactly(APPLICATION), html(APPLICATION_HTML))
    await page.goto(APPLICATION)
    await page.evaluate("(rows) => { lists['9016'] = rows; }", rows)
    adapter = IbmAdapter(pace=no_pause)
    fields = {f.label: f for f in await adapter.fields(page)}
    # As if the list had loaded too slowly to be read when the page was scanned.
    menu = fields["Do you have past working experience?"].model_copy(update={"options": []})
    answer = Answer(
        field_key=menu.key,
        value=value,
        source="answer_bank",
        confidence=0.95,
        exact_name=True,
        only_among=["Yes", "No"],
    )
    return await adapter.fill(page, [answer], Documents(resume=tmp_path / "r.pdf"), fields=[menu])


async def test_a_yes_or_no_answer_fills_a_list_of_just_yes_and_no(
    page: Page, tmp_path: Path
) -> None:
    report = await _only_yes_or_no(page, tmp_path, ["Yes", "No"], "No")

    assert [(f.actual, f.ok) for f in report.fields] == [("No", True)]


# Searching "Yes" would leave the longer row as the only near match.
async def test_a_yes_or_no_answer_stops_on_a_list_offering_other_rows(
    page: Page, tmp_path: Path
) -> None:
    rows = ["Yes, including marketing messages", "No"]
    report = await _only_yes_or_no(page, tmp_path, rows, "Yes")

    [fill] = report.fields
    assert not fill.ok
    assert "other than just Yes and No" in (fill.error or "")
    assert await page.locator("#select2-9016-container").inner_text() == "Select an option"


async def test_questions_written_above_a_field_reach_it(page: Page) -> None:
    await page.route(exactly(APPLICATION), html(APPLICATION_HTML))
    await page.goto(APPLICATION)

    fields = {f.key: f for f in await IbmAdapter(pace=no_pause).fields(page)}

    agree = next(f for f in fields.values() if f.options == ["I agree"])
    assert agree.label.startswith("By checking this box, I confirm")


async def test_work_history_rows_are_entries_and_grow_to_the_resume(page: Page) -> None:
    await page.route(exactly(APPLICATION), html(APPLICATION_HTML))
    await page.goto(APPLICATION)
    adapter = IbmAdapter(pace=no_pause)

    assert await adapter.add_entries(page, {"Work Experience": 2}) == []
    sections = {(f.label, f.section) for f in await adapter.fields(page) if f.section}

    assert ("Company", "Work Experience 1") in sections
    assert ("Position title", "Work Experience 2") in sections


async def test_next_step_follows_continue_and_reports_what_ibm_kept(page: Page) -> None:
    second = "https://careers.ibm.com/en_US/careers/Step2"
    await page.route(
        METHODS,
        html(
            f'<form action="{second}"><input name="a" required><button type="submit">Continue'
            "</button></form>"
        ),
    )
    await page.route(f"{second}**", html("<p>Review</p><button type='submit'>Submit</button>"))
    await page.goto(METHODS)
    adapter = IbmAdapter(pace=no_pause, page_timeout_ms=3000)

    await page.fill("input[name=a]", "x")
    assert await adapter.next_step(page)
    # The last page has only Submit, which is never next_step's to click.
    assert not await adapter.next_step(page)

    await page.route(
        METHODS,
        html(
            "<form onsubmit=\"event.preventDefault(); document.getElementById('e').hidden=false\">"
            "<input name='b'><button type='submit'>Continue</button></form>"
            "<p class='fieldError' id='e' hidden>Country: This field is required</p>"
        ),
    )
    await page.goto(METHODS)
    with pytest.raises(StepError, match="Country: This field is required"):
        await adapter.next_step(page)


async def test_a_reviewed_refill_still_maps_a_menu_path(page: Page, tmp_path: Path) -> None:
    await page.route(exactly(APPLICATION), html(APPLICATION_HTML))
    await page.goto(APPLICATION)
    adapter = IbmAdapter(pace=no_pause)
    heard = next(f for f in await adapter.fields(page) if f.label.startswith("How did you hear"))
    path = Answer(
        field_key=heard.key,
        value="Job Boards > Internet - Job Boards/Search Engines",
        source="answer_bank",
        confidence=1.0,
    )

    report = await adapter.fill(
        page, [path], Documents(resume=tmp_path / "r.pdf"), fields=[heard], exact=True
    )

    assert [(f.actual, f.ok) for f in report.fields] == [("Job Board", True)], report.fields[
        0
    ].error


@pytest.mark.parametrize(
    ("body", "done"),
    [
        ("<form><p>Your application has been successfully submitted.</p></form>", True),
        ("<form><p>Thank you for applying!</p><select name='lang'></select></form>", False),
        ("<form><p>Application</p><input name='city'></form>", False),
    ],
)
async def test_ibms_confirmation_inside_its_page_form(page: Page, body: str, done: bool) -> None:
    await page.route(exactly(APPLICATION), html(f"<html><body>{body}</body></html>"))
    await page.goto(APPLICATION)
    assert await IbmAdapter(pace=no_pause).confirmed(page) is done


async def test_ibm_optional_communities_of_interest_is_left_blank_capture(
    page: Page, ats: MockATS, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("ibm-communities-of-interest")[0])
    fields = await extract_fields(page)
    by_label = {f.label.removesuffix(" *"): f for f in fields}
    assert by_label["Experience Level"].required
    communities = by_label["Communities of Interest"]
    assert not communities.required

    sheet = await map_answers([communities], profile)
    assert sheet.answer_for(communities.key) is None
    assert decide([communities], sheet, min_confidence=0.7).reasons == []
