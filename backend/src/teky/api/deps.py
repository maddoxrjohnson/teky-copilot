from collections.abc import AsyncIterator
from typing import Annotated

import httpx
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.session import session_scope
from teky.llm.base import LLM
from teky.resume.models import MasterResume, load_master
from teky.worker.queue import JobQueue


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async for session in session_scope(request.app.state.sessionmaker):
        yield session


def get_sessionmaker(request: Request) -> async_sessionmaker[AsyncSession]:
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    return sessionmaker


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_queue(request: Request) -> JobQueue:
    queue: JobQueue = request.app.state.queue
    return queue


def get_llm(request: Request) -> LLM:
    llm: LLM = request.app.state.llm
    return llm


def get_http(request: Request) -> httpx.AsyncClient:
    http: httpx.AsyncClient = request.app.state.http
    return http


def get_master(settings: Annotated[Settings, Depends(get_settings)]) -> MasterResume:
    if not settings.resume_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no master resume; see resume/example.yaml")
    return load_master(settings.resume_path)


# "function" scope commits when the endpoint returns, before the response goes out. With the
# default the commit came after, so a client acting on the response could read the old rows.
SessionDep = Annotated[AsyncSession, Depends(get_session, scope="function")]
# For a route that must not hold a transaction open across a slow call, like the smart model.
SessionmakerDep = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
QueueDep = Annotated[JobQueue, Depends(get_queue)]
HttpDep = Annotated[httpx.AsyncClient, Depends(get_http)]
LLMDep = Annotated[LLM, Depends(get_llm)]
MasterDep = Annotated[MasterResume, Depends(get_master)]
