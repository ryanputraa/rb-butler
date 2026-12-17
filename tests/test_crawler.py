import asyncio
import time

import httpx
import pytest

from rb_butler import Crawler, Follow, Frontier
from rb_butler.crawler import Page, _Interrupted, retry_after


def crawler(site, **kw):
    kw.setdefault("delay", 0)
    kw.setdefault("backoff", 0.01)
    return Crawler(transport=site.transport, **kw)


def shop(site):
    site.text("https://shop.example/robots.txt", "User-agent: *\nDisallow: /cart\n")
    site.html(
        "https://shop.example/",
        '<a href="/products">Products</a> <a href="/cart">Cart</a> <a href="https://elsewhere.example/">Out</a>'
        '<a href="/about#team">About</a>',
    )
    site.html("https://shop.example/products", '<a href="/products/1">One</a><a href="/products/2">Two</a>')
    site.html("https://shop.example/products/1", "<h1>Kopi Gayo</h1><span class=price>85000</span>")
    site.html("https://shop.example/products/2", "<h1>Kopi Toraja</h1><span class=price>92000</span>")
    site.html("https://shop.example/about", '<a href="/">Home</a>')


async def test_follows_links_inside_the_site_and_obeys_robots(site):
    shop(site)
    c = crawler(site)
    items = []
    c.on_item(items.append)

    @c.route(r"/products/\d+$")
    def product(page):
        import re

        yield {"url": page.url, "name": re.search(r"<h1>(.*?)</h1>", page.text).group(1)}

    stats = await c.run(["https://shop.example/"])
    assert sorted(i["name"] for i in items) == ["Kopi Gayo", "Kopi Toraja"]
    assert "https://shop.example/cart" not in site.hits
    assert not any("elsewhere.example" in h for h in site.hits)
    assert site.count("https://shop.example/robots.txt") == 1
    assert site.count("https://shop.example/") == 1  # the link back home didn't refetch it
    assert stats.blocked_by_robots == 1
    assert stats.fetched == 5
    assert stats.statuses[200] == 5
    assert all(a.startswith("butler/") for a in site.agents)
    assert c.frontier.stats() == {"pending": 0, "in_progress": 0, "done": 5, "failed": 0, "skipped": 1}
    skipped = c.frontier.rows("skipped")[0]
    assert (skipped["url"], skipped["note"], skipped["attempts"]) == ("https://shop.example/cart", "robots.txt", 0)


async def test_depth_and_page_limits(site):
    shop(site)
    stats = await crawler(site, max_depth=1).run(["https://shop.example/"])
    assert "https://shop.example/products/1" not in site.hits
    assert stats.fetched == 3

    site.hits.clear()
    stats = await crawler(site, max_pages=2, concurrency=1).run(["https://shop.example/"])
    assert stats.fetched == 2


async def test_include_and_exclude(site):
    shop(site)
    await crawler(site, exclude=[r"/products/2"]).run(["https://shop.example/"])
    assert "https://shop.example/products/2" not in site.hits
    site.hits.clear()
    await crawler(site, include=[r"shop\.example/(products)?$", r"/products/1"]).run(["https://shop.example/"])
    assert sorted(h for h in site.hits if "robots" not in h) == [
        "https://shop.example/",
        "https://shop.example/products",
        "https://shop.example/products/1",
    ]


async def test_redirects_are_checked_like_any_link(site):
    site.redirect("https://a.example/old", "/new")
    site.redirect("https://a.example/away", "https://evil.example/")
    site.redirect("https://a.example/secret-redirect", "/admin")
    site.text("https://a.example/robots.txt", "User-agent: *\nDisallow: /admin\n")
    site.html("https://a.example/", '<a href="/old">o</a><a href="/away">a</a><a href="/secret-redirect">s</a>')
    site.html("https://a.example/new", "new")
    stats = await crawler(site).run(["https://a.example/"])
    assert "https://a.example/new" in site.hits
    assert "https://evil.example/" not in site.hits
    assert "https://a.example/admin" not in site.hits
    assert stats.statuses[301] == 3
    assert stats.blocked_by_robots == 1


