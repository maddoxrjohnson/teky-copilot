import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Company
from teky.services.jobs import upsert_company

pytestmark = pytest.mark.db


# The second run always follows the first, so it sees whatever the first one leaked.
@pytest.mark.parametrize("run", [1, 2])
async def test_commits_inside_a_test_are_rolled_back_after_it(db: AsyncSession, run: int) -> None:
    assert await db.scalar(select(func.count()).select_from(Company)) == 0
    await upsert_company(db, f"Leaky Co {run}")
    await db.commit()
    assert await db.scalar(select(func.count()).select_from(Company)) == 1
