"""Just enough HTML reading for a crawler, on the standard library parser."""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser

from .urls import normalize

_SKIP_TEXT = {"script", "style", "noscript", "template", "svg"}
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
    def __init__(self, url: str, agent_token: str):
        super().__init__(convert_charrefs=True)
        self.doc = HtmlDoc(url)
        self.base = url
        self.agent_token = agent_token
        self._in_title = False
        self._title: list[str] = []
        self._skip = 0
        self._text: list[str] = []
        self._link: tuple[str | None, bool, list[str]] | None = None
        self._robots: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html" and a.get("lang"):
            self.doc.lang = a["lang"]
        elif tag == "base" and a.get("href") and self.base == self.doc.url:
            self.base = normalize(a["href"], self.doc.url) or self.base
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            name = a.get("name", "").lower()
            if name == "description" and not self.doc.description:
                self.doc.description = a.get("content", "").strip()
            elif name in ("robots", self.agent_token):
                self._robots.update(t.strip().lower() for t in a.get("content", "").split(","))
        elif tag == "link":
            rel = a.get("rel", "").lower().split()
            if "canonical" in rel and a.get("href"):
                self.doc.canonical = normalize(a["href"], self.base)
        elif tag in ("a", "area") and a.get("href") is not None:
            rel = a.get("rel", "").lower().split()
            target = normalize(a["href"], self.base)
            nofollow = "nofollow" in rel
            if tag == "area":
                if target:
                    self.doc.links.append(Link(target, a.get("alt", ""), nofollow))
            else:
                self._link = (target, nofollow, [])
        if tag in _SKIP_TEXT:
            self._skip += 1
        elif tag in _BLOCK:
            self._text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._link is not None:
            target, nofollow, words = self._link
            if target:
                self.doc.links.append(Link(target, " ".join("".join(words).split()), nofollow))
            self._link = None
        if tag in _SKIP_TEXT and self._skip:
            self._skip -= 1
        elif tag in _BLOCK:
            self._text.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
            return
        if self._skip:
            return
        if self._link is not None:
            self._link[2].append(data)
        self._text.append(data)


def parse_html(text: str, url: str, agent_token: str = "") -> HtmlDoc:
    reader = _Reader(url, agent_token.lower())
    reader.feed(text)
    reader.close()
    doc = reader.doc
    doc.title = " ".join("".join(reader._title).split())
    doc.robots = frozenset(t for t in reader._robots if t)
    lines = (" ".join(line.split()) for line in "".join(reader._text).split("\n"))
    doc.text = "\n".join(line for line in lines if line)
    return doc