async def test_429_backs_off_then_succeeds(site):
    site.sequence(
        "https://a.example/",
        httpx.Response(429, headers={"retry-after": "0"}),
        httpx.Response(200, html="ok"),
    )
    stats = await crawler(site).run(["https://a.example/"])
    assert site.count("https://a.example/") == 2
    assert stats.statuses == {429: 1, 200: 1}
    assert stats.errors == 0


async def test_server_errors_retry_then_give_up(site):
    site.pages["https://a.example/"] = httpx.Response(500)
    c = crawler(site, max_retries=2)
    stats = await c.run(["https://a.example/"])
    assert site.count("https://a.example/") == 3
    assert stats.errors == 1
    assert c.frontier.rows("failed")[0]["note"] == "HTTP 500"


async def test_network_errors_retry(site):
    attempts = []

    async def flaky(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, html="fine")

    stats = await Crawler(transport=httpx.MockTransport(flaky), delay=0, backoff=0.01).run(["https://a.example/"])
    assert len(attempts) == 2
    assert stats.statuses[200] == 1


async def test_unreachable_robots_means_no_crawling(site):
    site.pages["https://a.example/robots.txt"] = httpx.Response(503)
    site.html("https://a.example/", "hi")
    c = crawler(site, max_retries=0)
    stats = await c.run(["https://a.example/"])
    assert site.hits == ["https://a.example/robots.txt"]
    assert stats.errors == 1
    assert c.frontier.rows("failed")[0]["note"] == "robots.txt answered HTTP 503"


async def test_unreachable_robots_is_retried_not_treated_as_a_no(site, monkeypatch):
    # A 503 on robots.txt used to mark every URL of the site "skipped" for good.
    monkeypatch.setattr("rb_butler.robots.UNREACHABLE_TTL", 0.05)
    site.sequence("https://a.example/robots.txt", httpx.Response(503), httpx.Response(404))
    site.html("https://a.example/", "hi")
    c = crawler(site)
    stats = await c.run(["https://a.example/"])
    assert site.hits == ["https://a.example/robots.txt", "https://a.example/robots.txt", "https://a.example/"]
    assert stats.statuses == {200: 1}
    assert stats.blocked_by_robots == 0


async def test_nofollow_meta_header_and_rel(site):
    site.html("https://a.example/", '<meta name="robots" content="nofollow"><a href="/x">x</a>')
    site.html("https://b.example/", '<a href="/x">x</a>', **{"X-Robots-Tag": "nofollow"})
    site.html("https://c.example/", '<a href="/x" rel="nofollow">x</a><a href="/y">y</a>')
    await crawler(site).run(["https://a.example/", "https://b.example/", "https://c.example/"])
    assert "https://a.example/x" not in site.hits
    assert "https://b.example/x" not in site.hits
    assert "https://c.example/x" not in site.hits
    assert "https://c.example/y" in site.hits


async def test_crawl_delay_is_honoured(site):
    site.text("https://a.example/robots.txt", "User-agent: butler\nCrawl-delay: 0.2\n")
    site.html("https://a.example/", '<a href="/1">1</a><a href="/2">2</a>')
    site.html("https://a.example/1", "")
    site.html("https://a.example/2", "")
    started = time.monotonic()
    await crawler(site, concurrency=4).run(["https://a.example/"])
    assert time.monotonic() - started >= 0.38  # three pages, two gaps of 0.2 s


async def test_one_request_at_a_time_per_host_but_hosts_in_parallel(site):
    site.latency = 0.02
    for host in ("a", "b", "c"):
        links = "".join(f'<a href="/{i}">{i}</a>' for i in range(5))
        site.html(f"https://{host}.example/", links)
        for i in range(5):
            site.html(f"https://{host}.example/{i}", "")
    started = time.monotonic()
    stats = await crawler(site, concurrency=6).run([f"https://{h}.example/" for h in "abc"])
    assert stats.fetched == 18
    assert max(site.max_active.values()) == 1
    # 6 pages per host at 20 ms each would take 360 ms one host at a time; in parallel about 120.
    assert time.monotonic() - started < 0.33


