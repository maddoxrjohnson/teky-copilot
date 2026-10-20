import dns.resolver
import httpx
import pytest
import respx
import structlog.testing

from teky.domain.enums import EmailStatus
from teky.network import email
from teky.network.email import (
    HUNTER_API,
    DomainPattern,
    EmailGuess,
    Hunter,
    MxCache,
    Pattern,
    apply_verification,
    infer_email,
    learn_pattern,
    local_part,
    patterns_for,
)
from tests.network.conftest import FakeMx

DOMAIN = "acme.example"


@pytest.mark.parametrize(
    ("pattern", "local"),
    [
        (Pattern.FIRST_DOT_LAST, "jane.doe"),
        (Pattern.FLAST, "jdoe"),
        (Pattern.FIRST, "jane"),
        (Pattern.FIRSTL, "janed"),
        (Pattern.FIRST_UNDERSCORE_LAST, "jane_doe"),
    ],
)
def test_patterns(pattern: Pattern, local: str) -> None:
    assert local_part(pattern, "jane", "doe") == local
    assert patterns_for("Jane Q. Doe", f"{local}@{DOMAIN}") == [pattern]


def test_hyphenated_surnames_teach_the_pattern_either_way() -> None:
    assert patterns_for("Mary Smith-Jones", "mary.smith-jones@acme.example") == [
        Pattern.FIRST_DOT_LAST
    ]
    assert patterns_for("Mary Smith-Jones", "mary.smithjones@acme.example") == [
        Pattern.FIRST_DOT_LAST
    ]


def test_learns_the_pattern_most_addresses_follow() -> None:
    known = [
        ("Jane Doe", "jdoe@acme.example"),
        ("Priya Raman", "praman@acme.example"),
        ("Tom Becker", "tom.becker@acme.example"),
        # Personal and other-company addresses say nothing about acme.example.
        ("Sam Stranger", "sam.stranger@example.com"),
        ("Lena Fischer", "lena.fischer@other.example"),
    ]
    assert learn_pattern(DOMAIN, known) == DomainPattern(Pattern.FLAST, 2)


def test_hunters_pattern_counts_double() -> None:
    known = [("Jane Doe", "jdoe@acme.example")]
    assert learn_pattern(DOMAIN, known, Pattern.FIRST_DOT_LAST) == DomainPattern(
        Pattern.FIRST_DOT_LAST, 2
    )
    assert learn_pattern(DOMAIN, []) is None


def guess(**overrides: object) -> EmailGuess:
    args: dict[str, object] = {
        "published": None,
        "pattern": None,
        "has_mx": True,
        "verifier_available": True,
    } | overrides
    return infer_email("José Álvarez", DOMAIN, **args)  # type: ignore[arg-type]


def test_published_addresses_are_likely() -> None:
    assert guess(published="jose@acme.example") == EmailGuess(
        "jose@acme.example", EmailStatus.LIKELY, 0.9
    )


def test_a_well_supported_pattern_is_likely() -> None:
    result = guess(pattern=DomainPattern(Pattern.FLAST, 3))
    assert result == EmailGuess("jalvarez@acme.example", EmailStatus.LIKELY, 0.8)


def test_a_single_example_stays_unverified() -> None:
    result = guess(pattern=DomainPattern(Pattern.FIRST, 1))
    assert (result.email, result.status) == ("jose@acme.example", EmailStatus.UNVERIFIED)


def test_without_a_pattern_the_default_is_a_low_confidence_guess() -> None:
    result = guess()
    assert result == EmailGuess("jose.alvarez@acme.example", EmailStatus.UNVERIFIED, 0.3)


def test_without_a_verifier_confidence_drops() -> None:
    assert guess(verifier_available=False).confidence < guess().confidence
    assert guess(has_mx=None).confidence < guess().confidence


def test_a_domain_without_mail_servers_gets_no_guess() -> None:
    assert guess(has_mx=False) == EmailGuess(None, EmailStatus.INVALID, 0.0)


