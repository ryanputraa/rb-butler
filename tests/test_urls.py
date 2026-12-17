import pytest

from rb_butler.urls import host_matches, host_of, normalize, origin, path_and_query


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTP://Example.COM", "http://example.com/"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("http://example.com:8080/a", "http://example.com:8080/a"),
        ("https://example.com/a/./b/../c", "https://example.com/a/c"),
        ("https://example.com/a/b/", "https://example.com/a/b/"),
        ("https://example.com/page#section", "https://example.com/page"),
        ("https://example.com/?", "https://example.com/"),
        ("https://example.com/p?utm_source=x&id=3&fbclid=y", "https://example.com/p?id=3"),
        ("https://example.com/p?b=2&a=1", "https://example.com/p?b=2&a=1"),
        ("https://example.com/caf%C3%A9", "https://example.com/caf%C3%A9"),
        ("https://example.com/café", "https://example.com/caf%C3%A9"),
        ("https://bücher.example/", "https://xn--bcher-kva.example/"),
        ("https://[2001:DB8::1]:443/", "https://[2001:db8::1]/"),
        # Equivalent spellings of one URL (RFC 3986 section 6.2.2).
        ("https://example.com/%7ejoe/%41", "https://example.com/~joe/A"),
        ("https://example.com/caf%c3%a9", "https://example.com/caf%C3%A9"),
        ("https://example.com/a b", "https://example.com/a%20b"),
        ("https://example.com/a/%2E%2E/b", "https://example.com/b"),
        ("https://example.com/a/.", "https://example.com/a/"),
        ("https://example.com/..", "https://example.com/"),
        ("https://example.com.:443/", "https://example.com/"),
        ("https://example.com?x=1", "https://example.com/?x=1"),
    ],
)
def test_normalize(raw, expected):
    assert normalize(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "mailto:hi@example.com",
        "javascript:void(0)",
        "ftp://example.com/",
        "",
        "   ",
        "https://",
        "http://a:b@example.com/",
        "http://example.com:99999/",
        "http://exa mple.com/",
        "http://[::1/",
        "http://@example.com/",
        "http://exa\u2044mple.com/",  # not a valid internationalised name
    ],
)
def test_rejects(raw):
    assert normalize(raw) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Each of these used to be rewritten into a URL naming a different resource.
        ("https://example.com/a%2Fb", "https://example.com/a%2Fb"),  # an escaped slash isn't a slash
        ("https://example.com/a%3Fb", "https://example.com/a%3Fb"),
        ("https://example.com/100%25", "https://example.com/100%25"),
        ("https://example.com/%FF", "https://example.com/%FF"),  # not UTF-8, but still a valid URL
        ("https://example.com/50%", "https://example.com/50%25"),
        ("https://example.com//double//slash", "https://example.com//double//slash"),
        ("https://example.com/s?q=a/b:c&flag", "https://example.com/s?q=a/b:c&flag"),
        ("https://example.com/s?q=a+b&r=a%20b", "https://example.com/s?q=a+b&r=a%20b"),
        ("https://example.com/s?q=%2b", "https://example.com/s?q=%2B"),
        ("https://example.com/s?utm%5Fsource=x&id=1", "https://example.com/s?id=1"),
        # IDNA 2008, like httpx: "faß" is its own name, not "fass".
        ("http://faß.example/", "http://xn--fa-hia.example/"),
    ],
)
def test_normalisation_never_changes_the_resource(raw, expected):
    assert normalize(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "https://Example.com/a/../b/%7e?utm_source=x&q=caf\u00e9#top",
        "https://example.com/a%2fb//c/./d?flag&&x=%zz",
        "http://bücher.example:80/ü?ü=ü",
    ],
)
def test_normalize_is_idempotent(raw):
    once = normalize(raw)
    assert once is not None
    assert normalize(once) == once


def test_relative_urls_resolve_against_the_page():
    assert normalize("../up", "https://example.com/a/b/c") == "https://example.com/a/up"
    assert normalize("?page=2", "https://example.com/list?page=1") == "https://example.com/list?page=2"
    assert normalize("//cdn.example.com/x", "https://example.com/") == "https://cdn.example.com/x"


def test_options():
    assert normalize("https://e.com/?b=1&a=2", sort_query=True) == "https://e.com/?a=2&b=1"
    assert normalize("https://e.com/?utm_x=1", strip_tracking=False) == "https://e.com/?utm_x=1"


def test_helpers():
    assert origin("https://example.com:8443/a?b") == "https://example.com:8443"
    assert path_and_query("https://example.com/a?b=1") == "/a?b=1"
    assert host_of("https://example.com:8443/a") == "example.com"
    assert host_matches("docs.example.com", {"example.com"})
    assert host_matches("Example.com.", {"example.com"})
    assert not host_matches("notexample.com", {"example.com"})