async def test_handlers_can_follow_explicitly(site):
    site.html("https://a.example/list?page=1", '<a class="next" href="?page=2">next</a><a href="/ignored">x</a>')
    site.html("https://a.example/list?page=2", "last page")
    c = crawler(site, follow_links=False)
    seen = []

    @c.route()
    async def pages(page):
        seen.append(page.url)
        if "page=1" in page.url:
            yield Follow("?page=2", priority=1)

    await c.run(["https://a.example/list?page=1"])
    assert seen == ["https://a.example/list?page=1", "https://a.example/list?page=2"]
    assert "https://a.example/ignored" not in site.hits


async def test_handler_shapes(site):
    site.html("https://a.example/", "x")
    c = crawler(site)
    items = []
    c.on_item(items.append)

    @c.route()
    def plain(page):
        return {"kind": "plain"}

    @c.route()
    async def coroutine(page):
        return [{"kind": "coroutine"}]

    @c.route()
    def nothing(page):
        return None

    async def async_sink(item):
        items.append({"sink": item["kind"]})

    c.on_item(async_sink)
    stats = await c.run(["https://a.example/"])
    assert [i.get("kind") for i in items if "kind" in i] == ["plain", "coroutine"]
    assert stats.items == 2


async def test_a_broken_handler_fails_that_page_only(site):
    site.html("https://a.example/", '<a href="/b">b</a>')
    site.html("https://a.example/b", "b")
    c = crawler(site)

    @c.route(r"/$")
    def broken(page):
        raise RuntimeError("bug")

    stats = await c.run(["https://a.example/"])
    assert stats.errors == 1
    assert "https://a.example/b" in site.hits  # links were queued before the handler ran
    assert "RuntimeError: bug" in c.frontier.rows("failed")[0]["note"]


async def test_large_pages_are_truncated(site):
    site.html("https://a.example/", "x" * 5000)
    pages = []
    c = crawler(site, max_bytes=1000)
    c.on_page(pages.append)
    await c.run(["https://a.example/"])
    assert len(pages[0].content) == 1000
    assert pages[0].truncated


async def test_resumes_from_a_state_file(site, tmp_path):
    shop(site)
    state = tmp_path / "crawl.db"
    first = await crawler(site, state=state, max_pages=2, concurrency=1).run(["https://shop.example/"])
    assert first.fetched == 2
    site.hits.clear()
    second = await crawler(site, state=state).run(["https://shop.example/"])
    assert second.fetched == 3
    assert "https://shop.example/" not in site.hits
    assert Frontier(state).stats()["done"] == 5


async def test_rejects_bad_seeds_and_anonymous_crawlers(site):
    with pytest.raises(ValueError):
        await crawler(site).run(["ftp://a.example/"])
    with pytest.raises(ValueError):
        Crawler(user_agent=" ")


def test_retry_after():
    assert retry_after(None, default=7) == 7
    assert retry_after("120", default=7) == 120
    assert retry_after("999999", default=7) == 3600
    assert retry_after("Wed, 21 Oct 2015 07:28:00 GMT", default=7) == 0
    assert retry_after("soon", default=7) == 7
    future = time.strftime("%a, %d %b %Y %H:%M:%S -0000", time.gmtime(time.time() + 60))
    assert 55 < retry_after(future, default=7) <= 60  # a "-0000" date is UTC, not local time


async def test_http_and_https_on_one_host_share_its_pacing(site):
    # Pacing used to be per origin, so http:// and https:// links doubled the load on one server.
    site.latency = 0.02
    links = "".join(f'<a href="{scheme}://a.example/{i}">{i}</a>' for i in range(4) for scheme in ("http", "https"))
    site.html("https://a.example/", links)
    for i in range(4):
        site.html(f"http://a.example/{i}", "")
        site.html(f"https://a.example/{i}", "")
    stats = await crawler(site, concurrency=4).run(["https://a.example/"])
    assert stats.fetched == 9
    assert site.max_active["a.example"] == 1


