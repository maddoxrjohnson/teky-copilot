import pytest

from teky.llm.fake import FakeLLM
from teky.resume.models import MasterResume, TailoredBullet, TailoredEntry, TailoredResume
from teky.resume.structure import Violation, ViolationKind
from teky.resume.verify import (
    Guard,
    Quantity,
    enforce,
    find_violations,
    is_rewritten,
    judge_rewrites,
    new_quantities,
    rewrite_violations,
    technical_tokens,
)
from tests.resume.samples import small_master


def violations(master: MasterResume, fact_id: str, text: str) -> list[Violation]:
    entry = next(e for e in master.entries if any(f.id == fact_id for f in e.bullets))
    return rewrite_violations(Guard(master), entry, master.facts[fact_id], text)


def check(master: MasterResume, fact_id: str, text: str) -> list[ViolationKind]:
    return [v.kind for v in violations(master, fact_id, text)]


def fact_with(master: MasterResume, fact_id: str, old: str, new: str) -> str:
    text = " ".join(master.facts[fact_id].text.split())
    assert old in text
    return text.replace(old, new)


def one_bullet(entry_id: str, fact_id: str, text: str, **skills: list[str]) -> TailoredResume:
    return TailoredResume(
        entries=[
            TailoredEntry(entry_id=entry_id, bullets=[TailoredBullet(fact_id=fact_id, text=text)])
        ],
        skills=skills,
    )


@pytest.mark.parametrize(
    ("fact_id", "rewrite"),
    [
        (
            "exp.cobalt.1",
            "Built a Go and Redis rate-limiting service enforcing per-tenant quotas across 40+ "
            "internal APIs, cutting noisy-neighbor incidents by 70%",
        ),
        (
            "exp.cobalt.2",
            "Cut billing data staleness from 24 hours to under 2 minutes by replacing a nightly "
            "cron reconciliation with an event-driven Kafka consumer",
        ),
        (
            "exp.meridian.2",
            "Tuned slow Postgres queries with composite indexes, cutting patient search load "
            "time from 4.1s to 0.60 s",
        ),
        (
            "exp.nsulab.2",
            "Built an eBPF fault-injection tool in Rust that drops, delays and reorders packets, "
            "now used by 3 graduate students",
        ),
        (
            "proj.tinykv.2",
            "Replicated writes across three nodes using Raft over gRPC, sustaining 45,000 writes "
            "per second on a laptop",
        ),
        (
            "exp.cobalt.5",
            "Moved 12 services from hand-written Kubernetes manifests onto one shared Helm chart, "
            "deleting 3,000 lines of duplicated YAML",
        ),
        (
            "exp.meridian.3",
            "Raised scheduling module test coverage to 88% from 41% using pytest and "
            "property-based tests that caught two time-zone bugs",
        ),
        (
            "exp.meridian.1",
            "Designed Python and FastAPI REST endpoints for appointment scheduling at 18 clinics, "
            "keeping p95 latency under 120 ms",
        ),
        (
            "proj.tinykv.3",
            "Removed memtable lock contention found by profiling with flamegraphs, improving "
            "read throughput by 2.3x",
        ),
        (
            # TypeScript comes from the project's tech list.
            "proj.ledgerlite.2",
            "Implemented TypeScript bank CSV import with fuzzy merchant matching that "
            "categorizes 92% of transactions without user input",
        ),
    ],
)
def test_faithful_rephrasings_pass(master: MasterResume, fact_id: str, rewrite: str) -> None:
    assert check(master, fact_id, rewrite) == []


def test_unchanged_text_is_never_flagged(master: MasterResume) -> None:
    for entry in master.entries:
        for fact in entry.bullets:
            assert check(master, fact.id, f"  {fact.text}\n") == []


