"""``butler crawl``, ``butler robots``, ``butler sitemap`` and ``butler export``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import re
import signal
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, TextIO

import httpx

from ._version import __version__
from .crawler import DEFAULT_USER_AGENT, HTML_TYPES, REDIRECTS, Crawler, Page
from .frontier import STATES, Frontier
from .robots import RobotsCache
from .sitemap import read_sitemaps
from .urls import normalize, origin, path_and_query

EXIT_DISALLOWED = 3
EXIT_INTERRUPTED = 130


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="butler", description="A polite web crawler.")
    p.add_argument("--version", action="version", version=f"butler {__version__}")
    p.add_argument("-v", "--verbose", action="store_true", help="log every request")
    sub = p.add_subparsers(dest="command", required=True)

    crawl = sub.add_parser("crawl", help="crawl from seed URLs and write one JSON line per response")
    crawl.add_argument("seeds", nargs="+", metavar="URL")
    crawl.add_argument("-o", "--out", help="append JSON lines to this file instead of writing to stdout")
    crawl.add_argument("--state", help="SQLite file for the queue; run again with it to resume")
    crawl.add_argument("--max-pages", type=int, default=100, help="requests to make in this run (default 100)")
    crawl.add_argument("--max-depth", type=int, default=None, help="links away from the seeds (default no limit)")
    crawl.add_argument("--domain", action="append", default=[], help="allowed domain (default: the seeds' hosts)")
    crawl.add_argument("--include", action="append", default=[], metavar="REGEX", help="only URLs matching this")
    crawl.add_argument("--exclude", action="append", default=[], metavar="REGEX", help="skip URLs matching this")
    crawl.add_argument(
        "--content-type",
        action="append",
        metavar="TYPE",
        help="download bodies of this type, e.g. 'application/pdf' or 'text/*' (default: HTML only; '*/*' for all)",
    )
    crawl.add_argument("--delay", type=float, default=1.0, help="seconds between requests to one host (default 1)")
    crawl.add_argument("--concurrency", type=int, default=4, help="requests in flight across hosts (default 4)")
    crawl.add_argument("--timeout", type=float, default=30.0, help="seconds for a whole response (default 30)")
    crawl.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="name your crawler and a contact URL")
    crawl.add_argument("--text", action="store_true", help="include the visible page text in each line")
    crawl.add_argument("-q", "--quiet", action="store_true", help="don't print the settings line at the start")

    robots = sub.add_parser("robots", help="check whether robots.txt lets a crawler fetch URLs")
    robots.add_argument("urls", nargs="+", metavar="URL")
    robots.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    robots.add_argument("--why", action="store_true", help="show the rule (and its line) that decided each URL")

    sitemap = sub.add_parser("sitemap", help="list the URLs in a sitemap, following sitemap indexes")
    sitemap.add_argument("url", help="a sitemap URL, or a site whose robots.txt names its sitemaps")
    sitemap.add_argument("--limit", type=int, default=1000, help="stop after this many URLs (default 1000)")
    sitemap.add_argument("--delay", type=float, default=1.0, help="seconds between requests to one host (default 1)")
    sitemap.add_argument("--user-agent", default=DEFAULT_USER_AGENT)

    export = sub.add_parser("export", help="write the URLs in a state file as JSON lines")
    export.add_argument("state", help="a state file from crawl --state")
    export.add_argument("--only", choices=STATES, help="only URLs in this state")
    return p


def page_record(page: Page, with_text: bool = False) -> dict[str, Any]:
    """The JSON line ``butler crawl`` writes for a response."""
    record: dict[str, Any] = {
        "url": page.url,
        "status": page.status,
        "depth": page.depth,
        "content_type": page.content_type,
        "bytes": len(page.content),
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if page.status in REDIRECTS:
        record["location"] = page.headers.get("location")
    if page.discarded:
        record["downloaded"] = False
    if page.is_html and 200 <= page.status < 300 and not page.discarded:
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


def _settings(crawler: Crawler, args: argparse.Namespace) -> str:
    per_host = crawler.gate.per_host
    lines = [
        f"butler {__version__}: crawling as {crawler.user_agent!r}",
        "  robots.txt is obeyed, with its Crawl-delay; 429 and 503 back off by Retry-After",
        f"  {per_host} request{'s' if per_host > 1 else ''} at a time per host, {crawler.delay:g}s apart",
        f"  at most {args.max_pages} requests this run"
        + (f", {args.max_depth} links deep" if args.max_depth is not None else "")
        + (f"; queue kept in {args.state}" if args.state else ""),
    ]
    if crawler.user_agent == DEFAULT_USER_AGENT:
        lines.append("  tip: pass --user-agent with your crawler's name and a contact URL")
    return "\n".join(lines) + "\n"


@contextlib.contextmanager
def _graceful(crawler: Crawler, err: TextIO) -> Iterator[list[bool]]:
    """First Ctrl-C (or SIGTERM) stops after the requests in flight; a second one stops at once."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    interrupted = [False]

    def handle() -> None:
        if interrupted[0]:
            if task is not None:
                task.cancel()
            return
        interrupted[0] = True
        err.write("stopping after the requests in flight (press Ctrl-C again to stop now)\n")
        crawler.stop()

    installed = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, handle)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):  # Windows, or not the main thread
            pass
    try:
        yield interrupted
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


