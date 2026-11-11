import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

from teky.apply.adapters.base import StepError


class _Ticks:
    def __init__(self, seconds: float, every: float, wait_first: bool) -> None:
        self._loop = asyncio.get_running_loop()
        self._deadline = self._loop.time() + seconds
        self._every = every
        self._wait_first = wait_first
        self._started = False

    def __aiter__(self) -> "_Ticks":
        return self

    async def __anext__(self) -> None:
        if self._started and not self._wait_first:
            await asyncio.sleep(self._every)
        self._started = True
        if self._loop.time() >= self._deadline:
            raise StopAsyncIteration
        if self._wait_first:
            await asyncio.sleep(self._every)


def until(seconds: float, every: float = 0.25, *, wait_first: bool = False) -> AsyncIterator[None]:
    """`async for _ in until(30)` looks again every `every` seconds until the time is up, which
    is counted from this call. `wait_first` puts the pause before each look, not after it."""
    return _Ticks(seconds, every, wait_first)


async def appears(target: Locator, timeout_ms: float) -> bool:
    """Whether the first of `target` shows up in time."""
    try:
        await target.first.wait_for(timeout=timeout_ms)
    except PlaywrightError:
        return False
    return True


async def moved_on(
    page: Page,
    moved: Callable[[], Awaitable[bool]],
    errors: Callable[[], Awaitable[list[str]]],
    *,
    timeout_ms: float,
    settle_ms: float,
    kept: str,
    stuck: str,
) -> None:
    """After Next is clicked: returns once `moved` says the next page is up. Raises StepError
    with the page's own complaints after `kept`, or `stuck` if nothing happens in time."""
    async for _ in until(timeout_ms / 1000, wait_first=True):
        with contextlib.suppress(PlaywrightError):
            if await moved():
                with contextlib.suppress(PlaywrightError):
                    await page.wait_for_load_state("networkidle", timeout=settle_ms)
                return
            if found := await errors():
                raise StepError(f"{kept}: {'; '.join(found)}"[:500])
    raise StepError(stuck)