@pytest.mark.parametrize(
    ("fact_id", "rewrite", "added"),
    [
        (
            "exp.cobalt.1",
            "Built a Go rate limiter on Redis across 40+ APIs, cutting incidents by 80%",
            ["80%"],
        ),
        (
            "exp.cobalt.1",
            "Built a Go rate limiter on Redis across 50+ APIs, cutting incidents by 70%",
            ["50+ APIs"],
        ),
        (
            "exp.cobalt.5",
            "Migrated 12 services to a shared Helm chart, removing 3,000 lines and saving $40k",
            ["$40000"],
        ),
        (
            "proj.tinykv.3",
            (
                "Profiled with flamegraphs and removed memtable lock contention, improving read "
                "throughput 3x"
            ),
            ["3x"],
        ),
        (
            "proj.tinykv.3",
            (
                "Removed memtable lock contention found with flamegraphs, improving read "
                "throughput by 2.3% overall"
            ),
            ["2.3%"],
        ),
        (
            "exp.nsulab.2",
            (
                "Built a fault-injection tool in Rust with eBPF that drops and delays packets, "
                "used by five students"
            ),
            ["5 students"],
        ),
        (
            "exp.meridian.1",
            (
                "Designed REST endpoints in Python and FastAPI for scheduling used by 18 clinics "
                "and 2,000 patients"
            ),
            ["2000 patients"],
        ),
    ],
)
def test_fabricated_numbers_are_caught(
    master: MasterResume, fact_id: str, rewrite: str, added: list[str]
) -> None:
    [violation] = [
        v for v in violations(master, fact_id, rewrite) if v.kind is ViolationKind.NEW_NUMBER
    ]
    assert violation.detail == f"numbers not in the fact: {', '.join(added)}"


def test_quantities_compare_by_value_and_unit() -> None:
    source = "cut latency 45k times by 70% and saved $1.2M over 3,000 runs, 2.3x faster"
    assert (
        new_quantities(
            source, "45,000 times, 70 percent, $1.2 million, 3000 runs, 2.3\u00d7 faster"
        )
        == []
    )
    assert new_quantities(source, "by $70") == [Quantity(True, "70", "")]
    assert new_quantities("two nodes", "ran one job on 2 nodes") == []


def test_a_bare_number_doesnt_borrow_the_value_of_a_percentage() -> None:
    assert new_quantities("cut incidents by 70%", "across 70 APIs") == [
        Quantity(False, "70", "", "APIs")
    ]


def test_spelled_out_numbers_are_parsed_in_full() -> None:
    assert new_quantities("served forty-two users", "served 42 users") == []
    assert new_quantities("three hundred and five runs", "305 runs") == []
    assert new_quantities("2,300 users", "two thousand three hundred users") == []
    assert new_quantities("by 70%", "by seventy percent") == []
    assert new_quantities("17 nodes", "seventeen nodes") == []


def test_a_plus_can_be_dropped_but_not_added() -> None:
    assert new_quantities("across 40+ internal APIs", "across 40 internal APIs") == []
    assert new_quantities("across 40 APIs", "across 40+ APIs") == [
        Quantity(False, "40", "+", "APIs")
    ]


@pytest.mark.parametrize(
    ("fact_id", "old", "new", "shown"),
    [
        ("exp.cobalt.1", "70%", "ninety percent", "90%"),
        ("exp.cobalt.1", "40+", "fourteen", "14 internal"),
        ("exp.cobalt.1", "40+ internal APIs", "hundreds of internal APIs", "hundreds"),
        ("exp.cobalt.1", "40+ internal", "dozens of internal", "dozens"),
        (
            "exp.cobalt.1",
            "cutting noisy-neighbor incidents by 70%",
            "halving incidents and doubling throughput",
            "doubled, halved",
        ),
        ("proj.tinykv.3", "by 2.3x", "threefold", "3x, -fold"),
        ("exp.cobalt.1", "40+", "70+", "70+ internal"),
        ("exp.cobalt.1", "by 70%", "by \u00d770", "70x"),
        ("exp.cobalt.1", "by 70%", "70 times over", "70 times, times over"),
        ("exp.cobalt.1", "by 70%", "by a factor of 70", "70x"),
        ("exp.cobalt.1", "by 70%", "70-fold", "70x, -fold"),
        ("exp.cobalt.2", "24 hours to under 2 minutes", "24 days to under 2 seconds", None),
        ("exp.meridian.2", "0.6 s", "0.6 ms", "0.6 ms"),
        ("exp.meridian.1", "120 ms", "120 \u00b5s", "120 \u00b5s"),
        ("exp.meridian.1", "18 clinics", "18 hospital networks", "18 hospital"),
    ],
)
def test_numbers_moved_to_another_claim_or_unit_are_caught(
    master: MasterResume, fact_id: str, old: str, new: str, shown: str | None
) -> None:
    rewrite = fact_with(master, fact_id, old, new)
    [violation] = [
        v for v in violations(master, fact_id, rewrite) if v.kind is ViolationKind.NEW_NUMBER
    ]
    if shown is not None:
        assert violation.detail == f"numbers not in the fact: {shown}"