@pytest.mark.parametrize(
    ("result", "score", "status"),
    [
        ("valid", 97.0, EmailStatus.VERIFIED),
        ("invalid", 0.0, EmailStatus.INVALID),
        ("accept_all", 70.0, EmailStatus.LIKELY),
        ("unknown", None, EmailStatus.LIKELY),
    ],
)
def test_verification_states(result: str, score: float | None, status: EmailStatus) -> None:
    before = EmailGuess("jdoe@acme.example", EmailStatus.LIKELY, 0.7)
    assert apply_verification(before, result, score).status is status


def test_a_low_verifier_score_lowers_confidence() -> None:
    before = EmailGuess("jdoe@acme.example", EmailStatus.UNVERIFIED, 0.5)
    assert apply_verification(before, "unknown", 10.0).confidence == 0.35


async def test_mx_answers_are_cached() -> None:
    fake = FakeMx({DOMAIN: True})
    cache = MxCache(fake)
    assert await cache(DOMAIN) is True
    assert await cache("ACME.example") is True
    assert await cache("nomail.example") is None
    assert fake.asked == [DOMAIN, "nomail.example"]


async def test_dns_mx_check_reads_records(monkeypatch: pytest.MonkeyPatch) -> None:
    class Record:
        def __init__(self, exchange: str) -> None:
            self.exchange = exchange

    answers: dict[str, list[Record] | Exception] = {
        "acme.example": [Record("mx1.acme.example.")],
        "nullmx.example": [Record(".")],
        "gone.example": dns.resolver.NXDOMAIN(),
        "slow.example": dns.resolver.LifetimeTimeout(timeout=5.0, errors={}),
    }

    async def resolve(self: object, domain: str, rdtype: str) -> list[Record]:
        assert rdtype == "MX"
        answer = answers[domain]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(email.dns.asyncresolver.Resolver, "resolve", resolve)
    assert await email.dns_mx_check("acme.example") is True
    assert await email.dns_mx_check("nullmx.example") is False
    assert await email.dns_mx_check("gone.example") is False
    assert await email.dns_mx_check("slow.example") is None


async def test_hunter_domain_search_and_verify(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{HUNTER_API}/domain-search").respond(
        200,
        json={
            "data": {
                "pattern": "{f}{last}",
                "emails": [
                    {"value": "JDoe@acme.example", "first_name": "Jane", "last_name": "Doe"},
                    {"value": "info@acme.example", "first_name": None, "last_name": None},
                ],
            }
        },
    )
    verify = respx_mock.get(f"{HUNTER_API}/email-verifier").respond(
        200, json={"data": {"status": "valid", "score": 96}}
    )
    hunter = Hunter(http, "hunter-key")

    found = await hunter.domain_search(DOMAIN)
    assert found is not None
    assert found.pattern is Pattern.FLAST
    assert found.emails == [("Jane Doe", "jdoe@acme.example")]
    assert await hunter.verify("praman@acme.example") == ("valid", 96.0)
    assert verify.calls.last.request.url.params["email"] == "praman@acme.example"
    for call in respx_mock.calls:
        assert call.request.headers["X-API-KEY"] == "hunter-key"
        assert "hunter-key" not in str(call.request.url)
    # The free plan's cap; a higher limit is refused outright.
    assert respx_mock.calls[0].request.url.params["limit"] == "10"


async def test_hunter_errors_mean_no_answer(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.route(host="api.hunter.io").respond(401, json={"errors": []})
    hunter = Hunter(http, "secret-key")
    with structlog.testing.capture_logs() as logs:
        assert await hunter.domain_search(DOMAIN) is None
        assert await hunter.verify("x@acme.example") is None

    assert [(e["event"], e["status"]) for e in logs] == [
        ("contacts.hunter_domain_failed", 401),
        ("contacts.hunter_verify_failed", 401),
    ]
    assert "secret-key" not in repr(logs)
    assert "x@acme.example" not in repr(logs)
