import httpx
import pytest

from sopan.robots import RobotsCache, RobotsFile, product_token

UA = "sopan/0.1 (+https://github.com/ryanputraa/sopan)"


def test_longest_match_wins_regardless_of_order():
    robots = RobotsFile.parse(
        """
        User-agent: *
        Allow: /private/public-page
        Disallow: /private/
        Disallow: /tmp
        """
    )
    assert robots.can_fetch(UA, "/")
    assert not robots.can_fetch(UA, "/private/secret")
    assert robots.can_fetch(UA, "/private/public-page")
    assert not robots.can_fetch(UA, "/tmp")
    assert not robots.can_fetch(UA, "/tmpfile.html")  # a prefix, not a directory


def test_allow_wins_a_tie():
    robots = RobotsFile.parse("User-agent: *\nDisallow: /page\nAllow: /page\n")
    assert robots.can_fetch(UA, "/page")


def test_wildcards_and_end_anchor():
    robots = RobotsFile.parse(
        """
        User-agent: *
        Disallow: /*.pdf$
        Disallow: /search*q=
        Allow: /$
        Disallow: /
        """
    )
    assert robots.can_fetch(UA, "/")
    assert not robots.can_fetch(UA, "/about")
    robots = RobotsFile.parse("User-agent: *\nDisallow: /*.pdf$\nDisallow: /search*q=\n")
    assert not robots.can_fetch(UA, "/files/report.pdf")
    assert robots.can_fetch(UA, "/files/report.pdf?download=1")
    assert not robots.can_fetch(UA, "/search?lang=en&q=crawler")
    assert robots.can_fetch(UA, "/search?lang=en")


def test_our_group_beats_the_star_group_and_groups_merge():
    robots = RobotsFile.parse(
        """
        User-agent: *
        Disallow: /

        User-agent: Sopan
        User-agent: otherbot
        Disallow: /admin

        user-agent: sopan
        crawl-delay: 2.5
        Disallow: /cart
        """
    )
    assert robots.can_fetch(UA, "/products")
    assert not robots.can_fetch(UA, "/admin")
    assert not robots.can_fetch(UA, "/cart")
    assert robots.crawl_delay(UA) == 2.5
    assert not robots.can_fetch("Googlebot/2.1", "/products")
    assert robots.crawl_delay("Googlebot") is None


def test_quirks():
    robots = RobotsFile.parse(
        "﻿# comment\nDisallow: /orphan\nUser-agent: *  # trailing comment\nDisallow:\nCrawl-delay: soon\n"
        "Sitemap: https://example.com/sitemap.xml\n"
    )
    assert robots.can_fetch(UA, "/orphan")  # a rule before any user-agent belongs to nobody
    assert robots.can_fetch(UA, "/anything")  # an empty Disallow allows everything
    assert robots.crawl_delay(UA) is None
    assert robots.sitemaps == ["https://example.com/sitemap.xml"]


def test_percent_encoding_is_compared_consistently():
    robots = RobotsFile.parse("User-agent: *\nDisallow: /caf%C3%A9\nDisallow: /~joe\n")
    assert not robots.can_fetch(UA, "/caf%c3%a9/menu".replace("%c3%a9", "%C3%A9"))
    assert not robots.can_fetch(UA, "/%7Ejoe/")


def test_robots_txt_itself_is_always_allowed():
    assert RobotsFile.parse("User-agent: *\nDisallow: /\n").can_fetch(UA, "/robots.txt")


def test_product_token():
    assert product_token(UA) == "sopan"
    assert product_token("Mozilla/5.0 (compatible; Googlebot/2.1)") == "mozilla"
    assert product_token("my_crawler-2") == "my_crawler-"


def make_cache(handler, clock=lambda: 0.0):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client, RobotsCache(client, UA, clock=clock)


@pytest.mark.parametrize(("status", "allowed"), [(404, True), (401, True), (410, True), (500, False), (503, False)])
async def test_fetch_policy(status, allowed):
    client, cache = make_cache(lambda r: httpx.Response(status))
    async with client:
        robots = await cache.get("https://example.com")
    assert robots.can_fetch(UA, "/page") is allowed


async def test_network_errors_mean_stay_away():
    def boom(request):
        raise httpx.ConnectError("refused", request=request)

    client, cache = make_cache(boom)
    async with client:
        assert not (await cache.get("https://example.com")).can_fetch(UA, "/")


async def test_follows_redirects_and_caches():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "example.com":
            return httpx.Response(301, headers={"location": "https://www.example.com/robots.txt"})
        return httpx.Response(200, text="User-agent: *\nDisallow: /x\n")

    now = [0.0]
    client, cache = make_cache(handler, clock=lambda: now[0])
    async with client:
        robots = await cache.get("https://example.com")
        await cache.get("https://example.com")
        assert len(calls) == 2  # one redirect, one fetch, then cached
        now[0] = 90_000
        await cache.get("https://example.com")
        assert len(calls) == 4  # the day-long cache expired
    assert not robots.can_fetch(UA, "/x/y")
    assert calls[0] == "https://example.com/robots.txt"
