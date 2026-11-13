import uuid
from pathlib import Path

import pytest

from teky.llm.base import LLMError
from teky.llm.fake import FakeLLM
from teky.resume.models import MasterResume, load_master
from teky.resume.render import render
from teky.resume.structure import ViolationKind
from teky.resume.tailor import (
    JobRequirements,
    TailorDraft,
    TailorError,
    TailorResult,
    master_prompt,
    tailor_resume,
    tailor_system,
    to_tailored,
)
from teky.resume.verify import RewriteVerdicts, find_violations
from tests.resume.canned import (
    COMPANY,
    EXPERIENCED,
    EXTRAS,
    JOB_DESCRIPTION,
    JOB_TITLE,
    RELEVANCE,
    REQUIREMENTS,
    REWRITES,
    draft,
    fake_llm,
    judged,
)
from tests.resume.samples import full_master, small_master

JOB_ID = uuid.UUID("6f1c2a0e-0000-4000-8000-000000000001")


async def tailor(llm: FakeLLM, master: MasterResume) -> TailorResult:
    return await tailor_resume(
        llm,
        master,
        job_id=JOB_ID,
        title=JOB_TITLE,
        company=COMPANY,
        description=JOB_DESCRIPTION,
        smart_model="smart",
        fast_model="fast",
    )


def texts(result: TailorResult) -> dict[str, str]:
    return {bullet.fact_id: bullet.text for bullet in result.tailored.bullets}


async def test_faithful_tailoring_passes_on_the_first_attempt(master: MasterResume) -> None:
    llm = fake_llm(draft(master))

    result = await tailor(llm, master)

    assert result.attempts == 1
    assert result.violations == []
    assert result.reverted == []
    assert sorted(result.rewritten) == sorted(REWRITES)
    assert result.requirements == REQUIREMENTS
    assert result.tailored.job_id == JOB_ID
    assert [e.entry_id for e in result.tailored.entries] == [
        "cobalt",
        "meridian",
        "tinykv",
        "nsu-lab",
    ]
    assert result.tailored.source_fact_ids[:2] == ["exp.cobalt.1", "exp.cobalt.2"]
    assert find_violations(master, result.tailored) == []


async def test_models_prompts_and_caching(master: MasterResume) -> None:
    llm = fake_llm(draft(master))

    await tailor(llm, master)

    [extract] = llm.calls_for(JobRequirements)
    assert extract.model == "fast"
    assert "Lumen Freight moves 2 million shipments" in extract.messages[0]["content"]

    [tailoring] = llm.calls_for(TailorDraft)
    assert tailoring.model == "smart"
    assert tailoring.cache_system
    assert tailoring.system == tailor_system(master)
    for fact_id in master.entries_by_id["cobalt"].bullets:
        assert f"{fact_id.id}: " in tailoring.system
    assert "Software Engineering Intern, Platform, Cobalt Labs" in tailoring.system
    assert "Kafka-based event pipeline" in tailoring.messages[0]["content"]
    assert JOB_DESCRIPTION not in tailoring.messages[0]["content"]

    [verify] = llm.calls_for(RewriteVerdicts)
    assert verify.model == "smart"
    assert sorted(judged(verify)) == sorted(REWRITES)


async def test_the_system_prompt_is_stable_for_caching(master: MasterResume) -> None:
    assert tailor_system(master) == tailor_system(master.model_copy(deep=True))


async def test_violations_are_fed_back_and_a_fixed_draft_is_accepted(
    master: MasterResume,
) -> None:
    inflated = (
        "Built a Go rate-limiting service backed by Redis that enforces per-tenant quotas "
        "across 40+ internal APIs, cutting noisy-neighbor incidents by 90%"
    )
    llm = fake_llm(draft(master, exp_cobalt_1=inflated), draft(master))

    result = await tailor(llm, master)

    assert result.attempts == 2
    assert result.violations == []
    assert texts(result)["exp.cobalt.1"] == REWRITES["exp.cobalt.1"]
    retry = llm.calls_for(TailorDraft)[1].messages[0]["content"]
    assert "exp.cobalt.1: new_number: numbers not in the fact: 90%" in retry
    assert inflated in retry
    first, second = (judged(call) for call in llm.calls_for(RewriteVerdicts))
    assert "exp.cobalt.1" not in first
    # Rewrites approved in the first round aren't paid for again.
    assert second == ["exp.cobalt.1"]


async def test_bullets_still_failing_after_two_retries_fall_back_to_the_fact(
    master: MasterResume,
) -> None:
    # Passes the deterministic checks; only the verifier can see "relies on" overstates it.
    overstated = (
        "Added OpenTelemetry tracing to the gateway request path and built the Grafana "
        "dashboards the on-call rotation relies on for triage"
    )
    drafts = [draft(master, exp_cobalt_3=overstated) for _ in range(3)]
    llm = fake_llm(*drafts, rejected=("exp.cobalt.3",))

    result = await tailor(llm, master)

    assert result.attempts == 3
    assert len(llm.calls_for(TailorDraft)) == 3
    assert result.reverted == ["exp.cobalt.3"]
    assert texts(result)["exp.cobalt.3"] == master.facts["exp.cobalt.3"].text
    assert "exp.cobalt.3" not in result.rewritten
    assert texts(result)["exp.cobalt.1"] == REWRITES["exp.cobalt.1"]
    assert [v.kind for v in result.violations] == [ViolationKind.UNSUPPORTED]
    assert find_violations(master, result.tailored) == []


