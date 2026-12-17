"""A fake web for the tests: a dict of URL -> response, served through httpx.MockTransport."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field

import httpx
import pytest

from rb_butler.frontier import Frontier


@dataclass
class Site:
    pages: dict[str, httpx.Response | list[httpx.Response]] = field(default_factory=dict)
    hits: list[str] = field(default_factory=list)
    agents: list[str] = field(default_factory=list)
    latency: float = 0.0
    active: Counter = field(default_factory=Counter)
    max_active: Counter = field(default_factory=Counter)

    def html(self, url: str, body: str, status: int = 200, **headers: str) -> None:
        self.pages[url] = httpx.Response(status, html=body, headers=headers)

    def text(self, url: str, body: str, status: int = 200, content_type: str = "text/plain") -> None:
        self.pages[url] = httpx.Response(status, text=body, headers={"content-type": content_type})

    def redirect(self, url: str, to: str, status: int = 301) -> None:
        self.pages[url] = httpx.Response(status, headers={"location": to})

    def sequence(self, url: str, *responses: httpx.Response) -> None:
        self.pages[url] = list(responses)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host
        self.hits.append(url)
        self.agents.append(request.headers.get("user-agent", ""))
        self.active[host] += 1
        self.max_active[host] = max(self.max_active[host], self.active[host])
        try:
            if self.latency:
                await asyncio.sleep(self.latency)
            page = self.pages.get(url)
            if isinstance(page, list):
                page = page.pop(0) if len(page) > 1 else page[0]
            if page is None:
                return httpx.Response(404, text="not found")
            # A fresh copy, since a stream can only be read once.
            return httpx.Response(page.status_code, headers=page.headers, content=page.content)
        finally:
            self.active[host] -= 1

    def count(self, url: str) -> int:
        return self.hits.count(url)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture(autouse=True)
def close_frontiers(monkeypatch):
    """Close every state database a test opens, so leaks show up as errors rather than noise."""
    opened: list[Frontier] = []
    original = Frontier.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(Frontier, "__init__", init)
    yield
    for frontier in opened:
        frontier.close()