async def test_max_pages_counts_requests_not_urls_blocked_by_robots(site):
    site.text("https://a.example/robots.txt", "User-agent: *\nDisallow: /private\n")
    site.html("https://a.example/", "".join(f'<a href="/private/{i}">p</a>' for i in range(5)) + '<a href="/ok">ok</a>')
    site.html("https://a.example/ok", "")
    stats = await crawler(site, max_pages=2, concurrency=1).run(["https://a.example/"])
    assert stats.fetched == 2
    assert "https://a.example/ok" in site.hits
    assert stats.blocked_by_robots == 5


async def test_only_2xx_pages_reach_handlers(site):
    site.pages["https://a.example/"] = httpx.Response(304)
    site.pages["https://b.example/"] = httpx.Response(204)
    c = crawler(site)
    seen = []
    c.route()(lambda page: seen.append(page.status))
    stats = await c.run(["https://a.example/", "https://b.example/"])
    assert seen == [204]
    assert stats.statuses == {204: 1, 304: 1}
    assert c.frontier.rows("done")[0]["note"] == "HTTP 304"


async def test_a_seed_moving_between_www_and_the_bare_domain_stays_in_scope(site):
    site.redirect("https://www.a.example/", "https://a.example/")
    site.html("https://a.example/", '<a href="/about">about</a><a href="https://elsewhere.example/">x</a>')
    site.html("https://a.example/about", "")
    await crawler(site).run(["https://www.a.example/"])
    assert "https://a.example/about" in site.hits
    assert "https://elsewhere.example/" not in site.hits


async def test_allowed_domains_match_in_either_spelling(site):
    site.html("https://xn--bcher-kva.example/", '<a href="/b">b</a>')
    site.html("https://xn--bcher-kva.example/b", "")
    stats = await crawler(site, allowed_domains=["xn--bcher-kva.example"]).run(["https://bücher.example/"])
    assert stats.fetched == 2
    stats = await crawler(site, allowed_domains=["Bücher.example."]).run(["https://bücher.example/"])
    assert stats.fetched == 2
    with pytest.raises(ValueError):
        crawler(site, allowed_domains=["not a domain"])


async def test_allowed_domains_take_ipv6_literals(site):
    site.html("http://[::1]:8000/", '<a href="/b">b</a>')
    site.html("http://[::1]:8000/b", "")
    for spelling in ("::1", "[::1]"):
        stats = await crawler(site, allowed_domains=[spelling]).run(["http://[::1]:8000/"])
        assert stats.fetched == 2


async def test_unwanted_content_types_are_not_downloaded():
    read = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            read.append(True)
            yield b"%PDF-1.7 ..."

    def handler(request):
        if request.url.path == "/":
            return httpx.Response(200, html='<a href="/report.pdf">report</a>')
        if request.url.path == "/report.pdf":
            return httpx.Response(200, headers={"content-type": "application/pdf"}, stream=Body())
        return httpx.Response(404)

    pages = []
    c = Crawler(transport=httpx.MockTransport(handler), delay=0, content_types=["text/*"])
    c.on_page(pages.append)
    await c.run(["https://a.example/"])
    pdf = pages[-1]
    assert pdf.url == "https://a.example/report.pdf"
    assert pdf.discarded and pdf.content == b""
    assert read == []
    assert c.frontier.rows("done")[-1]["note"] == "not downloaded: application/pdf"
    assert c.wants("text/html") and not c.wants("image/png") and c.wants("")


