from teky.config import Settings
from teky.llm.base import LLM
from teky.llm.claude import AnthropicLLM
from teky.llm.demo import DemoLLM


def create_llm(settings: Settings) -> LLM:
    return DemoLLM() if settings.demo else AnthropicLLM(settings)
