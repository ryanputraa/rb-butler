import gzip

import pytest

from sopan.sitemap import SitemapError, parse_sitemap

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
        b"not xml at all",
        b'<?xml version="1.0"?><!DOCTYPE lol [<!ENTITY lol "lol">]><urlset>&lol;</urlset>',
        b"\x1f\x8bnot really gzip",
    ],
)
def test_rejects(data):
    with pytest.raises(SitemapError):
        parse_sitemap(data)