async def _crawl(args: argparse.Namespace, out: TextIO, err: TextIO, transport: httpx.AsyncBaseTransport | None) -> int:
    types = args.content_type or list(HTML_TYPES)
    crawler = Crawler(
        user_agent=args.user_agent,
        allowed_domains=args.domain or None,
        include=args.include,
        exclude=args.exclude,
        max_depth=args.max_depth,
        max_pages=args.max_pages,
        content_types=None if "*/*" in types else types,
        concurrency=args.concurrency,
        delay=args.delay,
        timeout=args.timeout,
        state=args.state,
        transport=transport,
    )
    with crawler:
        if not args.quiet:
            err.write(_settings(crawler, args))
        # A local file opened once per run; blocking the loop for it is harmless.
        sink = open(args.out, "a", encoding="utf-8") if args.out else out  # noqa: SIM115, ASYNC230
        try:

            @crawler.on_page
            def write(page: Page) -> None:
                sink.write(json.dumps(page_record(page, args.text), ensure_ascii=False) + "\n")
                sink.flush()

            with _graceful(crawler, err) as interrupted:
                stats = await crawler.run(args.seeds)
        finally:
            if sink is not out:
                sink.close()
        left = crawler.frontier.stats()
    err.write(json.dumps(stats.as_dict() | {"queue": left}) + "\n")
    if left["pending"] and args.state:
        err.write(f"{left['pending']} URLs still queued; run the same command again to continue.\n")
    return EXIT_INTERRUPTED if interrupted[0] else 0


async def _robots(args: argparse.Namespace, out: TextIO, transport: httpx.AsyncBaseTransport | None) -> int:
    code = 0
    async with httpx.AsyncClient(transport=transport, timeout=20) as client:
        cache = RobotsCache(client, args.user_agent)
        for raw in args.urls:
            url = normalize(raw)
            if url is None:
                out.write(f"{raw}\tnot an http(s) URL\n")
                code = code or 1
                continue
            robots = await cache.get(origin(url))
            path = path_and_query(url)
            ok = robots.can_fetch(args.user_agent, path)
            fields = [url, "allowed" if ok else "disallowed"]
            delay = robots.crawl_delay(args.user_agent)
            if delay is not None:
                fields.append(f"crawl-delay {delay:g}s")
            if args.why:
                rule = robots.decide(args.user_agent, path) if robots.reason is None else None
                if robots.reason:
                    fields.append(robots.reason)
                elif rule is not None:
                    fields.append(f"line {rule.line}: {rule}")
                else:
                    fields.append("no rule matches")
            out.write("\t".join(fields) + "\n")
            if not ok:
                code = EXIT_DISALLOWED
    return code


async def _sitemap(
    args: argparse.Namespace, out: TextIO, err: TextIO, transport: httpx.AsyncBaseTransport | None
) -> int:
    start = normalize(args.url, strip_tracking=False)
    if start is None:
        err.write("butler: not an http(s) URL\n")
        return 1
    async with httpx.AsyncClient(transport=transport, timeout=30, follow_redirects=False) as client:
        robots = RobotsCache(client, args.user_agent)
        sitemaps = [start]
        if path_and_query(start) == "/":
            sitemaps = (await robots.get(origin(start))).sitemaps or [origin(start) + "/sitemap.xml"]
        count = 0
        entries = read_sitemaps(
            client,
            sitemaps,
            user_agent=args.user_agent,
            delay=args.delay,
            robots=robots,
            on_error=lambda url, message: err.write(f"{url}: {message}\n"),
        )
        async with contextlib.aclosing(entries):
            async for entry in entries:
                if count >= args.limit:
                    break
                out.write(entry.loc + (f"\t{entry.lastmod}" if entry.lastmod else "") + "\n")
                count += 1
    return 0


def _export(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    if not Path(args.state).is_file():
        err.write(f"butler: no state file at {args.state}\n")
        return 1
    with Frontier(args.state) as frontier:
        for row in frontier.iter_rows(args.only):
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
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
    logging.getLogger("httpx").setLevel(logging.INFO if args.verbose else logging.WARNING)
    try:
        if args.command == "crawl":
            return asyncio.run(_crawl(args, out, err, transport))
        if args.command == "robots":
            return asyncio.run(_robots(args, out, transport))
        if args.command == "sitemap":
            return asyncio.run(_sitemap(args, out, err, transport))
        return _export(args, out, err)
    except (ValueError, re.error) as e:
        err.write(f"butler: {e}\n")
        return 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        err.write("stopped; with --state, URLs that were in flight are queued again for the next run\n")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
