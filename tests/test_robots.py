import time

import httpx
import pytest

from rb_butler.robots import MAX_ROBOTS_BYTES, UNREACHABLE_TTL, RobotsCache, RobotsFile, product_token

UA = "butler/0.1 (+https://github.com/ryanputraa/rb-butler)"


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

        User-agent: Butler
        User-agent: otherbot
        Disallow: /admin

        user-agent: butler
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
    assert product_token(UA) == "butler"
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


def test_user_agent_lines_match_on_their_product_token():
    # "User-agent: Butler/1.0" names the product token "butler" (RFC 9309 section 2.2.1).
    robots = RobotsFile.parse("User-agent: *\nAllow: /\n\nUser-agent: Butler/1.0 (+https://x.example)\nDisallow: /\n")
    assert not robots.can_fetch(UA, "/page")
    assert robots.can_fetch("otherbot/2", "/page")
    # A token that only starts with ours is a different crawler.
    robots = RobotsFile.parse("User-agent: butlerbot\nDisallow: /\n")
    assert robots.can_fetch(UA, "/page")


def test_group_boundaries():
    robots = RobotsFile.parse(
        """
        User-agent: a
        Sitemap: https://example.com/s.xml
        User-agent: butler
        Disallow: /shared
        Host: example.com
        User-agent: b
        Disallow: /b-only
        """
    )
    # A Sitemap line between User-agent lines doesn't split the group, and an unknown line after a
    # rule doesn't stop the next User-agent line from opening a new one.
    assert not robots.can_fetch(UA, "/shared")
    assert robots.can_fetch(UA, "/b-only")
    assert not robots.can_fetch("a", "/shared")
    assert robots.sitemaps == ["https://example.com/s.xml"]


def test_reserved_characters_keep_their_meaning():
    # %3F is a literal "?" in a path segment, not the start of a query; %2F isn't a path separator.
    robots = RobotsFile.parse("User-agent: *\nDisallow: /a%3Fb\nDisallow: /x%2Fy\n")
    assert robots.can_fetch(UA, "/a?b")
    assert not robots.can_fetch(UA, "/a%3fb")
    assert robots.can_fetch(UA, "/x/y")
    assert not robots.can_fetch(UA, "/x%2Fy")


def test_rfc_9309_encoding_examples():
    # Section 2.2.2: non-ASCII is compared percent-encoded, escaped unreserved characters decoded.
    robots = RobotsFile.parse("User-agent: *\nDisallow: /foo/bar/ツ\nDisallow: /a/%62%61%7A\n")
    assert not robots.can_fetch(UA, "/foo/bar/%E3%83%84")
    assert not robots.can_fetch(UA, "/foo/bar/%e3%83%84")
    assert not robots.can_fetch(UA, "/a/baz")


def test_ties_are_measured_on_the_normalised_pattern():
    # "/%7Ejoe" and "/~joe" are the same pattern, so they tie and Allow wins.
    robots = RobotsFile.parse("User-agent: *\nDisallow: /%7Ejoe\nAllow: /~joe\n")
    assert robots.can_fetch(UA, "/~joe/")
    robots = RobotsFile.parse("User-agent: *\nAllow: /%7Ejoe\nDisallow: /~joe/\n")
    assert not robots.can_fetch(UA, "/~joe/")


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("/", "/", True),
        ("/*", "/anything", True),
        ("/fish*", "/fish.html", True),
        ("/fish*.php", "/fishheads/catfish.php?parameters", True),
        ("/fish*.php", "/Fish.PHP", False),
        ("/*.php$", "/filename.php", True),
        ("/*.php$", "/filename.php?parameters", False),
        ("/*.php$", "/filename.php5", False),
        ("/fish$", "/fish", True),
        ("/fish$", "/fishy", False),
        ("/a$b", "/a$b", True),  # "$" only anchors at the end
        ("/**/x", "/q/r/x", True),
        ("/*a*b*c$", "/xaybzc", True),
        ("/*a*b*c$", "/xaybzcd", False),
    ],
)
def test_pattern_matching(pattern, path, expected):
    robots = RobotsFile.parse(f"User-agent: *\nDisallow: {pattern}\n")
    assert robots.can_fetch(UA, path) is not expected


