"""Scrape quotes.toscrape.com, a site made for practising scrapers, into a JSON lines file.

    python examples/quotes.py > quotes.jsonl

The site is small, so this follows only the "Next" pagination links.
"""

import asyncio
import html
import json
import re

from rb_butler import Crawler, Follow

QUOTE = re.compile(
    r'<span class="text" itemprop="text">(?P<text>.*?)</span>.*?<small class="author" itemprop="author">'
    r"(?P<author>.*?)</small>.*?<div class=\"tags\">(?P<tags>.*?)</div>",
    re.S,
)
TAG = re.compile(r'<a class="tag" href="[^"]*">(.*?)</a>')
NEXT = re.compile(r'<li class="next">\s*<a href="([^"]+)"')


async def main() -> None:
    crawler = Crawler(follow_links=False, delay=1.0)

    @crawler.route(r"quotes\.toscrape\.com/(page/\d+/)?$")
    def page(p):
        for m in QUOTE.finditer(p.text):
            yield {
                "text": html.unescape(m["text"]).strip("“”"),
                "author": html.unescape(m["author"]),
                "tags": TAG.findall(m["tags"]),
                "page": p.url,
            }
        if next_page := NEXT.search(p.text):
            yield Follow(next_page.group(1))

    crawler.on_item(lambda item: print(json.dumps(item, ensure_ascii=False)))
    await crawler.run(["https://quotes.toscrape.com/"])


if __name__ == "__main__":
    asyncio.run(main())
