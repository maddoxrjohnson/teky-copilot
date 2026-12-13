import httpx
import pytest
import respx
from pydantic import SecretStr

from teky.ats.base import Board
from teky.ats.board_search import BOARD_DOMAINS, board_queries, find_boards
from teky.config import Settings
from teky.domain.enums import AtsProvider
from teky.network.brave import BRAVE_URL
from tests.fakes import a_budget

GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards"
LEVER = "https://api.lever.co/v0/postings"


def with_key(settings: Settings) -> Settings:
    return settings.model_copy(update={"brave_api_key": SecretStr("brave-key")})


def brave_results(*urls: str) -> dict[str, object]:
    return {"web": {"results": [{"url": url, "title": "A job"} for url in urls]}}


def test_queries_cover_each_domain_per_title() -> None:
    queries = board_queries(["Data Analyst", "Data Engineer"], location="Springfield")

    assert len(queries) == 2 * len(BOARD_DOMAINS)
    # Title by title, so the first title has every domain even if the quota stops there.
    first = queries[: len(BOARD_DOMAINS)]
    assert all('"Data Analyst"' in q for q in first)
    assert {q.split()[0] for q in first} == {f"site:{d}" for d in BOARD_DOMAINS}
    assert queries[0] == 'site:boards.greenhouse.io "Data Analyst" "Springfield"'


def test_queries_without_location() -> None:
    assert board_queries(["Analyst"])[2] == 'site:jobs.lever.co "Analyst"'


def test_queries_over_the_limit_keep_the_first_titles_and_rotate_the_rest() -> None:
    n = len(BOARD_DOMAINS)
    titles = ["One", "Two", "Three", "Four"]
    every = board_queries(titles)
    limit = 2 * n + 3

    weeks = [board_queries(titles, limit=limit, turn=turn) for turn in range(len(every))]

    assert all(len(week) == limit for week in weeks)
    assert all(week[: 2 * n] == every[: 2 * n] for week in weeks)
    assert weeks[0] == every[:limit]
    assert weeks[1][2 * n :] == every[2 * n + 3 : 2 * n + 6]
    # The cut part moves on each week, so no title or domain is left out for good.
    assert {q for week in weeks for q in week} == set(every)
    assert all(len(set(week)) == limit for week in weeks)


def test_a_limit_of_whole_titles_still_leaves_room_to_rotate() -> None:
    n = len(BOARD_DOMAINS)
    titles = ["One", "Two", "Three"]
    every = board_queries(titles)

    weeks = [board_queries(titles, limit=2 * n, turn=turn) for turn in range(2)]

    assert weeks[0] == every[: 2 * n]
    assert weeks[1] == every[:n] + every[2 * n :]


def test_queries_within_the_limit_ignore_the_turn() -> None:
    every = board_queries(["One", "Two"])

    assert board_queries(["One", "Two"], limit=len(every), turn=5) == every
    assert board_queries(["One", "Two"], limit=0, turn=5) == []
    assert board_queries(["One", "Two"], limit=2, turn=1) == every[2:4]


async def test_find_boards_searches_the_turn_it_is_given(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json=brave_results())
    titles = ["Analyst", "Engineer"]

    await find_boards(http, with_key(settings), titles, limit=3, turn=1, budget=a_budget())

    asked = [call.request.url.params["q"] for call in brave.calls]
    assert asked == board_queries(titles)[3:6]