def test_hostile_patterns_match_in_linear_time():
    # A backtracking matcher takes minutes on this; ours is a few milliseconds.
    pattern = "/" + "*a" * 40 + "*b"
    robots = RobotsFile.parse(f"User-agent: *\nDisallow: {pattern}\n")
    started = time.perf_counter()
    assert robots.can_fetch(UA, "/" + "a" * 3000)
    assert time.perf_counter() - started < 2


def test_crawl_delay_ignores_nonsense():
    for value in ("-1", "nan", "inf", "soon"):
        assert RobotsFile.parse(f"User-agent: *\nCrawl-delay: {value}\n").crawl_delay(UA) is None


def test_decide_names_the_rule():
    robots = RobotsFile.parse("User-agent: *\nDisallow: /private\nAllow: /private/ok\n")
    rule = robots.decide(UA, "/private/x")
    assert rule is not None and str(rule) == "Disallow: /private" and rule.line == 2
    assert robots.decide(UA, "/public") is None


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_429_and_5xx_mean_unreachable(status):
    client, cache = make_cache(lambda r: httpx.Response(status))
    async with client:
        robots = await cache.get("https://example.com")
        assert robots.unreachable
        assert f"HTTP {status}" in (robots.reason or "")
        assert cache.expires_in("https://example.com") == pytest.approx(UNREACHABLE_TTL)


async def test_redirects_are_followed_five_times_at_most():
    def chain(length):
        def handler(request):
            hop = int(request.url.params.get("hop", "0"))
            if hop < length:
                return httpx.Response(302, headers={"location": f"/robots.txt?hop={hop + 1}"})
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")

        return handler

    client, cache = make_cache(chain(5))
    async with client:
        assert not (await cache.get("https://example.com")).can_fetch(UA, "/x")
    # A sixth redirect makes the file unavailable, which RFC 9309 treats like a 4xx.
    client, cache = make_cache(chain(6))
    async with client:
        robots = await cache.get("https://example.com")
    assert robots.can_fetch(UA, "/x") and not robots.unreachable
    assert "redirected" in (robots.reason or "")


async def test_a_redirect_loop_ends():
    client, cache = make_cache(lambda r: httpx.Response(301, headers={"location": "/robots.txt"}))
    async with client:
        assert (await cache.get("https://example.com")).can_fetch(UA, "/x")


async def test_only_the_first_500_kib_count_and_never_half_a_line():
    head = "User-agent: *\nDisallow: /secret\n"
    cut = "Allow: /secret"  # the limit falls right after this, inside "Allow: /secret-but-public"
    filler = "#" + "x" * (MAX_ROBOTS_BYTES - len(head) - len(cut) - 2) + "\n"
    text = head + filler + "Allow: /secret-but-public\nDisallow: /late\n"
    assert text.index(cut) + len(cut) == MAX_ROBOTS_BYTES
    client, cache = make_cache(lambda r: httpx.Response(200, text=text))
    async with client:
        robots = await cache.get("https://example.com")
    assert not robots.can_fetch(UA, "/secret")
    # Read up to the limit, the Allow line would say "Allow: /secret": it is dropped instead.
    assert not robots.can_fetch(UA, "/secret-but-public")
    assert robots.can_fetch(UA, "/late")  # past the limit


async def test_a_redirect_without_location_means_unreachable():
    client, cache = make_cache(lambda r: httpx.Response(302))
    async with client:
        robots = await cache.get("https://example.com")
    assert robots.unreachable and robots.reason == "robots.txt answered HTTP 302"
