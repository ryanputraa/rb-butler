import gzip

import pytest

from rb_butler.sitemap import MAX_SITEMAP_BYTES, SitemapError, parse_sitemap

URLSET = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://example.com/</loc><lastmod>2026-12-01</lastmod><priority>1.0</priority></url>
  <url><loc> https://example.com/about </loc><priority>high</priority></url>
  <url><lastmod>2026-01-01</lastmod></url>
</urlset>"""

INDEX = b"""<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://example.com/sitemap-posts.xml.gz</loc></sitemap>
</sitemapindex>"""


def test_urlset():
    s = parse_sitemap(URLSET)
    assert [u.loc for u in s.urls] == ["https://example.com/", "https://example.com/about"]
    assert s.urls[0].lastmod == "2026-12-01"
    assert s.urls[0].priority == 1.0
    assert s.urls[1].priority is None
    assert s.sitemaps == []


def test_index_and_gzip():
    s = parse_sitemap(gzip.compress(INDEX))
    assert s.urls == []
    assert s.sitemaps[0].loc == "https://example.com/sitemap-posts.xml.gz"


@pytest.mark.parametrize(
    "data",
    [
        b"<html>nope</html>",
        b"<not xml at all",
        b"neither xml nor urls",
        b'<?xml version="1.0"?><!DOCTYPE lol [<!ENTITY lol "lol">]><urlset>&lol;</urlset>',
        b"\x1f\x8bnot really gzip",
    ],
)
def test_rejects(data):
    with pytest.raises(SitemapError):
        parse_sitemap(data)


def test_plain_text_sitemaps():
    s = parse_sitemap(b"\xef\xbb\xbfhttps://example.com/a\r\n\r\nhttps://example.com/b\n# not a url\n")
    assert [u.loc for u in s.urls] == ["https://example.com/a", "https://example.com/b"]
    assert parse_sitemap(gzip.compress(b"https://example.com/c\n")).urls[0].loc == "https://example.com/c"


def test_dtds_are_refused_wherever_they_appear():
    # The old check only looked at the first kilobyte, so a long comment hid the DOCTYPE.
    data = b"<?xml version='1.0'?><!--" + b"x" * 5000 + b'--><!DOCTYPE x [<!ENTITY a "a">]><urlset>&a;</urlset>'
    with pytest.raises(SitemapError, match="DTD"):
        parse_sitemap(data)


def test_truncated_gzip_is_an_error_not_a_crash():
    with pytest.raises(SitemapError):
        parse_sitemap(gzip.compress(INDEX)[:20])


def test_gzip_bombs_stop_at_50_mb():
    with pytest.raises(SitemapError, match="50 MB"):
        parse_sitemap(gzip.compress(b"<urlset>" + b" " * (MAX_SITEMAP_BYTES + 10)))
