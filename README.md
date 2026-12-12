# sopan

*Sopan* is Indonesian for "polite". It's an async web crawler for Python that behaves the way site
owners hope crawlers will, without you having to remember how:

- **robots.txt done properly.** RFC 9309 longest-match rules, `*` and `$` wildcards, groups for your
  bot's name, `Crawl-delay`, and the fetch rules most crawlers skip: a 4xx robots.txt means crawl
  freely, a 5xx or network error means stay away for now.
- **Per-host pacing.** One request at a time per host by default, a gap between them, extra room
  after slow responses, and `Retry-After` honoured on 429 and 503.
- **A resumable queue.** URLs live in SQLite, de-duplicated after normalisation. Stop the crawl, run
  it again with the same state file, and it carries on.
- **Redirects checked like links.** Redirect targets go back through the scope and robots checks, so a
  redirect can't walk the crawler off-site or into a disallowed path.
- **Small.** One dependency (`httpx`). HTML is read with the standard library parser; bring your own
  parser for heavy extraction.

```python
import asyncio
from sopan import Crawler

crawler = Crawler(max_pages=200)

@crawler.route(r"/products/\d+$")
def product(page):
    yield {"url": page.url, "title": page.html.title, "description": page.html.description}

crawler.on_item(print)
asyncio.run(crawler.run(["https://shop.example/"]))
```

## Install

```sh
pip install git+https://github.com/ryanputraa/sopan
```

Python 3.11 or newer.

## Command line

```sh
# Crawl a site and write one JSON line per page (status, title, description, canonical, link count)
sopan crawl https://example.com/ --max-pages 500 --out pages.jsonl --state example.db

# Interrupted? Run the same command again; --state keeps the queue.
sopan crawl https://example.com/ --max-pages 500 --out pages.jsonl --state example.db

# Is a URL allowed for my crawler, and what crawl-delay applies?
sopan robots https://example.com/search?q=x https://example.com/blog/ --user-agent "mybot/1.0"

# List a site's URLs from the sitemaps its robots.txt names (or /sitemap.xml)
sopan sitemap https://example.com/ --limit 5000
```

`crawl` options: `--max-depth`, `--domain` (extra allowed domains), `--include`/`--exclude` (regexes on
the URL), `--delay` (seconds per host, default 1), `--concurrency` (across hosts, default 4),
`--text` (add the visible page text), `--user-agent`. There is deliberately no option to ignore
robots.txt.

`robots` exits 3 when any URL is disallowed, so it works in scripts.

## The library

### Scope

```python
Crawler(
    allowed_domains=["example.com"],  # and its subdomains; defaults to the seeds' hosts
    include=[r"/blog/"],               # only URLs matching one of these
    exclude=[r"\?sort=", r"/tag/"],    # never URLs matching these
    max_depth=3,                       # links away from a seed
    max_pages=1000,                    # requests, including redirects and errors
)
```

### Handlers

`route(pattern)` registers a handler for successful pages whose URL matches `pattern` (a regex;
leave it out to match every page). A handler gets a `Page` and can be a plain function, a coroutine, a
generator or an async generator. What it yields or returns:

| Value | Effect |
| --- | --- |
| `dict` | An item, passed to every `on_item` sink |
| `str` | A URL to queue, resolved against the page |
| `Follow(url, priority=0)` | A URL to queue at a priority |

Links on HTML pages are followed automatically unless you pass `follow_links=False`. Either way,
links with `rel="nofollow"` and pages with a `nofollow` meta robots tag or `X-Robots-Tag` header are
not followed (`obey_nofollow=False` changes that).

A `Page` has `url`, `final_url`, `status`, `headers`, `content`, `text`, `json()`, `depth`,
`content_type` and `html`, which parses lazily into `title`, `description`, `canonical`, `lang`,
`robots`, `links` (each with `url`, `text` and `nofollow`) and the visible `text`.

`on_page(fn)` sees every response, including redirects and errors: useful for logs and audits.
[`examples/broken_links.py`](examples/broken_links.py) uses it to report broken internal links with
the pages that link to them.

### Politeness settings

| Setting | Default | Notes |
| --- | --- | --- |
| `user_agent` | `sopan/0.1 (+https://github.com/ryanputraa/sopan)` | Put your own contact URL here. Its first word is the name robots.txt groups match. |
| `delay` | `1.0` | Seconds between requests to one host. A larger `Crawl-delay` wins. |
| `per_host` | `1` | Requests in flight to one host. |
| `concurrency` | `8` | Requests in flight overall, spread across hosts. |
| `max_retries` | `2` | For 5xx, 429, 503 and network errors. |
| `backoff` | `5.0` | Seconds before the first retry, doubling each time, when there's no `Retry-After`. |
| `max_bytes` | `10 MB` | Larger bodies are cut off and marked `truncated`. |

### State

Pass `state="crawl.db"` to keep the queue on disk. Each URL's row records its depth, the page that
linked to it, attempts, the final status and a note (`robots.txt`, `HTTP 500`, `redirect to ...`),
so the file doubles as a crawl log:

```python
from sopan import Frontier
for row in Frontier("crawl.db").rows("failed"):
    print(row["url"], row["note"])
```

## How a URL is handled

1. **Normalise:** lowercase scheme and host, punycode, drop the default port and fragment, resolve `..`,
   strip `utm_*` and click-tracking parameters. Duplicates are dropped here.
2. **Scope:** domain, include/exclude, depth.
3. **robots.txt:** fetched once per origin per day; a disallowed URL is recorded as skipped.
4. **Wait for the host:** per-host slot and delay (the larger of yours and `Crawl-delay`).
5. **Fetch:** no automatic redirects; the target is queued and goes back to step 1.
6. **Status:** 2xx goes to handlers, 3xx queues the target, 429/503 backs the whole host off by
   `Retry-After`, other 5xx and network errors retry with backoff, 4xx is recorded and left.

## Examples

- [`examples/broken_links.py`](examples/broken_links.py): broken internal links and pages without a title
- [`examples/quotes.py`](examples/quotes.py): paginated scraping of quotes.toscrape.com, a site built
  for scraping practice, using `follow_links=False` and `Follow`

## Development

```sh
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check .
```

The tests run against a fake web served through `httpx.MockTransport`, so they need no network.

## License

MIT
