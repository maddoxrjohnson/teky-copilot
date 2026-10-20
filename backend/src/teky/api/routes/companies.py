from fastapi import APIRouter
from sqlalchemy import select

from teky.api.deps import SessionDep
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.companies import CompanyOut
from teky.db.models import Company

router = APIRouter(prefix="/companies", tags=["companies"])


@router.get("")
async def list_companies(
    session: SessionDep, limit: Limit = 50, offset: Offset = 0
) -> Page[CompanyOut]:
    stmt = select(Company).order_by(Company.normalized_name)
    return await paginate(session, stmt, CompanyOut, limit, offset)
