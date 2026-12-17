"""Butler: a polite async web crawler."""

from ._version import __version__
from .crawler import DEFAULT_USER_AGENT, Crawler, CrawlStats, Follow, Page
from .frontier import Frontier
from .html import HtmlDoc, Link, parse_html
from .robots import RobotsCache, RobotsFile, Rule
from .sitemap import Sitemap, SitemapEntry, SitemapError, parse_sitemap, read_sitemaps
from .urls import normalize

__all__ = [
    "DEFAULT_USER_AGENT",
    "CrawlStats",
    "Crawler",
    "Follow",
    "Frontier",
    "HtmlDoc",
    "Link",
    "Page",
    "RobotsCache",
    "RobotsFile",
    "Rule",
    "Sitemap",
    "SitemapEntry",
    "SitemapError",
    "__version__",
    "normalize",
    "parse_html",
    "parse_sitemap",
    "read_sitemaps",
]
