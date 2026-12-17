"""Find broken internal links on a site and the pages that link to them.

python examples/broken_links.py https://your-site.example/ --max-pages 500
"""

import argparse
import asyncio
from collections import defaultdict

from rb_butler import Crawler


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("site")
    parser.add_argument("--max-pages", type=int, default=300)
    parser.add_argument("--delay", type=float, default=1.0)
    args = parser.parse_args()

    crawler = Crawler(max_pages=args.max_pages, delay=args.delay)
    linked_from: dict[str, set[str]] = defaultdict(set)
    titles_missing: list[str] = []

    @crawler.on_page
    def check(page):
        if page.is_html and page.status == 200:
            if not page.html.title:
                titles_missing.append(page.url)
            for link in page.html.links:
                linked_from[link.url].add(page.url)

    stats = await crawler.run([args.site])

    broken = [row for row in crawler.frontier.rows("done") if row["status"] and row["status"] >= 400]
    broken += crawler.frontier.rows("failed")
    print(f"Crawled {stats.fetched} pages.\n")
    if not broken:
        print("No broken internal links.")
    for row in broken:
        print(f"{row['status'] or 'error'}  {row['url']}  ({row['note']})")
        for source in sorted(linked_from[row["url"]])[:5]:
            print(f"      linked from {source}")
    if titles_missing:
        print(f"\n{len(titles_missing)} pages have no <title>:")
        for url in titles_missing[:20]:
            print(f"  {url}")


if __name__ == "__main__":
    asyncio.run(main())
