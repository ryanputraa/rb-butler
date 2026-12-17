"""sitemap.xml and sitemap index files (plain or gzipped), plain-text sitemaps, and a polite
reader that follows sitemap indexes."""

from __future__ import annotations

import gzip
import io
import re
import xml.etree.ElementTree as ET
from collections.abc import AsyncGenerator, Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx

from .crawler import MAX_WAIT
from .politeness import HostGate
from .robots import RobotsCache
from .urls import host_of, normalize, origin, path_and_query

#: The sitemaps.org limit for one file, uncompressed.
MAX_SITEMAP_BYTES = 50 * 1024 * 1024
#: How deep sitemap indexes may nest. sitemaps.org allows none; some sites nest one level anyway.
MAX_SITEMAP_DEPTH = 3
_DTD = re.compile(rb"<!(DOCTYPE|ENTITY)", re.I)


@dataclass(frozen=True)
class SitemapEntry:
    loc: str
    lastmod: str | None = None
    priority: float | None = None


@dataclass(frozen=True)
class Sitemap:
    urls: list[SitemapEntry]
    sitemaps: list[SitemapEntry]  # children, when this is a sitemap index


class SitemapError(ValueError):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_sitemap(data: bytes) -> Sitemap:
    """Parse a ``<urlset>``, a ``<sitemapindex>`` or a plain-text sitemap (one URL per line).

    Gzipped data is recognised by its magic number. Raises :class:`SitemapError`.
    """
    if data[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
                data = f.read(MAX_SITEMAP_BYTES + 1)
        except (OSError, EOFError) as e:
            raise SitemapError(f"bad gzip: {e}") from e
    if len(data) > MAX_SITEMAP_BYTES:
        raise SitemapError("sitemap is larger than 50 MB")
    head = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    if head[:1] != b"<":
        return _parse_text(head)
    if _DTD.search(data):
        raise SitemapError("sitemaps don't use DTDs; refusing to expand entities")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise SitemapError(f"not XML: {e}") from e

    urls: list[SitemapEntry] = []
    children: list[SitemapEntry] = []
    kind = _local(root.tag)
    if kind not in ("urlset", "sitemapindex"):
        raise SitemapError(f"unexpected root element <{kind}>")
    for item in root:
        name = _local(item.tag)
        fields = {_local(child.tag): (child.text or "").strip() for child in item}
        loc = fields.get("loc")
        if not loc:
            continue
        priority = None
        if fields.get("priority"):
            try:
                priority = float(fields["priority"])
            except ValueError:
                priority = None
        entry = SitemapEntry(loc, fields.get("lastmod") or None, priority)
        if name == "url":
            urls.append(entry)
        elif name == "sitemap":
            children.append(entry)
    return Sitemap(urls, children)


def _parse_text(data: bytes) -> Sitemap:
    text = data.decode("utf-8", errors="replace")
    lines = (line.strip() for line in text.splitlines())
    urls = [SitemapEntry(line) for line in lines if line.startswith(("http://", "https://"))]
    if not urls and text.strip():
        raise SitemapError("neither XML nor a list of URLs")
    return Sitemap(urls, [])


async def read_sitemaps(
    client: httpx.AsyncClient,
    urls: Iterable[str],
    *,
    user_agent: str,
    delay: float = 1.0,
    robots: RobotsCache | None = None,
    gate: HostGate | None = None,
    on_error: Callable[[str, str], object] | None = None,
) -> AsyncGenerator[SitemapEntry, None]:
    """Fetch sitemaps and yield their URL entries, following sitemap indexes.

    Each file is checked against its own site's robots.txt and requests to a host are spaced by
    ``delay`` seconds (or a longer Crawl-delay). Files that fail are reported to
    ``on_error(url, message)`` and skipped. The client should not follow redirects itself:
    redirects are followed here, five at most, each checked against robots.txt.
    """
    robots = robots or RobotsCache(client, user_agent)
    gate = gate or HostGate()
    queue: list[tuple[str, int]] = []
    for url in urls:
        normal = normalize(url, strip_tracking=False)
        if normal is None:
            _report(on_error, url, "not an http(s) URL")
        else:
            queue.append((normal, 0))
    seen: set[str] = set()
    while queue:
        url, depth = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        data = await _fetch(client, url, user_agent, delay, robots, gate, on_error)
        if data is None:
            continue
        try:
            parsed = parse_sitemap(data)
        except SitemapError as e:
            _report(on_error, url, str(e))
            continue
        for entry in parsed.urls:
            yield entry
        if parsed.sitemaps and depth >= MAX_SITEMAP_DEPTH:
            _report(on_error, url, f"sitemap indexes nested more than {MAX_SITEMAP_DEPTH} deep; not following")
            continue
        for child in parsed.sitemaps:
            target = normalize(child.loc, url, strip_tracking=False)
            if target is None:
                _report(on_error, child.loc, "not an http(s) URL")
            else:
                queue.append((target, depth + 1))


async def _fetch(
    client: httpx.AsyncClient,
    url: str,
    user_agent: str,
    delay: float,
    robots: RobotsCache,
    gate: HostGate,
    on_error: Callable[[str, str], object] | None,
) -> bytes | None:
    start = url
    for _ in range(6):
        rules = await robots.get(origin(url))
        if not rules.can_fetch(user_agent, path_and_query(url)):
            _report(on_error, start, rules.reason or "disallowed by robots.txt")
            return None
        crawl_delay = min(rules.crawl_delay(user_agent) or 0.0, MAX_WAIT)  # as the crawler caps it
        try:
            async with (
                gate.slot(host_of(url), max(delay, crawl_delay)),
                client.stream("GET", url, headers={"User-Agent": user_agent}, follow_redirects=False) as response,
            ):
                location = response.headers.get("location")
                if response.status_code in (301, 302, 303, 307, 308) and location:
                    target = normalize(urljoin(url, location), strip_tracking=False)
                    if target is None:
                        _report(on_error, start, f"redirect to {location}")
                        return None
                    url = target
                    continue
                if response.status_code != 200:
                    _report(on_error, start, f"HTTP {response.status_code}")
                    return None
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_SITEMAP_BYTES:
                        _report(on_error, start, "larger than 50 MB")
                        return None
                return bytes(body)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            # httpx raises InvalidURL for a redirect to something like "mailto:", even unfollowed.
            _report(on_error, start, f"{type(e).__name__}: {e}".rstrip(": "))
            return None
    _report(on_error, start, "too many redirects")
    return None


def _report(on_error: Callable[[str, str], object] | None, url: str, message: str) -> None:
    if on_error is not None:
        on_error(url, message)
