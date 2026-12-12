import time

import httpx
import pytest

from sopan import Crawler, Follow, Frontier
from sopan.crawler import retry_after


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
    assert all(a.startswith("sopan/") for a in site.agents)
    assert c.frontier.stats() == {"pending": 0, "in_progress": 0, "done": 5, "failed": 0, "skipped": 1}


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
    stats = await crawler(site).run(["https://a.example/"])
    assert site.hits == ["https://a.example/robots.txt"]
    assert stats.blocked_by_robots == 1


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
    site.text("https://a.example/robots.txt", "User-agent: sopan\nCrawl-delay: 0.2\n")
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
