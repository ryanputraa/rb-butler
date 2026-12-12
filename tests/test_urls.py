import pytest

from sopan.urls import host_matches, normalize, origin, path_and_query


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
        ("https://example.com//double//slash", "https://example.com/double/slash"),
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
    ],
)
def test_rejects(raw):
    assert normalize(raw) is None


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
    assert host_matches("docs.example.com", {"example.com"})
    assert host_matches("Example.com.", {"example.com"})
    assert not host_matches("notexample.com", {"example.com"})
