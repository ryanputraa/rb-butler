"""Per-host pacing: a limit on parallel requests to one origin and a gap between them."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field


@dataclass
class _Host:
    semaphore: asyncio.Semaphore
    next_at: float = 0.0
    active: int = 0
    strikes: int = 0
    waiters: int = field(default=0)


class HostGate:
    """``async with gate.slot(origin, delay):`` waits until this origin may be hit again.

    Requests to one origin start at least ``delay`` seconds apart and at most ``per_host`` run at
    once. ``back_off`` pushes the next request out, for a 429 or 503 with Retry-After.
    """

    def __init__(
        self,
        *,
        per_host: int = 1,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if per_host < 1:
            raise ValueError("per_host must be at least 1")
        self.per_host = per_host
        self.clock = clock
        self.sleep = sleep
        self._hosts: dict[str, _Host] = {}

    def _host(self, origin: str) -> _Host:
        host = self._hosts.get(origin)
        if host is None:
            host = self._hosts[origin] = _Host(asyncio.Semaphore(self.per_host))
        return host

    def busy(self) -> set[str]:
        """Origins that can't take another request right now, so a scheduler can pick others."""
        now = self.clock()
        return {o for o, h in self._hosts.items() if h.active + h.waiters >= self.per_host or h.next_at > now}

    def ready_at(self, origin: str) -> float:
        host = self._hosts.get(origin)
        return host.next_at if host else 0.0

    @asynccontextmanager
    async def slot(self, origin: str, delay: float) -> AsyncIterator[None]:
        host = self._host(origin)
        host.waiters += 1
        try:
            await host.semaphore.acquire()
        finally:
            host.waiters -= 1
        try:
            while (wait := host.next_at - self.clock()) > 0:
                await self.sleep(wait)
            host.next_at = self.clock() + delay
            host.active += 1
            try:
                yield
            finally:
                host.active -= 1
                # Measure the gap from the end too, so a slow server gets breathing room.
                host.next_at = max(host.next_at, self.clock() + delay * 0.5)
        finally:
            host.semaphore.release()

    def back_off(self, origin: str, seconds: float) -> None:
        host = self._host(origin)
        host.strikes += 1
        host.next_at = max(host.next_at, self.clock() + seconds)

    def strikes(self, origin: str) -> int:
        host = self._hosts.get(origin)
        return host.strikes if host else 0

    def forgive(self, origin: str) -> None:
        host = self._hosts.get(origin)
        if host:
            host.strikes = 0