async def test_find_boards_parses_result_urls(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(BRAVE_URL).respond(
        200,
        json=brave_results(
            "https://job-boards.greenhouse.io/acmerobotics/jobs/123",
            "https://jobs.lever.co/initech/abc-def",
            "https://www.linkedin.com/jobs/view/987",
        ),
    )
    respx_mock.get(f"{GREENHOUSE}/acmerobotics").respond(200, json={"name": "Acme Robotics"})
    respx_mock.get(f"{LEVER}/initech").respond(200, json=[])

    boards = await find_boards(http, with_key(settings), ["Analyst"], limit=2, budget=a_budget())

    assert boards == [
        Board(AtsProvider.GREENHOUSE, "acmerobotics", "Acme Robotics"),
        Board(AtsProvider.LEVER, "initech"),
    ]
    hosts = {call.request.url.host for call in respx_mock.calls}
    assert hosts == {"api.search.brave.com", "boards-api.greenhouse.io", "api.lever.co"}


POD = "https://abcd.fa.us2.oraclecloud.com"
POD_SITES = f"{POD}/hcmUI/CandidateExperience/en/sites"
NAMED_SITE = (
    '<base href="/hcmUI/CandidateExperience/en/sites/careers"'
    ' data-apibaseurl="https://abcd.fa.us2.oraclecloud.com:443" data-sitenumber="CX_1">'
    '<meta property="og:site_name" content="Acme Robotics"/>'
)


async def test_an_oracle_site_found_by_its_name_is_the_board_under_its_number(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(BRAVE_URL).respond(
        200,
        json=brave_results(
            f"{POD_SITES}/careers/job/12", f"{POD_SITES}/CX_1/job/40", f"{POD_SITES}/careers"
        ),
    )
    respx_mock.get(f"{POD}/robots.txt").respond(404)
    by_name = respx_mock.get(f"{POD_SITES}/careers").respond(200, html=NAMED_SITE)
    by_number = respx_mock.get(f"{POD_SITES}/CX_1").respond(200, html=NAMED_SITE)
    board = Board(AtsProvider.ORACLE, "abcd.fa.us2.oraclecloud.com|CX_1", "Acme Robotics")

    assert await find_boards(http, with_key(settings), ["Analyst"], limit=1, budget=a_budget()) == [
        board
    ]
    assert (len(by_name.calls), len(by_number.calls)) == (1, 0)

    # The number's address failing once doesn't hide the board its name then finds.
    respx_mock.get(BRAVE_URL).respond(
        200, json=brave_results(f"{POD_SITES}/CX_1/job/40", f"{POD_SITES}/careers")
    )
    by_number.respond(503)
    assert await find_boards(http, with_key(settings), ["Analyst"], limit=1, budget=a_budget()) == [
        board
    ]
    by_number.respond(200, html=NAMED_SITE)

    # A board already on file under its number isn't handed back under its name.
    known = [(AtsProvider.ORACLE, board.slug)]
    assert (
        await find_boards(
            http, with_key(settings), ["Analyst"], limit=1, known=known, budget=a_budget()
        )
        == []
    )


async def test_known_and_missing_boards_are_left_out(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(BRAVE_URL).respond(
        200,
        json=brave_results(
            "https://boards.greenhouse.io/AcmeRobotics", "https://jobs.lever.co/gone"
        ),
    )
    # Lever tries its EU host too; nothing answers for this board anywhere.
    respx_mock.route().respond(404)

    boards = await find_boards(
        http,
        with_key(settings),
        ["Analyst"],
        limit=1,
        known=[(AtsProvider.GREENHOUSE, "acmerobotics")],
        budget=a_budget(),
    )

    assert boards == []
    assert not any(call.request.url.host == "boards-api.greenhouse.io" for call in respx_mock.calls)


async def test_quota_respected(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json=brave_results())

    await find_boards(http, with_key(settings), ["Analyst", "Engineer"], limit=4, budget=a_budget())

    assert brave.call_count == 4


async def test_find_boards_stops_when_the_budget_is_spent(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(
        200, json=brave_results("https://jobs.lever.co/initech")
    )
    respx_mock.get(f"{LEVER}/initech").respond(200, json=[])

    boards = await find_boards(
        http,
        with_key(settings),
        ["Analyst", "Engineer"],
        limit=6,
        budget=a_budget(per_week=2),
    )

    # The two searches the week allowed were made, and what they found is kept.
    assert brave.call_count == 2
    assert boards == [Board(AtsProvider.LEVER, "initech")]


async def test_failed_query_is_skipped(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(BRAVE_URL).mock(
        side_effect=[
            httpx.Response(403),
            httpx.Response(200, text="not json"),
            httpx.Response(200, json=brave_results("https://jobs.lever.co/initech")),
        ]
    )
    respx_mock.get(f"{LEVER}/initech").respond(200, json=[])

    boards = await find_boards(http, with_key(settings), ["Analyst"], limit=3, budget=a_budget())

    assert boards == [Board(AtsProvider.LEVER, "initech")]


async def test_no_key_is_a_noop(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    no_key = settings.model_copy(update={"brave_api_key": None})

    assert await find_boards(http, no_key, ["Analyst"], limit=10, budget=a_budget()) == []
    assert not respx_mock.calls


async def test_deadline_keeps_what_was_found_and_stops_searching(
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr("teky.ats.board_search.monotonic", lambda: clock[0])
    brave = respx_mock.get(BRAVE_URL).respond(
        200, json=brave_results("https://jobs.lever.co/initech")
    )

    def probe(request: httpx.Request) -> httpx.Response:
        clock[0] = 100.0  # the deadline passes while the first query's board is checked
        return httpx.Response(200, json=[])

    respx_mock.get(f"{LEVER}/initech").mock(side_effect=probe)

    boards = await find_boards(
        http, with_key(settings), ["Analyst"], limit=4, deadline=50.0, budget=a_budget()
    )

    assert boards == [Board(AtsProvider.LEVER, "initech")]
    assert brave.call_count == 1