async def test_timeout_covers_the_whole_response():
    # A server that drips its body never trips a per-read timeout; the total deadline catches it.
    class Drip(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                await asyncio.sleep(0.05)
                yield b"."

    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html"}, stream=Drip())

    c = Crawler(transport=httpx.MockTransport(handler), delay=0, timeout=0.3, max_retries=0)
    started = time.monotonic()
    stats = await c.run(["https://a.example/"])
    assert time.monotonic() - started < 2
    assert stats.errors == 1
    assert c.frontier.rows("failed")[0]["note"] == "TimeoutError"


async def test_cancelling_a_crawl_puts_in_flight_urls_back():
    started = asyncio.Event()

    async def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        started.set()
        await asyncio.sleep(30)
        return httpx.Response(200, html="slow")

    c = Crawler(transport=httpx.MockTransport(handler), delay=0)
    task = asyncio.create_task(c.run(["https://a.example/"]))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert c.frontier.stats()["in_progress"] == 0
    assert c.frontier.claim().attempts == 1  # the cancelled try doesn't count


async def test_stop_returns_promptly_while_a_host_backs_off(site):
    site.html("https://a.example/", "")
    c = crawler(site)
    c.stop()  # before run: harmless
    c.gate.back_off("a.example", 3600)  # as after a 503 with Retry-After: 3600
    task = asyncio.create_task(c.run(["https://a.example/"]))
    await asyncio.sleep(0.1)
    c.stop()
    await asyncio.wait_for(task, 2)
    assert c.frontier.pending() == 1


async def test_stop_abandons_a_wait_for_the_host():
    c = Crawler(delay=0)
    c._stopping = asyncio.Event()
    c.gate.back_off("a.example", 3600)

    async def wait_for_turn():
        async with c.gate.slot("a.example", 0):
            pass

    task = asyncio.create_task(wait_for_turn())
    await asyncio.sleep(0.01)
    c.stop()
    with pytest.raises(_Interrupted):
        await asyncio.wait_for(task, 1)
    c.close()


def test_charset_detection():
    def page(content, content_type="text/html"):
        return Page("https://e.com/", "https://e.com/", 200, httpx.Headers({"content-type": content_type}), content, 0)

    assert page("café".encode("cp1252"), 'text/html; charset="windows-1252"').text == "café"
    assert page(b'<meta charset="windows-1252"><p>caf\xe9').text.endswith("café")
    assert page(b'<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">\xe9').text.endswith("é")
    assert page("\ufeffcafé".encode("utf-8"), "text/html; charset=iso-8859-1").text == "café"  # the BOM wins
    assert page("café".encode("utf-16"), "text/plain").text == "café"
    # A <meta> found by reading the bytes as ASCII can't be right about UTF-16 (the HTML standard says UTF-8).
    assert page(b'<meta charset="utf-16"><a href="/x">caf\xc3\xa9</a>').html.links[0].text == "café"
    assert page(b"caf\xc3\xa9", "text/html; charset=no-such-codec").text == "café"
    # Python codecs that aren't character sets (hex, base64, zlib...) are no charset either.
    for charset in ("hex", "zlib", "idna", "undefined"):
        assert page(b"caf\xc3\xa9", f"text/html; charset={charset}").text == "café"
    assert page(b'<meta charset="base64"><a href="/x">x</a>').html.links[0].url == "https://e.com/x"
    assert page(b'{"a": 1}', "application/json").json() == {"a": 1}


def test_x_robots_tag_for_another_crawler_does_not_apply():
    def page(*values):
        headers = httpx.Headers([("content-type", "text/html")] + [("x-robots-tag", v) for v in values])
        return Page("https://e.com/", "https://e.com/", 200, headers, b"", 0, _agent_token="butler")

    assert not page("otherbot: nofollow").nofollow
    assert page("butler: nofollow").nofollow
    assert page("noindex, nofollow").nofollow
    assert page("otherbot: noindex", "none").nofollow
    assert page("unavailable_after: 25 Jun 2010 15:00:00 PST").robots == {"unavailable_after: 25 jun 2010 15:00:00 pst"}
    assert not page("noneditable").nofollow


async def test_close_and_context_manager(tmp_path):
    with Crawler(state=tmp_path / "s.db") as c:
        c.frontier.add("https://a.example/", 0)
    with pytest.raises(Exception, match="closed"):
        c.frontier.pending()
    f = Frontier()
    with Crawler(state=f):
        pass
    assert f.pending() == 0  # a Frontier passed in stays open


async def test_a_page_is_done_only_after_its_links_and_handlers(site, tmp_path):
    # Marking it done first meant a crash mid-handler lost the page's items for good on resume.
    site.html("https://a.example/", '<a href="/next">next</a>')
    site.html("https://a.example/next", "")
    state = tmp_path / "s.db"
    c = crawler(site, state=state)
    in_handler = asyncio.Event()

    @c.route(r"/$")
    async def slow(page):
        in_handler.set()
        await asyncio.sleep(30)

    task = asyncio.create_task(c.run(["https://a.example/"]))
    await asyncio.wait_for(in_handler.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert c.frontier.seen("https://a.example/next")
    items = []
    again = crawler(site, state=state)
    again.route(r"/$")(lambda page: {"url": page.url})
    again.on_item(items.append)
    await again.run(["https://a.example/"])
    assert items == [{"url": "https://a.example/"}]


async def test_overlong_urls_are_not_queued(site):
    site.html("https://a.example/", f'<a href="/{"x" * 3000}">trap</a><a href="/ok">ok</a>')
    site.html("https://a.example/ok", "")
    stats = await crawler(site).run(["https://a.example/"])
    assert stats.fetched == 2
    assert stats.out_of_scope == 1


async def test_handlers_may_yield_plain_urls_and_nothing_else(site, caplog):
    site.html("https://a.example/", "")
    site.html("https://a.example/from-handler", "")
    c = crawler(site, follow_links=False)

    @c.route(r"/$")
    def urls(page):
        yield "/from-handler"
        yield 42

    stats = await c.run(["https://a.example/", "https://out.example/"])
    assert "https://a.example/from-handler" in site.hits
    assert stats.errors == 1
    assert c.frontier.rows("failed")[0]["note"] == "TypeError: handlers yield dicts, URLs or Follow, not int"


async def test_seeds_outside_the_scope_are_reported(site, caplog):
    stats = await crawler(site, allowed_domains=["a.example"]).run(["https://b.example/"])
    assert stats.fetched == 0
    assert "seed https://b.example/ is outside the crawl's scope" in caplog.text


async def test_resume_is_logged(site, tmp_path, caplog):
    caplog.set_level("INFO", logger="rb_butler")
    state = tmp_path / "s.db"
    with Frontier(state) as f:
        f.add("https://a.example/", 0)
        f.claim()  # left in progress, as by a crash
    site.html("https://a.example/", "")
    stats = await crawler(site, state=state).run()
    assert stats.fetched == 1
    assert "resuming: 1 URLs were in progress" in caplog.text


async def test_stop_from_a_handler_puts_waiting_urls_back(site):
    site.html("https://a.example/", '<a href="/1">1</a><a href="/2">2</a>')
    site.html("https://a.example/1", "")
    site.html("https://a.example/2", "")
    c = crawler(site, concurrency=1)
    c.route(r"/$")(lambda page: c.stop())
    stats = await c.run(["https://a.example/"])
    assert stats.fetched == 1
    assert c.frontier.pending() == 2


async def test_a_redirect_httpx_cannot_parse_fails_quietly(site, caplog):
    site.redirect("https://a.example/", "mailto:x@example.com")
    c = crawler(site)
    stats = await c.run(["https://a.example/"])
    assert stats.errors == 1
    assert c.frontier.rows("failed")[0]["note"].startswith("InvalidURL: ")
    assert site.count("https://a.example/") == 1  # not retried
    assert "Traceback" not in caplog.text


async def test_resuming_keeps_the_scope_a_seed_redirect_widened(site, tmp_path):
    # The seed moves from www. to the bare domain; on the next run the seed itself is done and isn't
    # fetched again, so the scope has to come from the state file rather than from that redirect.
    site.redirect("https://www.a.example/", "https://a.example/")
    site.html("https://a.example/", '<a href="/1">1</a>')
    site.html("https://a.example/1", '<a href="/2">2</a><a href="https://elsewhere.example/">x</a>')
    site.html("https://a.example/2", "")
    state = tmp_path / "crawl.db"
    await crawler(site, state=state, max_pages=2, concurrency=1).run(["https://www.a.example/"])
    await crawler(site, state=state).run(["https://www.a.example/"])
    assert "https://a.example/2" in site.hits
    # Resuming without seeds keeps to the same sites too.
    site.html("https://a.example/2", '<a href="/3">3</a><a href="https://elsewhere.example/">x</a>')
    site.html("https://a.example/3", "")
    with Frontier(state) as frontier:
        frontier.retry_later("https://a.example/2", 0, "again")
    await crawler(site, state=state).run()
    assert "https://a.example/3" in site.hits
    assert "https://elsewhere.example/" not in site.hits