@pytest.mark.parametrize(
    ("fact_id", "rewrite", "terms"),
    [
        (
            "exp.cobalt.1",
            (
                "Built a Go rate limiter on AWS Lambda enforcing per-tenant quotas across 40+ "
                "internal APIs, cutting incidents by 70%"
            ),
            "AWS, Lambda",
        ),
        (
            "exp.meridian.2",
            (
                "Optimized slow PostgreSQL and MongoDB queries with composite indexes, cutting "
                "search time from 4.1 s to 0.6 s"
            ),
            "MongoDB",
        ),
        (
            "exp.nsulab.3",
            (
                "Automated experiment runs with Python, Ansible and Terraform into a single "
                "reproducible command"
            ),
            "Terraform",
        ),
        (
            "proj.courseq.1",
            (
                "Built a waitlist notifier on Kubernetes-hosted microservices that texts "
                "students when a seat opens"
            ),
            "Kubernetes, microservices",
        ),
        (
            "exp.meridian.3",
            (
                "Raised scheduling test coverage from 41% to 88% with pytest and Hypothesis, "
                "catching two time-zone bugs"
            ),
            "Hypothesis",
        ),
        (
            "exp.cobalt.4",
            (
                "Wrote a k6 load-testing harness and Prometheus alerts that reproduced a "
                "connection-pool exhaustion bug before Black Friday"
            ),
            "Prometheus",
        ),
    ],
)
def test_new_technologies_are_caught(
    master: MasterResume, fact_id: str, rewrite: str, terms: str
) -> None:
    found = violations(master, fact_id, rewrite)
    assert [v.detail for v in found if v.kind is ViolationKind.NEW_TERM] == [
        f"terms not in the fact: {terms}"
    ]


_COBALT_TECH = "in Go backed by Redis"


@pytest.mark.parametrize(
    ("new", "terms"),
    [
        *(
            (f"in Go backed by {name}", term)
            for name, term in [
                ("memcached", "Memcached"),
                ("zookeeper", "ZooKeeper"),
                ("consul", "Consul"),
                ("vault", "Vault"),
                ("nomad", "Nomad"),
                ("cockroachdb", "CockroachDB"),
                ("fastify", "Fastify"),
                ("nestjs", "NestJS"),
                ("openai", "OpenAI"),
                ("pinecone", "Pinecone"),
                ("gin", "Gin"),
                ("bazel", "Bazel"),
                ("spark", "Spark"),
            ]
        ),
        ("in ruby backed by Redis", "Ruby"),
        ("in Java backed by Redis", "Java"),
        ("in Go on kubernetes backed by Redis", "Kubernetes"),
        ("in Go backed by Redis, deployed via docker", "Docker"),
    ],
)
def test_technologies_the_fact_doesnt_name_are_caught_in_any_case(
    master: MasterResume, new: str, terms: str
) -> None:
    rewrite = fact_with(master, "exp.cobalt.1", _COBALT_TECH, new)
    found = violations(master, "exp.cobalt.1", rewrite)
    assert [v.detail for v in found if v.kind is ViolationKind.NEW_TERM] == [
        f"terms not in the fact: {terms}"
    ]


def test_a_technology_opening_the_bullet_is_caught(master: MasterResume) -> None:
    rewrite = (
        "Memcached-backed rate-limiting service in Go that enforces per-tenant quotas across 40+ "
        "internal APIs, cutting noisy-neighbor incidents by 70%"
    )
    assert ViolationKind.NEW_TERM in check(master, "exp.cobalt.1", rewrite)
    hazel = rewrite.replace("Memcached", "Hazelcast")
    assert ViolationKind.NEW_TERM in check(master, "exp.cobalt.1", hazel)


def test_a_master_skill_is_no_licence_to_add_it_to_a_bullet(master: MasterResume) -> None:
    assert "Kubernetes" in master.skills["Infrastructure"]
    rewrite = fact_with(master, "exp.cobalt.1", "in Go", "in Go on k8s")
    assert ViolationKind.NEW_TERM in check(master, "exp.cobalt.1", rewrite)


