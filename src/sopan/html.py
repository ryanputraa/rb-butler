"""Just enough HTML reading for a crawler, on the standard library parser."""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser

from .urls import normalize

_SKIP_TEXT = {"script", "style", "noscript", "template", "svg", "math"}
_BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "header", "footer"}


@dataclass(frozen=True)
class Link:
    url: str
    text: str
    nofollow: bool


@dataclass
class HtmlDoc:
    url: str
    title: str = ""
    description: str = ""
    canonical: str | None = None
    lang: str | None = None
    robots: frozenset[str] = frozenset()
    links: list[Link] = field(default_factory=list)
    text: str = ""

    @property
    def noindex(self) -> bool:
        return "noindex" in self.robots or "none" in self.robots

    @property
    def nofollow(self) -> bool:
        return "nofollow" in self.robots or "none" in self.robots


class _Reader(HTMLParser):
    def __init__(self, agent_token: str):
        super().__init__(convert_charrefs=True)
        self.agent_token = agent_token
        self.base: str | None = None
        self.title: str | None = None
        self.description = ""
        self.canonical: str | None = None
        self.lang: str | None = None
        self.robots: set[str] = set()
        self.links: list[tuple[str, str, bool]] = []  # unresolved href, text, nofollow
        self._title: list[str] | None = None
        self._skip = 0
        self._text: list[str] = []
        self._link: tuple[str, bool, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html" and a.get("lang"):
            self.lang = a["lang"]
        elif tag == "base" and a.get("href") and self.base is None:
            self.base = a["href"]
        elif tag == "title" and self.title is None and not self._skip:
            self._title = []  # the document's title; an <svg> may have <title>s of its own
        elif tag == "meta":
            name = a.get("name", "").lower()
            if name == "description" and not self.description:
                self.description = a.get("content", "").strip()
            elif name == "robots" or (name and name == self.agent_token):
                self.robots.update(t.strip().lower() for t in a.get("content", "").split(","))
        elif tag == "link":
            rel = a.get("rel", "").lower().split()
            if "canonical" in rel and a.get("href") and self.canonical is None:
                self.canonical = a["href"]
        elif tag in ("a", "area") and a.get("href") is not None:
            nofollow = "nofollow" in a.get("rel", "").lower().split()
            if tag == "area":
                self.links.append((a["href"], a.get("alt", ""), nofollow))
            else:
                self._close_link()  # an <a> can't contain another; the first one ends here
                self._link = (a["href"], nofollow, [])
        if tag in _SKIP_TEXT:
            self._skip += 1
        elif tag in _BLOCK:
            self._text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._title is not None:
            self.title = " ".join("".join(self._title).split())
            self._title = None
        elif tag == "a":
            self._close_link()
        if tag in _SKIP_TEXT and self._skip:
            self._skip -= 1
        elif tag in _BLOCK:
            self._text.append("\n")

    def handle_data(self, data: str) -> None:
        if self._title is not None:
            self._title.append(data)
            return
        if self._skip:
            return
        if self._link is not None:
            self._link[2].append(data)
        self._text.append(data)

    def _close_link(self) -> None:
        if self._link is not None:
            href, nofollow, words = self._link
            self.links.append((href, " ".join("".join(words).split()), nofollow))
            self._link = None

    def close(self) -> None:
        super().close()
        self._close_link()  # a page cut off mid-link still links there
        if self._title is not None and self.title is None:
            self.title = " ".join("".join(self._title).split())


def parse_html(text: str, url: str, agent_token: str = "") -> HtmlDoc:
    """Read the title, meta tags, canonical link, links and visible text of a page at ``url``.

    ``agent_token`` is the crawler's robots.txt name: ``<meta name="TOKEN">`` counts as robots meta.
    Relative URLs resolve against the page's ``<base href>`` wherever it appears, as in a browser.
    """
    reader = _Reader(agent_token.lower())
    reader.feed(text)
    reader.close()
    base = (normalize(reader.base, url) if reader.base else None) or url
    links = []
    for href, label, nofollow in reader.links:
        target = normalize(href, base)
        if target:
            links.append(Link(target, label, nofollow))
    lines = (" ".join(line.split()) for line in "".join(reader._text).split("\n"))
    return HtmlDoc(
        url=url,
        title=reader.title or "",
        description=reader.description,
        canonical=normalize(reader.canonical, base) if reader.canonical else None,
        lang=reader.lang,
        robots=frozenset(t for t in reader.robots if t),
        links=links,
        text="\n".join(line for line in lines if line),
    )
