from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.resume.models import MasterResume, load_master
from tests.resume.canned import FIXTURES, MASTER
from tests.services.form_fakes import FakeBrowser, Harness


@pytest.fixture
def harness(db: AsyncSession, settings: Settings, tmp_path: Path, master: MasterResume) -> Harness:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    isolated = settings.model_copy(
        update={"artifacts_dir": tmp_path / "artifacts", "profile_path": FIXTURES / "profile.yaml"}
    )
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.7 fake")
    return Harness(db, sessions, isolated, FakeBrowser(tmp_path / "shots"), resume, master)


@pytest.fixture(scope="module")
def master() -> MasterResume:
    return load_master(MASTER)
