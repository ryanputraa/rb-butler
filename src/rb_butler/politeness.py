"""Per-host pacing: a limit on parallel requests to one host and a gap between them."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass


@dataclass
class _Host:
    semaphore: asyncio.Semaphore
    next_at: float = 0.0
    active: int = 0
    strikes: int = 0
    waiters: int = 0


class HostGate:
    """``async with gate.slot(host, delay):`` waits until this host may be hit again.

    Requests to one host start at least ``delay`` seconds apart and at most ``per_host`` run at
    once. ``back_off`` pushes the next request out, for a 429 or 503 with Retry-After.

    The crawler keys hosts by name without scheme or port, since ``http://`` and ``https://`` on
    one name are almost always one server. Any string works as a key.

    ``sleep`` may raise to abandon a wait (the crawler does when it is asked to stop); the slot is
    then given up without counting as a request.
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

    def _get(self, key: str) -> _Host:
        host = self._hosts.get(key)
        if host is None:
            host = self._hosts[key] = _Host(asyncio.Semaphore(self.per_host))
        return host

    def busy(self) -> set[str]:
        """Hosts that can't take another request right now, so a scheduler can pick others."""
        now = self.clock()
        return {k for k, h in self._hosts.items() if h.active + h.waiters >= self.per_host or h.next_at > now}

    def ready_at(self, key: str) -> float:
        host = self._hosts.get(key)
        return host.next_at if host else 0.0

    @asynccontextmanager
    async def slot(self, key: str, delay: float) -> AsyncIterator[None]:
        host = self._get(key)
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

    def back_off(self, key: str, seconds: float) -> None:
        host = self._get(key)
        host.strikes += 1
        host.next_at = max(host.next_at, self.clock() + seconds)

    def strikes(self, key: str) -> int:
        host = self._hosts.get(key)
        return host.strikes if host else 0

    def forgive(self, key: str) -> None:
        host = self._hosts.get(key)
        if host:
            host.strikes = 0
