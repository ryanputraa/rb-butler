"""sopan: a polite async web crawler."""

__version__ = "0.1.0"

from .crawler import DEFAULT_USER_AGENT, Crawler, CrawlStats, Follow, Page  # noqa: E402
from .frontier import Frontier  # noqa: E402
from .html import HtmlDoc, Link, parse_html  # noqa: E402
from .robots import RobotsFile  # noqa: E402
from .sitemap import Sitemap, SitemapEntry, parse_sitemap  # noqa: E402
from .urls import normalize  # noqa: E402

__all__ = [
    "DEFAULT_USER_AGENT",
    "CrawlStats",
    "Crawler",
    "Follow",
    "Frontier",
    "HtmlDoc",
    "Link",
    "Page",
    "RobotsFile",
    "Sitemap",
    "SitemapEntry",
    "normalize",
    "parse_html",
    "parse_sitemap",
]