async def test_untraceable_structure_is_dropped_after_the_retries(master: MasterResume) -> None:
    data = draft(master).model_dump()
    data["entries"][0]["bullets"].append(
        {"fact_id": "exp.meridian.3", "text": master.facts["exp.meridian.3"].text}
    )
    data["entries"][1]["bullets"].append(
        {"fact_id": "exp.meridian.2", "text": master.facts["exp.meridian.2"].text}
    )
    data["entries"].append(
        {"entry_id": "google", "relevance": 10, "bullets": [{"fact_id": "x", "text": "Led"}]}
    )
    data["extras"] += [
        {"fact_id": "extra.nope", "relevance": 9},
        {"fact_id": "exp.cobalt.4", "relevance": 9},
    ]
    data["skills"].append({"category": "Languages", "items": ["Haskell"]})
    bad = TailorDraft.model_validate(data)
    llm = fake_llm(bad, bad, bad)

    result = await tailor(llm, master)

    kinds = {v.kind for v in result.violations}
    assert kinds == {
        ViolationKind.FOREIGN_FACT,
        ViolationKind.DUPLICATE_FACT,
        ViolationKind.UNKNOWN_ENTRY,
        ViolationKind.UNKNOWN_FACT,
        ViolationKind.UNKNOWN_SKILL,
    }
    assert result.tailored.extras == ["extra.acm.1"]
    assert set(result.tailored.relevance) == {
        "cobalt",
        "meridian",
        "tinykv",
        "nsu-lab",
        "extra.acm.1",
    }
    assert [e.entry_id for e in result.tailored.entries] == [
        "cobalt",
        "meridian",
        "tinykv",
        "nsu-lab",
    ]
    assert result.tailored.source_fact_ids.count("exp.meridian.2") == 1
    assert "exp.meridian.3" not in result.tailored.source_fact_ids
    assert texts(result)["exp.meridian.2"] == REWRITES["exp.meridian.2"]
    # The copy that counts is the one under its own entry, and that one was judged.
    assert all("exp.meridian.2" in judged(c) for c in llm.calls_for(RewriteVerdicts)[:1])
    assert "Haskell" not in result.tailored.skills["Languages"]
    assert find_violations(master, result.tailored) == []


@pytest.mark.parametrize("stray_entry", [0, 1])
async def test_a_stray_copy_doesnt_spare_a_rewrite_from_the_verifier(
    master: MasterResume, stray_entry: int
) -> None:
    overstated = (
        "Cut patient search page load time from 4.1 s to 0.6 s by redesigning the slow "
        "PostgreSQL queries with composite indexes and query rewrites"
    )
    data = draft(master, exp_meridian_2=overstated).model_dump()
    # A copy under another entry, or a second one under its own: both used to skip judging.
    data["entries"][stray_entry]["bullets"].append(
        {"fact_id": "exp.meridian.2", "text": master.facts["exp.meridian.2"].text}
    )
    bad = TailorDraft.model_validate(data)
    llm = fake_llm(bad, bad, bad, rejected=("exp.meridian.2",))

    result = await tailor(llm, master)

    assert "exp.meridian.2" in judged(llm.calls_for(RewriteVerdicts)[0])
    assert "exp.meridian.2" in result.reverted
    assert texts(result)["exp.meridian.2"] == master.facts["exp.meridian.2"].text
    assert result.tailored.source_fact_ids.count("exp.meridian.2") == 1


async def test_a_missing_verdict_counts_as_unsupported(master: MasterResume) -> None:
    llm = FakeLLM()
    llm.add(JobRequirements, REQUIREMENTS)
    llm.add(TailorDraft, *(draft(master) for _ in range(3)))
    llm.add(RewriteVerdicts, *({"verdicts": []} for _ in range(3)))

    result = await tailor(llm, master)

    assert sorted(result.reverted) == sorted(REWRITES)
    assert result.rewritten == []


async def test_nothing_traceable_is_an_error(master: MasterResume) -> None:
    empty = TailorDraft.model_validate(
        {
            "entries": [
                {"entry_id": "google", "relevance": 1, "bullets": [{"fact_id": "x", "text": "y"}]}
            ],
            "extras": [],
            "skills": [],
        }
    )
    llm = fake_llm(empty, empty, empty)

    with pytest.raises(TailorError):
        await tailor(llm, master)


