import json
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).parents[1] / "fixtures/ats"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def icims_page(name: str) -> str:
    return (FIXTURES / "icims" / name).read_text()


def sf_page(name: str) -> str:
    return (FIXTURES / "successfactors" / name).read_text()


def taleo_page(name: str) -> str:
    return (FIXTURES / "taleo" / name).read_text()


def oracle_page(name: str) -> str:
    return (FIXTURES / "oracle" / name).read_text()
