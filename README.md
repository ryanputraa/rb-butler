# Butler

[![ci](https://github.com/ryanputraa/rb-butler/actions/workflows/ci.yml/badge.svg)](https://github.com/ryanputraa/rb-butler/actions/workflows/ci.yml)

Butler is a well-mannered async web crawler for Python. It behaves the way site owners hope
crawlers will, without you having to remember how:

- **robots.txt done properly.** RFC 9309: user-agent groups matched by product token and merged,
  longest match with `Allow` winning ties, `*` and `$` wildcards, `Crawl-delay`, and the fetch rules
  most crawlers skip: a 4xx robots.txt means crawl freely, a 5xx, 429 or network error means stay
  away and try again later. There is no switch to turn it off.
- **Per-host pacing.** One request at a time per host by default, a gap between requests, extra room
  after slow responses, and `Retry-After` honoured on 429 and 503.
- **A resumable queue.** URLs live in SQLite, de-duplicated after careful normalisation. Stop the
  crawl (or kill it), run it again with the same state file, and it carries on.
- **Redirects checked like links.** Redirect targets go back through the scope and robots checks, so
  a redirect can't walk the crawler off-site or into a disallowed path.
- **Small.** About 2,000 lines, fully typed, with httpx as its only real dependency. HTML is read with the
  standard library parser; bring your own parser for heavy extraction.

## Why polite crawling matters

A crawler that ignores robots.txt or fires requests as fast as it can costs the site owner real
money, can take small sites down, and gets your IP range blocked. Most crawling incidents aren't
malice; they're a script that forgot a delay, retried a 503 in a tight loop, or treated a robots.txt
timeout as "no rules". Butler makes the polite behaviour the default and the hard-to-forget path, so
a ten-line script behaves as well as a careful production crawler.

## Install

From GitHub (Python 3.11 or newer):

```sh
pip install git+https://github.com/ryanputraa/rb-butler
```

or download the wheel from a [release](https://github.com/ryanputraa/rb-butler/releases) and
`pip install rb_butler-*.whl`. It isn't on PyPI. The distribution is called `rb-butler`, because `butler`
was already taken as a package name; it installs the `butler` command and imports as `rb_butler`.

## Quick start

The output below is real: it comes from running the installed wheel against a throwaway site
served locally with `python -m http.server 8000`. The site has a home page linking to
`/products/` (two product pages), `/about.html`, `/private/admin.html`, a PDF and a missing page.
Its robots.txt disallows `/private/`, sets `Crawl-delay: 0.5` and names a sitemap. Point the
commands at a site you are allowed to crawl.

### From the command line

```console
$ butler robots --why http://127.0.0.1:8000/products/ http://127.0.0.1:8000/private/admin.html
http://127.0.0.1:8000/products/	allowed	crawl-delay 0.5s	no rule matches
http://127.0.0.1:8000/private/admin.html	disallowed	crawl-delay 0.5s	line 2: Disallow: /private/

$ butler sitemap http://127.0.0.1:8000/
http://127.0.0.1:8000/	2026-12-01
http://127.0.0.1:8000/about.html
http://127.0.0.1:8000/products/gayo.html

$ butler crawl http://127.0.0.1:8000/ --max-pages 4 --state shop.db --out pages.jsonl \
    --user-agent "kopibot/1.0 (+https://example.com/contact)"
butler 0.1.0: crawling as 'kopibot/1.0 (+https://example.com/contact)'
  robots.txt is obeyed, with its Crawl-delay; 429 and 503 back off by Retry-After
  1 request at a time per host, 1s apart
  at most 4 requests this run; queue kept in shop.db
{"fetched": 4, "items": 0, "statuses": {"200": 4}, "blocked_by_robots": 1, "out_of_scope": 0, "errors": 0, "elapsed": 3.081, "queue": {"pending": 3, "in_progress": 0, "done": 4, "failed": 0, "skipped": 1}}
3 URLs still queued; run the same command again to continue.

$ butler crawl http://127.0.0.1:8000/ --max-pages 4 --state shop.db --out pages.jsonl \
    --user-agent "kopibot/1.0 (+https://example.com/contact)" -q
{"fetched": 3, "items": 0, "statuses": {"200": 2, "404": 1}, "blocked_by_robots": 0, "out_of_scope": 0, "errors": 0, "elapsed": 2.106, "queue": {"pending": 0, "in_progress": 0, "done": 7, "failed": 0, "skipped": 1}}

$ head -1 pages.jsonl
{"url": "http://127.0.0.1:8000/", "status": 200, "depth": 0, "content_type": "text/html", "bytes": 373, "fetched_at": "2026-12-16T20:33:37Z", "title": "Kopi Shop", "description": "A tiny shop for testing Butler", "canonical": null, "lang": "en", "links": 5, "noindex": false}

$ butler export shop.db --only skipped
{"url": "http://127.0.0.1:8000/private/admin.html", "depth": 1, "state": "skipped", "attempts": 0, "status": null, "note": "robots.txt", "parent": "http://127.0.0.1:8000/", "updated_at": 1797453219.2998738}
```

The first run stopped at its budget of four requests, one second apart; the second picked up the
three queued URLs. `/private/admin.html` was never requested, and the PDF was recorded without its
body being downloaded (the CLI fetches HTML only unless you pass `--content-type`).

### From Python

```python
import asyncio

import rb_butler as butler

crawler = butler.Crawler(user_agent="kopibot/1.0 (+https://example.com/contact)", max_pages=50)


@crawler.route(r"/products/[^/]+\.html$")
def product(page):
    yield {"url": page.url, "title": page.html.title}


crawler.on_item(print)
stats = asyncio.run(crawler.run(["http://127.0.0.1:8000/"]))
print(stats.as_dict())
```

```console
$ python quickstart.py
{'url': 'http://127.0.0.1:8000/products/gayo.html', 'title': 'Kopi gayo'}
{'url': 'http://127.0.0.1:8000/products/toraja.html', 'title': 'Kopi toraja'}
{'fetched': 7, 'items': 2, 'statuses': {200: 6, 404: 1}, 'blocked_by_robots': 1, 'out_of_scope': 0, 'errors': 0, 'elapsed': 6.087}
```

## Handlers

`crawler.route(pattern)` registers a handler for successful (2xx) pages whose URL matches `pattern`
(a regex searched in the URL; leave it out to match every page). A handler gets a `Page` and can be
a plain function, a coroutine, a generator or an async generator. What it returns or yields:

| Value | Effect |
| --- | --- |
| `dict` | An item, passed to every `on_item` sink |
| `str` | A URL to queue, resolved against the page |
| `Follow(url, priority=0)` | A URL to queue at a priority (higher goes first) |
| `None` | Nothing |

URLs from handlers go through the same scope, depth and robots.txt checks as links.

```python
import re

import rb_butler as butler

crawler = butler.Crawler(follow_links=False)  # only follow what handlers ask for


@crawler.route(r"/list\?page=\d+$")
async def listing(page):
    for href in re.findall(r'href="(/item/\d+)"', page.text):
        yield butler.Follow(href, priority=1)  # items before the next listing page
    if match := re.search(r'<a rel="next" href="([^"]+)"', page.text):
        yield match.group(1)


@crawler.route(r"/item/\d+$")
def item(page):
    return {"url": page.url, "title": page.html.title}


@crawler.on_item
async def save(item):
    print(item)  # or write to a file or database; awaited before the crawl moves on
```

Links on HTML pages are followed automatically unless you pass `follow_links=False`. Either way,
links with `rel="nofollow"` and pages with a `nofollow` robots meta tag (`robots` or one named for
your crawler's product token) or `X-Robots-Tag` header are not followed; `obey_nofollow=False`
changes that.

`crawler.on_page(fn)` sees every response, including redirects, errors and bodies that weren't
downloaded: useful for logs and audits. [`examples/broken_links.py`](examples/broken_links.py) uses
it to report broken internal links with the pages that link to them.

A handler that raises marks that page failed (with the exception in its note) and the crawl goes on.
Call `crawler.stop()` from anywhere, a handler included, to finish the requests in flight and return.

### Page

| Attribute | |
| --- | --- |
| `url`, `final_url` | The URL requested (normalised) |
| `status`, `headers` | The response status and headers (`httpx.Headers`) |
| `content` | The body as bytes, at most `max_bytes` |
| `text`, `encoding` | The body decoded using a byte-order mark, the `Content-Type` charset or a `<meta charset>`, else UTF-8 |
| `json()` | The body parsed as JSON |
| `content_type`, `is_html` | The media type without parameters |
| `html` | Parsed lazily: `title`, `description`, `canonical`, `lang`, `robots`, `links` (each with `url`, `text` and `nofollow`), visible `text`, `noindex`, `nofollow` |
| `robots`, `nofollow` | Directives for this crawler from robots meta tags and `X-Robots-Tag` |
| `depth` | Links away from a seed |
| `truncated`, `discarded` | Cut off at `max_bytes`; not downloaded because of `content_types` |

## How a URL is handled

1. **Normalise:** lowercase scheme and host, IDNA 2008 punycode (as httpx uses), drop the default
   port, the fragment and an empty `?`, resolve `.` and `..`, write percent-escapes one way (`%7e`
   becomes `~`, but `%2F` stays `%2F`), and drop `utm_*` and click-tracking parameters. Nothing that
   could change which resource a URL names is touched: `//` in a path, the order and spelling of the
   remaining query parameters, and `+` versus `%20` all stay. Duplicates are dropped here.
2. **Scope:** domain (subdomains included), include/exclude regexes, depth, and a 2,048-character
   limit on URLs, which in practice only generated traps exceed.
3. **robots.txt:** fetched once per origin per day; a disallowed URL is recorded as skipped.
4. **Wait for the host:** per-host slot and delay (the larger of yours and `Crawl-delay`).
5. **Fetch:** no automatic redirects; a redirect's target is queued and goes back to step 1.
6. **Status:** 2xx goes to handlers; a redirect queues its target; 429 and 503 back the whole host
   off by `Retry-After` and retry; other 5xx and network errors retry with exponential backoff; other
   responses are recorded and left alone.
7. **Done:** only after its links are queued and its handlers have run, so a crash never loses them.

## robots.txt behaviour

| Situation | What Butler does |
| --- | --- |
| 2xx | Parsed. Only the first 500 KiB counts, and only whole lines of it, so a rule cut in half can't change meaning. |
| Redirects | Followed up to five hops, to any host; the rules found apply to the original origin. More than five counts as unavailable. |
| 4xx other than 429 (missing) | Unavailable: no restrictions, as RFC 9309 says. |
| 429, 5xx, network error, timeout | Unreachable: nothing on that origin is fetched. robots.txt is tried again after 15 minutes, and the URLs waiting for it are retried then rather than skipped, failing after `max_retries`. |
| Which group applies | `User-agent` lines are reduced to their product token (`Butler/1.0 (+info)` is `butler`) and compared case-insensitively with yours, the first word of your user agent. Every group naming you applies, merged. If none does, the `*` groups apply. |
| Which rule wins | The longest matching pattern. Between an `Allow` and a `Disallow` of the same length, `Allow`. No matching rule means allowed. |
| Wildcards | `*` matches any run of characters; `$` at the end anchors the end. Matching is linear-time, so a hostile file can't stall the crawler. |
| Encoding | Paths and patterns are compared in one form: escapes of unreserved characters decoded, other escapes upper-cased, non-ASCII encoded as UTF-8. Reserved characters keep their meaning: `%2F` doesn't match `/`. |
| `Crawl-delay` | The larger of it and your `delay`, capped at an hour. Nonsense values are ignored. |
| `/robots.txt` itself | Always allowed. |
| `Sitemap` lines | Collected; `butler sitemap` starts from them. |
| Cache | 24 hours per origin (scheme, host and port), as RFC 9309 asks. |

## Configuration

Everything is a keyword argument to `Crawler`:

| Setting | Default | Notes |
| --- | --- | --- |
| `user_agent` | `butler/0.1.0 (+https://github.com/ryanputraa/rb-butler)` | Put your crawler's name and a contact URL here. Its first word is the name robots.txt groups match. |
| `allowed_domains` | the seeds' hosts | Each with its subdomains. A seed that redirects between `www.` and the bare domain keeps both in scope. |
| `include`, `exclude` | none | Regexes searched in the URL. |
| `max_depth` | no limit | Links away from a seed; redirects don't add depth. |
| `max_pages` | no limit | Requests per `run()`, including redirects and errors, not robots.txt skips. |
| `follow_links`, `obey_nofollow` | `True`, `True` | See [Handlers](#handlers). |
| `content_types` | everything | Media types whose bodies are downloaded, with wildcards: `["text/html", "application/*"]`. |
| `delay` | `1.0` | Seconds between requests to one host. A larger `Crawl-delay` wins. |
| `per_host` | `1` | Requests in flight to one host. `http://` and `https://` on one host share it. |
| `concurrency` | `8` | Requests in flight overall, spread across hosts. |
| `timeout` | `30.0` | Seconds for a whole response, body included. |
| `max_bytes` | `10 MB` | Larger bodies are cut off and marked `truncated`. |
| `max_retries` | `2` | For 5xx, 429, network errors, timeouts and an unreachable robots.txt. |
| `backoff` | `5.0` | Seconds before the first retry, doubling each time, when there's no `Retry-After`. |
| `state` | in memory | A path for a SQLite state file, or a `Frontier`. |
| `transport` | httpx's | An `httpx.AsyncBaseTransport`, for tests (`httpx.MockTransport`) or custom networking. |

`Crawler` is also a context manager that closes its state file.

## Command line

```text
butler crawl URL... [options]      crawl and write one JSON line per response
butler robots URL... [--why]       is each URL allowed for your user agent, and why
butler sitemap URL [--limit N]     list URLs from a sitemap, or from the sitemaps a site's robots.txt names
butler export STATE [--only S]     write the URLs in a state file as JSON lines
```

`crawl` options:

| Option | Default | |
| --- | --- | --- |
| `-o`, `--out FILE` | stdout | Append JSON lines here. |
| `--state FILE` | none | SQLite queue; run the same command again to resume. |
| `--max-pages N` | 100 | Requests in this run. |
| `--max-depth N` | no limit | Links away from the seeds. |
| `--domain D` | the seeds' hosts | Allowed domain; repeat for more. |
| `--include RE`, `--exclude RE` | none | Repeatable. |
| `--content-type T` | HTML only | Download bodies of this type too (`application/pdf`, `text/*`, `*/*`). |
| `--delay S` | 1 | Seconds between requests to one host. |
| `--concurrency N` | 4 | Requests in flight across hosts. |
| `--timeout S` | 30 | Seconds for a whole response. |
| `--user-agent UA` | Butler's | Name your crawler and a contact URL. |
| `--text` | off | Add the visible page text to each line. |
| `-q`, `--quiet` | off | Don't print the settings at the start. |

Each line has `url`, `status`, `depth`, `content_type`, `bytes` and `fetched_at`; HTML pages add
`title`, `description`, `canonical`, `lang`, `links` and `noindex`; redirects add `location`. The
summary goes to stderr. `sitemap` also takes `--delay` and `--user-agent`; `robots` takes
`--user-agent`. `-v` logs every request.

Exit codes: 0 done, 1 bad input, 3 `robots` found a disallowed URL, 130 interrupted.

## Resume and stopping

With `state="crawl.db"` (or `--state crawl.db`) the queue is kept on disk. Each URL's row records its
depth, the page that linked to it, attempts, the final status and a note (`robots.txt`, `HTTP 500`,
`redirect to ...`, `not downloaded: application/pdf`), so the file doubles as a crawl log:

```python
import rb_butler as butler

with butler.Frontier("crawl.db") as frontier:
    for row in frontier.rows("failed"):
        print(row["url"], row["note"])
```

- **Ctrl-C or SIGTERM** stops after the requests in flight; a second Ctrl-C stops at once. Either
  way the queue is kept, and URLs that were in flight go back into it.
- **A crash or `kill -9`** leaves URLs marked in progress; the next run puts them back. Pages are
  marked done only after their links are queued and handlers have run, so nothing is lost, but a
  page in flight at the crash is fetched again and may appear twice in an output file.
- **Running again** with the same state file continues the queue. Seeds that were already crawled
  aren't crawled again; delete the file to start over. `max_pages` is a budget per run.
- One crawler should use a state file at a time. Reading it while a crawl runs is fine.

## Sitemaps

```python
import asyncio

import httpx

import rb_butler as butler


async def main():
    async with httpx.AsyncClient() as client:
        async for entry in butler.read_sitemaps(client, ["https://example.com/sitemap.xml"], user_agent="kopibot/1.0"):
            print(entry.loc, entry.lastmod)


asyncio.run(main())
```

`read_sitemaps` handles `<urlset>`, `<sitemapindex>`, gzip and plain-text sitemaps, checks each file
against its own site's robots.txt, spaces requests per host, caps files at 50 MB and refuses DTDs.
To crawl from a sitemap, pass its URLs as seeds.

## Using it responsibly

robots.txt is a request about automated access, not a grant of permission. A path that robots.txt
allows can still be covered by the site's terms of service, by copyright, or by privacy and data
protection law, and those apply to you whatever Butler does. Before crawling a site:

- read its terms, and prefer an official API or data export when there is one;
- identify yourself with a `user_agent` that names your crawler and gives a way to reach you;
- keep the defaults or slow down further, crawl only what you need, and stop if the owner asks;
- be careful with personal data, and don't use a crawl to get around logins, paywalls or blocks.

This is not legal advice; if you aren't sure, ask the site owner or a lawyer.

## FAQ and limitations

- **JavaScript?** No: Butler reads the HTML the server sends. Pages built in the browser need a
  headless browser.
- **Can I ignore robots.txt?** Not through Butler.
- **Big crawls?** Use a state file: the in-memory queue keeps every URL in RAM. One process drives
  one state file; there is no distributed mode.
- **Pacing per IP?** Pacing is per host name. Several host names on one server are paced separately,
  and robots.txt requests (one per origin per day) don't wait for the host's turn.
- **Caching?** No conditional requests (`ETag`, `If-Modified-Since`) yet.
- **Custom headers, cookies, proxies?** Cookies persist for a run; proxies come from the usual
  environment variables (httpx's `trust_env`). Pass a `transport` for anything lower-level.
- **Parsing?** `page.html` covers titles, meta tags, canonical links, links and visible text. For
  anything more, feed `page.text` to the parser you like.

**Compared with Scrapy:** Scrapy is far more complete (middlewares, pipelines, feed exports, a big
ecosystem); Butler is a small asyncio library whose polite defaults can't be forgotten, for when a
crawl should be a few lines of code.

## Examples

- [`examples/broken_links.py`](examples/broken_links.py): broken internal links and pages without a
  title.
- [`examples/quotes.py`](examples/quotes.py): paginated scraping of quotes.toscrape.com, a site built
  for scraping practice, using `follow_links=False` and `Follow`.

## Development

```sh
pip install -e ".[dev]"
pytest --cov            # offline: the tests serve a fake web through httpx.MockTransport
ruff check . && ruff format --check .
mypy                    # --strict
python -m build
```

Releases: bump `src/rb_butler/_version.py`, add a section to `CHANGELOG.md`, and push a `vX.Y.Z` tag.
The release workflow builds the sdist and wheel and attaches them to a GitHub release.

## License

MIT. See [LICENSE](LICENSE).