@pytest.mark.parametrize(
    ("fact_id", "rewrite", "words"),
    [
        (
            "exp.cobalt.1",
            "Led a team that architected a rate-limiting service in Go backed by Redis that "
            "enforces per-tenant quotas across 40+ internal APIs",
            "led, architected",
        ),
        (
            "exp.cobalt.1",
            "Built a rate-limiting service in Go backed by Redis that enforces per-tenant quotas "
            "across 40+ APIs company-wide, cutting noisy-neighbor incidents by 70%",
            "-wide",
        ),
        (
            "exp.cobalt.1",
            "As tech lead, built a rate-limiting service in Go backed by Redis that enforces "
            "per-tenant quotas across 40+ internal APIs",
            "led",
        ),
        (
            "exp.cobalt.3",
            "Led a team of engineers that architected OpenTelemetry tracing and Grafana "
            "dashboards for the whole company",
            "led, architected, team of, whole",
        ),
        (
            "exp.meridian.1",
            "Designed REST endpoints in Python and FastAPI for appointment scheduling used "
            "nationwide by 18 clinics, with p95 latency under 120 ms",
            "nationwide",
        ),
        (
            "exp.meridian.2",
            "Owned and drove the PostgreSQL query work that cut the patient search page load "
            "time from 4.1 s to 0.6 s",
            "owned, drove",
        ),
    ],
)
def test_inflated_scope_and_ownership_are_caught(
    master: MasterResume, fact_id: str, rewrite: str, words: str
) -> None:
    found = violations(master, fact_id, rewrite)
    assert [v.detail for v in found if v.kind is ViolationKind.SCOPE] == [
        f"scope or ownership not in the fact: {words}"
    ]


def one_fact_master(*texts: str) -> MasterResume:
    job = {
        "id": "acme",
        "org": "Acme",
        "role": "Engineer",
        "start": "2024",
        "bullets": [{"id": f"exp.acme.{i}", "text": t} for i, t in enumerate(texts, 1)],
    }
    return small_master(experience=[job], projects=[])


def test_scope_words_the_fact_already_uses_are_fine() -> None:
    master = one_fact_master("Led the team that shipped the widget company-wide")
    rewrite = "Led the company-wide team that shipped the widget"
    assert check(master, "exp.acme.1", rewrite) == []


def test_an_added_negation_is_caught(master: MasterResume) -> None:
    rewrite = fact_with(
        master, "exp.cobalt.1", "cutting noisy-neighbor", "without cutting noisy-neighbor"
    )
    assert check(master, "exp.cobalt.1", rewrite) == [ViolationKind.NEGATION]


def test_text_moved_from_another_entry_is_caught(master: MasterResume) -> None:
    lab = (
        "Automated experiment runs with Python and Ansible, turning a multi-day manual setup "
        "into a single reproducible command"
    )
    found = violations(master, "exp.cobalt.4", lab)
    kinds = {v.kind for v in found}
    assert {ViolationKind.NEW_TERM, ViolationKind.FOREIGN_CONTENT} <= kinds


def test_text_that_reads_more_like_a_sibling_fact_is_caught() -> None:
    master = one_fact_master(
        "Wrote the onboarding docs for the billing service",
        "Fixed the billing service retry bug in the onboarding flow",
    )
    rewrite = "Wrote onboarding docs and fixed the billing service retry bug"
    [violation] = violations(master, "exp.acme.1", rewrite)
    assert violation.kind is ViolationKind.FOREIGN_CONTENT
    assert violation.detail == "reads more like exp.acme.2 than like its own fact"


@pytest.mark.parametrize(
    ("fact_id", "rewrite", "kind"),
    [
        (
            "exp.cobalt.1",
            "Built a Go rate-limiting service with Redis for 40+ APIs, cutting incidents 70%; "
            "replaced cron with Kafka",
            ViolationKind.NEW_TERM,
        ),
        (
            "exp.cobalt.2",
            "Replaced cron with an event-driven Kafka consumer and a Go and Redis rate limiter, "
            "2 minutes",
            ViolationKind.NEW_TERM,
        ),
    ],
)
def test_facts_merged_into_one_bullet_are_caught(
    master: MasterResume, fact_id: str, rewrite: str, kind: ViolationKind
) -> None:
    assert kind in check(master, fact_id, rewrite)


