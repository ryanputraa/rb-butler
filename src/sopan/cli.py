"""``sopan crawl``, ``sopan robots`` and ``sopan sitemap``."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections.abc import Sequence
from typing import Any, TextIO

import httpx

from . import __version__
from .crawler import DEFAULT_USER_AGENT, Crawler, Page
from .robots import RobotsCache
from .sitemap import SitemapError, parse_sitemap
from .urls import normalize, origin, path_and_query


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sopan", description="A polite web crawler.")
    p.add_argument("--version", action="version", version=f"sopan {__version__}")
    p.add_argument("-v", "--verbose", action="store_true", help="log every request")
    sub = p.add_subparsers(dest="command", required=True)

    crawl = sub.add_parser("crawl", help="crawl from seed URLs and write one JSON line per page")
    crawl.add_argument("seeds", nargs="+", metavar="URL")
    crawl.add_argument("-o", "--out", help="write pages here instead of stdout (JSON lines)")
    crawl.add_argument("--state", help="SQLite file for the queue; run again with it to resume")
    crawl.add_argument("--max-pages", type=int, default=100, help="stop after this many requests (default 100)")
    crawl.add_argument("--max-depth", type=int, default=None, help="links away from the seeds (default no limit)")
    crawl.add_argument("--domain", action="append", default=[], help="allowed domain (default: the seeds' hosts)")
    crawl.add_argument("--include", action="append", default=[], metavar="REGEX", help="only URLs matching this")
    crawl.add_argument("--exclude", action="append", default=[], metavar="REGEX", help="skip URLs matching this")
    crawl.add_argument("--delay", type=float, default=1.0, help="seconds between requests to one host (default 1)")
    crawl.add_argument("--concurrency", type=int, default=4, help="requests in flight across hosts (default 4)")
    crawl.add_argument("--timeout", type=float, default=20.0)
    crawl.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    crawl.add_argument("--text", action="store_true", help="include the visible page text in each line")

    robots = sub.add_parser("robots", help="check whether robots.txt lets a crawler fetch URLs")
    robots.add_argument("urls", nargs="+", metavar="URL")
    robots.add_argument("--user-agent", default=DEFAULT_USER_AGENT)

    sitemap = sub.add_parser("sitemap", help="list the URLs in a sitemap, following sitemap indexes")
    sitemap.add_argument("url", help="a sitemap URL, or a site whose robots.txt names its sitemaps")
    sitemap.add_argument("--limit", type=int, default=1000, help="stop after this many URLs (default 1000)")
    sitemap.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    return p


def page_record(page: Page, with_text: bool = False) -> dict[str, Any]:
    record: dict[str, Any] = {
        "url": page.url,
        "status": page.status,
        "depth": page.depth,
        "content_type": page.content_type,
        "bytes": len(page.content),
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if page.status in (301, 302, 303, 307, 308):
        record["location"] = page.headers.get("location")
    if page.is_html and page.status < 300:
        doc = page.html
        record.update(
            title=doc.title,
            description=doc.description,
            canonical=doc.canonical,
            lang=doc.lang,
            links=len(doc.links),
            noindex=doc.noindex,
        )
        if with_text:
            record["text"] = doc.text
    if page.truncated:
        record["truncated"] = True
    return record


async def _crawl(args: argparse.Namespace, out: TextIO, err: TextIO, transport: httpx.AsyncBaseTransport | None) -> int:
    crawler = Crawler(
        user_agent=args.user_agent,
        allowed_domains=args.domain or None,
        include=args.include,
        exclude=args.exclude,
        max_depth=args.max_depth,
        max_pages=args.max_pages,
        concurrency=args.concurrency,
        delay=args.delay,
        timeout=args.timeout,
        state=args.state,
        transport=transport,
    )
    sink = open(args.out, "a", encoding="utf-8") if args.out else out  # noqa: SIM115
    try:

        @crawler.on_page
        def write(page: Page) -> None:
            sink.write(json.dumps(page_record(page, args.text), ensure_ascii=False) + "\n")
            sink.flush()

        stats = await crawler.run(args.seeds)
    finally:
        if sink is not out:
            sink.close()
    left = crawler.frontier.stats()
    summary = stats.as_dict() | {"queue": left}
    err.write(json.dumps(summary) + "\n")
    if left["pending"] and args.state:
        err.write(f"{left['pending']} URLs still queued; run the same command again to continue.\n")
    return 0


async def _robots(args: argparse.Namespace, out: TextIO, transport: httpx.AsyncBaseTransport | None) -> int:
    blocked = 0
    async with httpx.AsyncClient(transport=transport, timeout=20) as client:
        cache = RobotsCache(client, args.user_agent)
        for raw in args.urls:
            url = normalize(raw)
            if url is None:
                out.write(f"{raw}\tnot an http(s) URL\n")
                blocked += 1
                continue
            robots = await cache.get(origin(url))
            ok = robots.can_fetch(args.user_agent, path_and_query(url))
            delay = robots.crawl_delay(args.user_agent)
            note = f"\tcrawl-delay {delay:g}s" if delay is not None else ""
            out.write(f"{url}\t{'allowed' if ok else 'disallowed'}{note}\n")
            blocked += not ok
    return 0 if blocked == 0 else 3


async def _sitemap(
    args: argparse.Namespace, out: TextIO, err: TextIO, transport: httpx.AsyncBaseTransport | None
) -> int:
    start = normalize(args.url)
    if start is None:
        err.write("sopan: not an http(s) URL\n")
        return 1
    headers = {"User-Agent": args.user_agent}
    async with httpx.AsyncClient(transport=transport, timeout=30, headers=headers, follow_redirects=True) as client:
        robots = await RobotsCache(client, args.user_agent).get(origin(start))
        queue = [start]
        if path_and_query(start) == "/":
            queue = robots.sitemaps or [origin(start) + "/sitemap.xml"]
        seen: set[str] = set()
        count = 0
        while queue and count < args.limit:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            if not robots.can_fetch(args.user_agent, path_and_query(url)):
                err.write(f"{url}: disallowed by robots.txt\n")
                continue
            response = await client.get(url)
            if response.status_code != 200:
                err.write(f"{url}: HTTP {response.status_code}\n")
                continue
            try:
                parsed = parse_sitemap(response.content)
            except SitemapError as e:
                err.write(f"{url}: {e}\n")
                continue
            queue.extend(child.loc for child in parsed.sitemaps)
            for entry in parsed.urls:
                if count >= args.limit:
                    break
                out.write(entry.loc + (f"\t{entry.lastmod}" if entry.lastmod else "") + "\n")
                count += 1
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(message)s", stream=err)
    if args.verbose:
        logging.getLogger("httpx").setLevel(logging.INFO)
    else:
        logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        if args.command == "crawl":
            return asyncio.run(_crawl(args, out, err, transport))
        if args.command == "robots":
            return asyncio.run(_robots(args, out, transport))
        return asyncio.run(_sitemap(args, out, err, transport))
    except ValueError as e:
        err.write(f"sopan: {e}\n")
        return 1
    except KeyboardInterrupt:
        err.write("stopped; anything in progress goes back in the queue next run\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())
