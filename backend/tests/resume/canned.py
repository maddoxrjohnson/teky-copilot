import json
from collections.abc import Callable
from pathlib import Path

from teky.llm.fake import FakeLLM, LLMCall
from teky.resume.models import MasterResume
from teky.resume.tailor import JobRequirements, TailorDraft
from teky.resume.verify import RewriteVerdicts

FIXTURES = Path(__file__).parents[1] / "fixtures"
MASTER = FIXTURES / "master.yaml"
# A second made-up person, years into a career in another field.
EXPERIENCED = FIXTURES / "experienced"
JOB_DESCRIPTION = (FIXTURES / "platform_engineer_job.txt").read_text()
JOB_TITLE = "Backend Engineer, Platform (New Grad)"
COMPANY = "Lumen Freight"

REQUIREMENTS = JobRequirements(
    must_have=["Go", "Python", "distributed systems", "SQL", "PostgreSQL", "Docker", "Kubernetes"],
    nice_to_have=["OpenTelemetry", "Grafana", "Prometheus", "Redis", "k6"],
    responsibilities=[
        "Build and operate backend services in Go",
        "Extend the Kafka-based event pipeline",
        "Improve reliability and observability",
        "Tune PostgreSQL schemas and queries",
        "Ship through Kubernetes, Helm and CI",
    ],
    seniority="new_grad",
    keywords=["Go", "Kafka", "event pipeline", "observability", "PostgreSQL", "Kubernetes"],
)

# The canned tailoring of the fixture master for the platform job: entries and bullets by rank.
LAYOUT = {
    "cobalt": ["exp.cobalt.1", "exp.cobalt.2", "exp.cobalt.5", "exp.cobalt.3"],
    "meridian": ["exp.meridian.2", "exp.meridian.1", "exp.meridian.4"],
    "tinykv": ["proj.tinykv.2", "proj.tinykv.1"],
    "nsu-lab": ["exp.nsulab.1"],
}
REWRITES = {
    "exp.cobalt.1": (
        "Built a Go rate-limiting service backed by Redis that enforces per-tenant quotas "
        "across 40+ internal APIs, cutting noisy-neighbor incidents by 70%"
    ),
    "exp.cobalt.2": (
        "Replaced a nightly cron reconciliation job with an event-driven Kafka consumer, "
        "cutting billing data staleness from 24 hours to under 2 minutes"
    ),
    "exp.cobalt.3": (
        "Improved observability by adding OpenTelemetry tracing to the gateway request path "
        "and building Grafana dashboards the on-call rotation uses for triage"
    ),
    "exp.meridian.2": (
        "Cut patient search page load time from 4.1 s to 0.6 s by tuning slow PostgreSQL "
        "queries with composite indexes and query rewrites"
    ),
}
RELEVANCE = {"cobalt": 10, "meridian": 8, "tinykv": 7, "nsu-lab": 4}
EXTRAS = {"extra.acm.1": 3}
SKILLS = {
    "Languages": ["Go", "Python", "SQL", "Rust"],
    "Infrastructure": ["Kafka", "PostgreSQL", "Redis", "Kubernetes", "Docker", "Helm"],
    "Tools": ["OpenTelemetry", "Grafana", "k6", "Git", "Linux"],
}


def draft(master: MasterResume, **texts: str | None) -> TailorDraft:
    """Keyword arguments set a bullet's text by fact id (underscores for dots); None drops it."""
    chosen = REWRITES | {key.replace("_", "."): text for key, text in texts.items()}
    return TailorDraft.model_validate(
        {
            "entries": [
                {
                    "entry_id": entry_id,
                    "relevance": RELEVANCE[entry_id],
                    "bullets": [
                        {"fact_id": fact_id, "text": text}
                        for fact_id in fact_ids
                        if (text := chosen.get(fact_id, master.facts[fact_id].text)) is not None
                    ],
                }
                for entry_id, fact_ids in LAYOUT.items()
            ],
            "extras": [{"fact_id": f, "relevance": score} for f, score in EXTRAS.items()],
            "skills": [{"category": c, "items": items} for c, items in SKILLS.items()],
        }
    )


def judged(call: LLMCall) -> list[str]:
    return [item["fact_id"] for item in json.loads(call.messages[0]["content"])]


def verdicts(*rejected: str) -> Callable[[LLMCall], RewriteVerdicts]:
    def reply(call: LLMCall) -> RewriteVerdicts:
        return RewriteVerdicts.model_validate(
            {
                "verdicts": [
                    {
                        "fact_id": fact_id,
                        "supported": fact_id not in rejected,
                        "problem": "ownership" if fact_id in rejected else "none",
                        "explanation": "compared with the source fact",
                    }
                    for fact_id in judged(call)
                ]
            }
        )

    return reply


def fake_llm(*drafts: TailorDraft, rejected: tuple[str, ...] = ()) -> FakeLLM:
    llm = FakeLLM()
    llm.add(JobRequirements, REQUIREMENTS)
    llm.add(TailorDraft, *drafts)
    llm.add(RewriteVerdicts, *(verdicts(*rejected) for _ in drafts))
    return llm
