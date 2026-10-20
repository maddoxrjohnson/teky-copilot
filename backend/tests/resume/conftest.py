from pathlib import Path

import pytest

from teky.config import REPO_ROOT
from teky.resume.models import MasterResume, load_master
from tests.resume.canned import MASTER

TEMPLATE = REPO_ROOT / "resume" / "templates" / "default.tex.j2"
JAKE_TEMPLATE = TEMPLATE.with_name("jake.tex.j2")


@pytest.fixture(scope="session")
def master() -> MasterResume:
    return load_master(MASTER)


@pytest.fixture(scope="session")
def template() -> Path:
    return TEMPLATE