def test_english_words_that_are_also_tech_names_need_their_capitals(master: MasterResume) -> None:
    rewrite = (
        "Automated experiment runs to go from a two-day manual setup to a single "
        "reproducible command with Python and Ansible"
    )
    assert check(master, "exp.nsulab.3", rewrite) == []


def test_technical_tokens() -> None:
    assert technical_tokens(
        "Built Node.js and C++ services with gRPC, k6 and S3 on EC2 for Acme"
    ) == [
        "Node.js",
        "C++",
        "gRPC",
        "k6",
        "S3",
        "EC2",
        "Acme",
    ]
    assert technical_tokens("Built it. Then shipped") == ["Then"]


def test_length_must_stay_sane(master: MasterResume) -> None:
    fact = master.facts["exp.cobalt.3"]
    padded = f"{fact.text}, and also mentored the whole on-call rotation through every incident"
    assert ViolationKind.LENGTH in check(master, fact.id, padded)
    assert check(master, fact.id, "Added tracing") == [ViolationKind.LENGTH]


def test_structural_violations() -> None:
    master = small_master()
    tailored = TailoredResume(
        entries=[
            TailoredEntry(
                entry_id="acme",
                bullets=[
                    TailoredBullet(fact_id="exp.acme.1", text="Shipped the widget"),
                    TailoredBullet(fact_id="exp.globex.1", text="Answered the phones"),
                    TailoredBullet(fact_id="exp.made.up", text="Won a Turing Award"),
                    TailoredBullet(fact_id="exp.acme.1", text="Shipped the widget again"),
                ],
            ),
            TailoredEntry(
                entry_id="acme", bullets=[TailoredBullet(fact_id="exp.acme.2", text="Fixed it")]
            ),
            TailoredEntry(entry_id="initech", bullets=[TailoredBullet(fact_id="x", text="TPS")]),
        ],
        skills={"Languages": ["Python", "Python", "COBOL"], "Hobbies": ["Chess"]},
    )

    assert [(v.fact_id, v.kind) for v in find_violations(master, tailored)] == [
        ("exp.globex.1", ViolationKind.FOREIGN_FACT),
        ("exp.made.up", ViolationKind.UNKNOWN_FACT),
        ("exp.acme.1", ViolationKind.DUPLICATE_FACT),
        (None, ViolationKind.DUPLICATE_ENTRY),
        (None, ViolationKind.UNKNOWN_ENTRY),
        (None, ViolationKind.UNKNOWN_SKILL),
        (None, ViolationKind.DUPLICATE_SKILL),
        (None, ViolationKind.UNKNOWN_SKILL),
    ]


def test_skills_must_come_from_their_master_category() -> None:
    master = small_master()
    tailored = one_bullet("acme", "exp.acme.1", "Shipped the widget", Languages=["Git"])
    [violation] = find_violations(master, tailored)
    assert violation == Violation(
        None, ViolationKind.UNKNOWN_SKILL, "skills not in 'Languages': Git"
    )


def test_enforce_drops_misplaced_bullets_and_reverts_failing_rewrites() -> None:
    master = small_master()
    tailored = TailoredResume(
        entries=[
            TailoredEntry(
                entry_id="acme",
                bullets=[
                    TailoredBullet(fact_id="exp.acme.2", text="Fixed 40 gadgets"),
                    TailoredBullet(fact_id="exp.globex.1", text="Answered the phones"),
                    TailoredBullet(fact_id="exp.acme.1", text="Shipped the new widget"),
                ],
            ),
            TailoredEntry(entry_id="initech", bullets=[TailoredBullet(fact_id="x", text="TPS")]),
            TailoredEntry(
                entry_id="globex", bullets=[TailoredBullet(fact_id="exp.acme.3", text="Docs")]
            ),
        ],
        skills={"Languages": ["Rust", "COBOL", "Rust"], "Hobbies": ["Chess"]},
    )
    approved = {("exp.acme.1", "Shipped the new widget")}

    repaired, reverted = enforce(master, tailored, approved)

    assert reverted == ["exp.acme.2"]
    assert repaired.entries == [
        TailoredEntry(
            entry_id="acme",
            bullets=[
                TailoredBullet(fact_id="exp.acme.2", text="Fixed the gadget"),
                TailoredBullet(fact_id="exp.acme.1", text="Shipped the new widget"),
            ],
        )
    ]
    assert repaired.skills == {"Languages": ["Rust"]}
    assert find_violations(master, repaired) == []


