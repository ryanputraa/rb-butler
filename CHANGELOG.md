# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/).

## Unreleased

- Renamed the project from sopan to Butler: distribution `rb-butler`, import package `rb_butler`,
  command `butler`, default user agent `butler/x.y`, logger `rb_butler`, repository
  github.com/ryanputraa/rb-butler.

### Fixed

- Resuming from a state file keeps the earlier run's scope. A seed that had redirected between
  `www.` and the bare domain used to leave the other spelling out of scope on the next run, and
  `run()` with no seeds followed links to any site.
- A page whose charset names a Python codec that isn't a usable character set (`hex`, `zlib`,
  `idna`, `undefined`) is decoded as UTF-8 instead of failing.
- `read_sitemaps` and `butler sitemap` cap `Crawl-delay` at an hour, as the crawler does, instead of
  waiting as long as robots.txt says.
- A `<meta charset>` naming UTF-16 or UTF-32 is read as UTF-8, as the HTML standard says, instead
  of turning an ASCII-compatible page into garbage with no links.
- An IPv6 literal in `allowed_domains` (or `--domain`) matches its URLs, written with or without
  brackets; before, `::1` matched nothing and `[::1]` was rejected.

## [0.1.0] - 2026-12-16

The first release.

### Crawling

- `Crawler`: an asyncio crawler on httpx with route handlers (plain functions, coroutines,
  generators or async generators) that yield items, URLs or `Follow(url, priority)`.
- Scope by domain (subdomains included), include/exclude regexes, link depth and a per-run request
  budget. Redirect targets go back through the scope and robots.txt checks.
- `rel="nofollow"`, robots meta tags (including ones named for this crawler) and `X-Robots-Tag`
  headers are obeyed.
- `content_types` limits which bodies are downloaded; others are recorded without reading them.
- Text is decoded using the byte-order mark, the `Content-Type` charset or a `<meta charset>`.
- `stop()` finishes the requests in flight and keeps the rest of the queue.

### Politeness

- robots.txt per RFC 9309: product-token matching of user-agent lines, merged groups, longest match
  with Allow winning ties, `*` and `$` matched in linear time, percent-encoding normalised without
  changing reserved characters, a 500 KiB limit that keeps whole lines only, up to five redirects,
  4xx meaning no restrictions, and 5xx, 429 or network errors meaning stay away and try again later.
  Files are cached for up to 24 hours.
- One request at a time per host by default (http and https on one host count as one), a delay
  between requests, `Crawl-delay` honoured, extra room after slow responses, and `Retry-After`
  honoured on 429 and 503.
- No option to ignore robots.txt.

### Queue and resume

- A SQLite frontier that de-duplicates normalised URLs and orders them by priority, depth and
  arrival. With a state file, a crawl that is stopped or killed carries on where it left off; a page
  only counts as done once its links are queued and its handlers have run.
- URL normalisation that only applies changes which can't alter the resource (RFC 3986 section 6),
  plus dropping fragments and click-tracking parameters. Hosts use IDNA 2008 like httpx.

### Command line

- `butler crawl`: one JSON line per response, resumable with `--state`, graceful on Ctrl-C and
  SIGTERM, and a summary of the politeness settings before it starts.
- `butler robots`: whether URLs are allowed, the crawl-delay, and with `--why` the deciding rule.
- `butler sitemap`: URLs from sitemaps, sitemap indexes, gzipped and plain-text sitemaps, paced per
  host and checked against each site's robots.txt.
- `butler export`: a state file's URLs, states and notes as JSON lines.

[0.1.0]: https://github.com/ryanputraa/rb-butler/releases/tag/v0.1.0
