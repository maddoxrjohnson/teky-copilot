import json
import re
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel

from teky.llm.base import LLMUnavailable, Message
from teky.network.drafting import JOB_SOURCE, RECIPIENT_SOURCE


class DemoLLM:
    """Stands in for Claude in demo mode, so a visitor needs no API key and nothing leaves the
    machine. Only the calls the dashboard can trigger get an answer; the rest act like a model
    that is down, which every caller already handles."""

    async def structured[T: BaseModel](
        self,
        *,
        system: str,
        messages: Sequence[Message],
        schema: type[T],
        model: str,
        cache_system: bool = False,
    ) -> T:
        request = messages[-1]["content"] if messages else ""
        if schema.__name__ == "Writing":
            return schema.model_validate(_outreach(request))
        if schema.__name__ == "DraftAnswers":
            # Every question left for the person, which is what the copilot shows best anyway.
            return schema.model_validate({"answers": []})
        raise LLMUnavailable("demo mode has no model; this would call Claude")


def _block(request: str, source: str) -> Any:
    found = re.search(f'<untrusted source="{source}">\n(.*?)\n</untrusted>', request, re.DOTALL)
    return json.loads(found.group(1)) if found else {}


def _outreach(request: str) -> dict[str, Any]:
    try:
        recipient, job = _block(request, RECIPIENT_SOURCE), _block(request, JOB_SOURCE)
        first_name = str(recipient["name"]).split()[0]
        role, company = str(job["title"]), str(job["company"])
    except (ValueError, KeyError, TypeError, IndexError):
        first_name, role, company = "there", "the open role", "your team"
    body = (
        f"Hi {first_name}, I just applied for {role} at {company} and would love to hear what "
        "the team is working on. Thanks for your time!"
    )
    return {"subject": f"{role} application", "body": body, "fact_ids": []}
