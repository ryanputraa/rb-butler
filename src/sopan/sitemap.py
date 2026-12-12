"""sitemap.xml and sitemap index files, plain or gzipped."""

from __future__ import annotations

import gzip
import io
import xml.etree.ElementTree as ET
from dataclasses import dataclass

#: The sitemaps.org limit for one file, uncompressed.
MAX_SITEMAP_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class SitemapEntry:
    loc: str
    lastmod: str | None = None
    priority: float | None = None


@dataclass(frozen=True)
class Sitemap:
    urls: list[SitemapEntry]
    sitemaps: list[SitemapEntry]  # children, when this is a sitemap index


class SitemapError(ValueError):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_sitemap(data: bytes) -> Sitemap:
    if data[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
                data = f.read(MAX_SITEMAP_BYTES + 1)
        except OSError as e:
            raise SitemapError(f"bad gzip: {e}") from e
    if len(data) > MAX_SITEMAP_BYTES:
        raise SitemapError("sitemap is larger than 50 MB")
    if b"<!DOCTYPE" in data[:1024].upper() or b"<!ENTITY" in data[:4096].upper():
        raise SitemapError("sitemaps don't use DTDs; refusing to expand entities")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise SitemapError(f"not XML: {e}") from e

    urls: list[SitemapEntry] = []
    children: list[SitemapEntry] = []
    kind = _local(root.tag)
    if kind not in ("urlset", "sitemapindex"):
        raise SitemapError(f"unexpected root element <{kind}>")
    for item in root:
        name = _local(item.tag)
        fields = {_local(child.tag): (child.text or "").strip() for child in item}
        loc = fields.get("loc")
        if not loc:
            continue
        priority = None
        if fields.get("priority"):
            try:
                priority = float(fields["priority"])
            except ValueError:
                priority = None
        entry = SitemapEntry(loc, fields.get("lastmod") or None, priority)
        if name == "url":
            urls.append(entry)
        elif name == "sitemap":
            children.append(entry)
    return Sitemap(urls, children)