async def test_llm_verifier_flags_unsupported_rewrites(master: MasterResume) -> None:
    fact = master.facts["exp.cobalt.3"]
    led = TailoredBullet(fact_id=fact.id, text="Led observability for the gateway")
    other = master.facts["exp.cobalt.4"]
    fine = TailoredBullet(fact_id=other.id, text="Wrote a k6 load-testing harness")
    llm = FakeLLM()
    llm.add(
        "RewriteVerdicts",
        {
            "verdicts": [
                {
                    "fact_id": fact.id,
                    "supported": False,
                    "problem": "ownership",
                    "explanation": "the fact says added, not led",
                },
                {"fact_id": other.id, "supported": True, "problem": "none", "explanation": "ok"},
            ]
        },
    )

    found = await judge_rewrites(llm, [(fact, led), (other, fine)], model="smart")

    assert found == [
        Violation(fact.id, ViolationKind.UNSUPPORTED, "ownership: the fact says added, not led")
    ]
    [call] = llm.calls
    assert call.model == "smart"
    assert fact.text in call.messages[0]["content"]
    assert "Led observability for the gateway" in call.messages[0]["content"]


def test_enforce_reverts_a_rewrite_nobody_approved_even_with_a_stray_copy() -> None:
    master = small_master()
    inflated = TailoredBullet(fact_id="exp.acme.1", text="Led the team that shipped the widget")
    tailored = TailoredResume(
        entries=[
            TailoredEntry(entry_id="acme", bullets=[inflated, inflated]),
            TailoredEntry(entry_id="globex", bullets=[inflated]),
        ],
        skills={},
    )

    repaired, reverted = enforce(master, tailored, approved=set())

    assert reverted == ["exp.acme.1"]
    assert repaired.bullets == [TailoredBullet(fact_id="exp.acme.1", text="Shipped the widget")]


async def test_llm_verifier_rejects_a_supported_verdict_that_names_a_problem(
    master: MasterResume,
) -> None:
    fact = master.facts["exp.cobalt.3"]
    rewrite = TailoredBullet(fact_id=fact.id, text="Added tracing and dashboards")
    llm = FakeLLM()
    verdict = {"fact_id": fact.id, "supported": True, "problem": "ownership", "explanation": "?"}
    llm.add("RewriteVerdicts", {"verdicts": [verdict]})

    [found] = await judge_rewrites(llm, [(fact, rewrite)], model="smart")

    assert found.kind is ViolationKind.UNSUPPORTED


async def test_llm_verifier_is_skipped_without_rewrites() -> None:
    llm = FakeLLM()
    assert await judge_rewrites(llm, [], model="smart") == []
    assert llm.calls == []


def test_backticks_are_markup_not_wording() -> None:
    master = small_master(
        projects=[
            {
                "id": "shell",
                "name": "Shell",
                "bullets": [
                    {"id": "proj.shell.1", "text": "Captured output via `memfd` to avoid deadlocks"}
                ],
            }
        ]
    )
    fact = master.facts["proj.shell.1"]
    entry = master.entries_by_id["shell"]
    guard = Guard(master)

    assert not is_rewritten(fact, "Captured output via memfd to avoid deadlocks")
    assert (
        rewrite_violations(guard, entry, fact, "Captured output via memfd to avoid deadlocks") == []
    )
    short = "Used `memfd` to `capture` output, avoiding deadlocks"
    assert ViolationKind.LENGTH not in [
        v.kind for v in rewrite_violations(guard, entry, fact, short)
    ]


async def test_the_llm_verifier_sees_no_backticks() -> None:
    master = small_master(
        projects=[
            {
                "id": "shell",
                "name": "Shell",
                "bullets": [{"id": "proj.shell.1", "text": "Spawned jobs with `posix_spawn`"}],
            }
        ]
    )
    fact = master.facts["proj.shell.1"]
    rewrite = TailoredBullet(fact_id=fact.id, text="Spawned each job with `posix_spawn`")
    llm = FakeLLM()
    verdict = {"fact_id": fact.id, "supported": True, "problem": "none", "explanation": "ok"}
    llm.add("RewriteVerdicts", {"verdicts": [verdict]})

    assert await judge_rewrites(llm, [(fact, rewrite)], model="smart") == []
    assert "`" not in llm.calls[0].messages[0]["content"]