async def test_llm_errors_propagate(master: MasterResume) -> None:
    llm = FakeLLM({"JobRequirements": [LLMError("overloaded")]})

    with pytest.raises(LLMError, match="overloaded"):
        await tailor(llm, master)


async def test_blank_rewrites_fall_back_to_the_fact_text(master: MasterResume) -> None:
    llm = fake_llm(draft(master, exp_cobalt_1="   "))

    result = await tailor(llm, master)

    assert texts(result)["exp.cobalt.1"] == master.facts["exp.cobalt.1"].text


async def test_tailored_tex_puts_rewrites_under_the_masters_headers(
    master: MasterResume, template: Path
) -> None:
    result = await tailor(fake_llm(draft(master)), master)

    tex = render(master, result.tailored, template)

    assert "Rewrite" not in tex
    for fact_id in result.rewritten:
        assert REWRITES[fact_id].replace("%", "\\%") in tex
    # Ranked cobalt, meridian, tinykv, nsu-lab, but on the page in the master's order.
    headers = ["Cobalt Labs", "Meridian Health Systems", "Systems Lab", "TinyKV"]
    positions = [tex.index(header) for header in headers]
    assert positions == sorted(positions)
    assert "LedgerLite" not in tex
    assert "CourseQ" not in tex


async def test_relevance_and_extras_carry_through(master: MasterResume) -> None:
    result = await tailor(fake_llm(draft(master)), master)

    assert result.tailored.relevance == RELEVANCE | EXTRAS
    assert result.tailored.extras == list(EXTRAS)


def test_scores_are_clamped_and_unlisted_extras_are_left_off() -> None:
    master = full_master()
    data = {
        "entries": [
            {
                "entry_id": "acme",
                "relevance": 42,
                "bullets": [{"fact_id": "exp.acme.1", "text": ""}],
            },
            {
                "entry_id": "loom",
                "relevance": -3,
                "bullets": [{"fact_id": "proj.loom.0", "text": ""}],
            },
        ],
        "extras": [{"fact_id": "add.1", "relevance": 7}],
        "skills": [],
    }

    tailored = to_tailored(master, TailorDraft.model_validate(data), None)

    assert tailored.relevance == {"acme": 10, "loom": 0, "add.1": 7}
    assert tailored.extras == ["add.1"]
    assert tailored.shown_extras(master) == ["add.1"]


def test_the_prompt_lists_sections_and_extras() -> None:
    prompt = master_prompt(full_master())

    assert "## Course Projects\n[compiler] Toy Compiler" in prompt
    assert "## Extras\nLeadership\n  - lead.1: President, Chess Club" in prompt


def test_a_copy_that_only_lost_its_backticks_gets_them_back() -> None:
    master = small_master(
        projects=[
            {
                "id": "shell",
                "name": "Shell",
                "bullets": [{"id": "proj.shell.1", "text": "Spawned jobs with `posix_spawn`"}],
            }
        ]
    )
    data = {
        "entries": [
            {
                "entry_id": "shell",
                "relevance": 5,
                "bullets": [{"fact_id": "proj.shell.1", "text": "Spawned jobs with posix_spawn"}],
            }
        ],
        "extras": [],
        "skills": [],
    }

    tailored = to_tailored(master, TailorDraft.model_validate(data), None)

    assert tailored.bullets[0].text == "Spawned jobs with `posix_spawn`"


@pytest.mark.parametrize("level", ["lead", "principal", "manager", "director"])
def test_postings_above_senior_keep_their_level(level: str) -> None:
    requirements = REQUIREMENTS.model_dump() | {"seniority": level}

    assert JobRequirements.model_validate(requirements).seniority == level


async def test_a_resume_with_only_jobs_tailors_and_puts_experience_first(template: Path) -> None:
    master = load_master(EXPERIENCED / "master.yaml")
    llm = FakeLLM()
    llm.add(
        JobRequirements,
        JobRequirements(
            must_have=["requirements elicitation", "SQL", "UAT"],
            nice_to_have=["Power BI", "CBAP"],
            responsibilities=["Lead requirements for clinical systems"],
            seniority="lead",
            keywords=["business analyst", "stakeholder workshops"],
        ),
    )
    llm.add(
        TailorDraft,
        TailorDraft.model_validate(
            {
                "entries": [
                    {
                        "entry_id": job.id,
                        "relevance": 9 - i,
                        "bullets": [{"fact_id": f.id, "text": f.text} for f in job.bullets],
                    }
                    for i, job in enumerate(master.experience)
                ],
                "extras": [{"fact_id": "extra.cbap", "relevance": 8}],
                "skills": [{"category": c, "items": i} for c, i in master.skills.items()],
            }
        ),
    )

    result = await tailor(llm, master)
    tex = render(master, result.tailored, template)

    assert (result.attempts, result.violations) == (1, [])
    assert [e.entry_id for e in result.tailored.entries] == ["northfield", "calder", "pinecrest"]
    assert tex.index("\\section{Experience}") < tex.index("\\section{Education}")
