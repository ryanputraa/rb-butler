import asyncio
import gzip
import io
import json
import os
import signal
import subprocess
import sys
import time

import httpx

from rb_butler.cli import main


def run(site, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), out=out, err=err, transport=site.transport)
    return code, out.getvalue(), err.getvalue()


def test_crawl_writes_json_lines(site, tmp_path):
    site.html(
        "https://a.example/",
        '<html lang="en"><title>Home</title><meta name="description" content="d"><a href="/b">b</a></html>',
    )
    site.redirect("https://a.example/b", "/c")
    site.html("https://a.example/c", "<p>See</p><p>you</p>")
    code, out, err = run(site, "crawl", "https://a.example/", "--delay", "0", "--text")
    assert code == 0
    lines = [json.loads(line) for line in out.splitlines()]
    assert [line["url"] for line in lines] == ["https://a.example/", "https://a.example/b", "https://a.example/c"]
    assert lines[0]["title"] == "Home" and lines[0]["lang"] == "en" and lines[0]["links"] == 1
    assert lines[1]["location"] == "/c"
    assert lines[2]["text"] == "See\nyou"
    summary = json.loads(next(line for line in err.splitlines() if line.startswith("{")))
    assert summary["fetched"] == 3 and summary["queue"]["done"] == 3
    assert "robots.txt is obeyed" in err and "1 request at a time per host, 0s apart" in err

    state = tmp_path / "s.db"
    target = tmp_path / "pages.jsonl"
    code, _, err = run(
        site,
        "crawl",
        "https://a.example/",
        "--delay",
        "0",
        "--max-pages",
        "1",
        "--state",
        str(state),
        "--out",
        str(target),
    )
    assert "run the same command again" in err
    assert len(target.read_text().splitlines()) == 1


def test_robots_command(site):
    site.text("https://a.example/robots.txt", "User-agent: *\nDisallow: /private\nCrawl-delay: 3\n")
    code, out, _ = run(site, "robots", "https://a.example/public", "https://a.example/private/x")
    assert code == 3
    assert out.splitlines() == [
        "https://a.example/public\tallowed\tcrawl-delay 3s",
        "https://a.example/private/x\tdisallowed\tcrawl-delay 3s",
    ]
    assert run(site, "robots", "https://a.example/")[0] == 0
    assert run(site, "robots", "ftp://a.example/")[0] == 1


def test_robots_command_explains_its_answers(site):
    site.text("https://a.example/robots.txt", "User-agent: *\nDisallow: /private\nAllow: /private/ok\n")
    site.pages["https://b.example/robots.txt"] = httpx.Response(503)
    _, out, _ = run(
        site, "robots", "--why", "https://a.example/private/x", "https://a.example/private/ok", "https://a.example/"
    )
    assert out.splitlines() == [
        "https://a.example/private/x\tdisallowed\tline 2: Disallow: /private",
        "https://a.example/private/ok\tallowed\tline 3: Allow: /private/ok",
        "https://a.example/\tallowed\tno rule matches",
    ]
    _, out, _ = run(site, "robots", "--why", "https://b.example/", "https://c.example/")
    assert out.splitlines() == [
        "https://b.example/\tdisallowed\trobots.txt answered HTTP 503",
        "https://c.example/\tallowed\trobots.txt answered HTTP 404",
    ]


def test_sitemap_command_follows_robots_and_indexes(site):
    site.text("https://a.example/robots.txt", "Sitemap: https://a.example/index.xml\n")
    site.text(
        "https://a.example/index.xml",
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<sitemap><loc>https://a.example/s1.xml</loc></sitemap><sitemap><loc>https://a.example/s2.xml</loc></sitemap>"
        "</sitemapindex>",
        content_type="application/xml",
    )
    site.text(
        "https://a.example/s1.xml",
        "<urlset><url><loc>https://a.example/1</loc><lastmod>2026-12-01</lastmod></url>"
        "<url><loc>https://a.example/2</loc></url></urlset>",
    )
    code, out, err = run(site, "sitemap", "https://a.example/")
    assert code == 0
    assert out.splitlines() == ["https://a.example/1\t2026-12-01", "https://a.example/2"]
    assert "s2.xml: HTTP 404" in err
    _, out, _ = run(site, "sitemap", "https://a.example/s1.xml", "--limit", "1")
    assert out.splitlines() == ["https://a.example/1\t2026-12-01"]


def test_bad_input(site):
    code, _, err = run(site, "crawl", "mailto:x@example.com")
    assert code == 1 and "not an http(s) URL" in err
    code, _, err = run(site, "crawl", "https://a.example/", "--include", "(unclosed")
    assert code == 1 and "missing )" in err
    code, _, err = run(site, "sitemap", "not a url")
    assert code == 1


def test_sitemap_command_is_polite_and_survives_bad_entries(site):
    site.text("https://a.example/robots.txt", "User-agent: *\nDisallow: /private\n")
    site.text("https://b.example/robots.txt", "User-agent: *\nDisallow: /\n")
    site.text(
        "https://a.example/index.xml",
        "<sitemapindex>"
        "<sitemap><loc>/relative.xml.gz</loc></sitemap>"  # resolved against the index
        "<sitemap><loc>https://b.example/s.xml</loc></sitemap>"  # b's robots.txt applies, not a's
        "<sitemap><loc>https://a.example/private/s.xml</loc></sitemap>"
        "<sitemap><loc>https://down.example/s.xml</loc></sitemap>"
        "<sitemap><loc>mailto:x@example.com</loc></sitemap>"
        "<sitemap><loc>https://a.example/moved.txt</loc></sitemap>"
        "</sitemapindex>",
    )
    site.pages["https://a.example/relative.xml.gz"] = httpx.Response(
        200, content=gzip.compress(b"<urlset><url><loc>https://a.example/1</loc></url></urlset>")
    )
    site.redirect("https://a.example/moved.txt", "/list.txt")
    site.text("https://a.example/list.txt", "https://a.example/2\n\nhttps://a.example/3\n")

    original = site.handle

    async def handle(request):
        if request.url.host == "down.example":
            raise httpx.ConnectError("refused", request=request)
        return await original(request)

    site.handle = handle
    started = time.monotonic()
    code, out, err = run(site, "sitemap", "https://a.example/index.xml", "--delay", "0.1")
    assert code == 0
    assert out.splitlines() == ["https://a.example/1", "https://a.example/2", "https://a.example/3"]
    assert "https://b.example/s.xml: disallowed by robots.txt" in err
    assert "https://a.example/private/s.xml: disallowed by robots.txt" in err
    assert "https://down.example/s.xml: robots.txt unreachable (ConnectError)" in err
    assert "mailto:x@example.com: not an http(s) URL" in err
    assert "https://b.example/s.xml" not in site.hits
    # Four requests to a.example (index, relative, moved, list) at least 0.1 s apart.
    assert time.monotonic() - started >= 0.3


def test_sitemap_indexes_that_nest_forever_are_cut_off(site):
    for i in range(10):
        site.text(
            f"https://a.example/{i}.xml", f"<sitemapindex><sitemap><loc>/{i + 1}.xml</loc></sitemap></sitemapindex>"
        )
    code, _, err = run(site, "sitemap", "https://a.example/0.xml", "--delay", "0")
    assert code == 0
    assert "nested more than 3 deep" in err
    assert "https://a.example/5.xml" not in site.hits


def test_crawl_skips_bodies_that_are_not_html_by_default(site):
    site.html("https://a.example/", '<a href="/doc.pdf">pdf</a>')
    site.pages["https://a.example/doc.pdf"] = httpx.Response(
        200, content=b"%PDF", headers={"content-type": "application/pdf"}
    )
    _, out, _ = run(site, "crawl", "https://a.example/", "--delay", "0", "-q")
    pdf = json.loads(out.splitlines()[1])
    assert pdf["downloaded"] is False and pdf["bytes"] == 0
    _, out, _ = run(site, "crawl", "https://a.example/", "--delay", "0", "-q", "--content-type", "*/*")
    assert json.loads(out.splitlines()[1])["bytes"] == 4


def test_export_writes_the_state_file_as_json_lines(site, tmp_path):
    state = tmp_path / "s.db"
    site.html("https://a.example/", '<a href="/gone">gone</a>')
    run(site, "crawl", "https://a.example/", "--delay", "0", "-q", "--state", str(state))
    code, out, _ = run(site, "export", str(state))
    rows = [json.loads(line) for line in out.splitlines()]
    assert code == 0
    assert [(r["url"], r["state"], r["status"]) for r in rows] == [
        ("https://a.example/", "done", 200),
        ("https://a.example/gone", "done", 404),
    ]
    assert rows[1]["parent"] == "https://a.example/"
    _, out, _ = run(site, "export", str(state), "--only", "failed")
    assert out == ""
    code, _, err = run(site, "export", str(tmp_path / "missing.db"))
    assert code == 1 and "no state file" in err


def test_ctrl_c_finishes_in_flight_requests_and_keeps_the_queue(site, tmp_path):
    state = tmp_path / "s.db"
    site.latency = 0.01  # real requests wait on the network, which lets the signal in
    site.html("https://a.example/", "".join(f'<a href="/{i}">{i}</a>' for i in range(5)))
    for i in range(5):
        site.html(f"https://a.example/{i}", "")
    original = site.handle

    async def handle(request):
        response = await original(request)
        if request.url.path == "/1":
            os.kill(os.getpid(), signal.SIGINT)
        return response

    site.handle = handle
    code, out, err = run(site, "crawl", "https://a.example/", "--delay", "0", "--state", str(state), "-q")
    assert code == 130
    assert "stopping after the requests in flight" in err
    fetched = [json.loads(line)["url"] for line in out.splitlines()]
    assert "https://a.example/1" in fetched and len(fetched) < 6
    assert "URLs still queued; run the same command again" in err
    # Running it again picks up the rest and nothing twice.
    site.handle = original
    code, more, _ = run(site, "crawl", "https://a.example/", "--delay", "0", "--state", str(state), "-q")
    assert code == 0
    assert sorted(fetched + [json.loads(line)["url"] for line in more.splitlines()]) == [
        "https://a.example/",
        *(f"https://a.example/{i}" for i in range(5)),
    ]


def test_second_ctrl_c_stops_at_once(site, tmp_path):
    state = tmp_path / "s.db"
    site.html("https://a.example/", "")

    async def handle(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        os.kill(os.getpid(), signal.SIGINT)
        os.kill(os.getpid(), signal.SIGINT)
        await asyncio.sleep(30)
        return httpx.Response(200)

    site.handle = handle
    code, _, err = run(site, "crawl", "https://a.example/", "--state", str(state), "-q")
    assert code == 130
    assert "URLs that were in flight are queued again" in err
    code, out, _ = run(site, "export", str(state))
    assert json.loads(out)["state"] == "pending"


def test_truncated_pages_are_marked(site):
    site.html("https://a.example/", "x" * 20_000_000)
    _, out, _ = run(site, "crawl", "https://a.example/", "-q")
    assert json.loads(out)["truncated"] is True


def test_sitemap_reader_reports_every_kind_of_failure(site, monkeypatch):
    monkeypatch.setattr("rb_butler.sitemap.MAX_SITEMAP_BYTES", 500)
    site.text(
        "https://a.example/index.xml",
        "<sitemapindex><sitemap><loc>/big.xml</loc></sitemap><sitemap><loc>/bad.xml</loc></sitemap>"
        "<sitemap><loc>/odd-redirect</loc></sitemap><sitemap><loc>/bad-redirect</loc></sitemap>"
        "<sitemap><loc>/loop</loc></sitemap></sitemapindex>",
    )
    site.text("https://a.example/big.xml", "<urlset>" + " " * 1000 + "</urlset>")
    site.text("https://a.example/bad.xml", "<urlset><url>")
    site.redirect("https://a.example/odd-redirect", "ftp://a.example/s.xml")
    site.redirect("https://a.example/bad-redirect", "mailto:x@example.com")
    site.redirect("https://a.example/loop", "/loop?again")
    site.redirect("https://a.example/loop?again", "/loop")
    _, _, err = run(site, "sitemap", "https://a.example/index.xml", "--delay", "0")
    assert "https://a.example/big.xml: larger than 50 MB" in err
    assert "https://a.example/bad.xml: not XML" in err
    assert "https://a.example/odd-redirect: redirect to ftp://a.example/s.xml" in err
    assert "https://a.example/bad-redirect: InvalidURL" in err
    assert "https://a.example/loop: too many redirects" in err


async def test_read_sitemaps_skips_bad_start_urls_and_network_errors(site):
    from rb_butler.sitemap import read_sitemaps

    errors = []
    original = site.handle

    async def handle(request):
        if request.url.path == "/down.xml":
            raise httpx.ReadError("reset", request=request)
        return await original(request)

    site.handle = handle
    async with httpx.AsyncClient(transport=site.transport) as client:
        entries = [
            e
            async for e in read_sitemaps(
                client,
                ["ftp://a.example/s.xml", "https://a.example/down.xml"],
                user_agent="butler",
                delay=0,
                on_error=lambda url, message: errors.append((url, message)),
            )
        ]
    assert entries == []
    assert errors == [
        ("ftp://a.example/s.xml", "not an http(s) URL"),
        ("https://a.example/down.xml", "ReadError: reset"),
    ]


def test_python_dash_m():
    result = subprocess.run(
        [sys.executable, "-m", "rb_butler", "--version"], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip().startswith("butler ")


async def test_read_sitemaps_caps_a_huge_crawl_delay_at_an_hour(site):
    from rb_butler.politeness import HostGate
    from rb_butler.sitemap import read_sitemaps

    site.text("https://a.example/robots.txt", "User-agent: *\nCrawl-delay: 1000000\n")
    site.text("https://a.example/index.xml", "<sitemapindex><sitemap><loc>/s.xml</loc></sitemap></sitemapindex>")
    site.text("https://a.example/s.xml", "https://a.example/page\n")
    now = [0.0]
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    gate = HostGate(clock=lambda: now[0], sleep=sleep)
    async with httpx.AsyncClient(transport=site.transport) as client:
        sitemaps = read_sitemaps(client, ["https://a.example/index.xml"], user_agent="b", gate=gate)
        entries = [e.loc async for e in sitemaps]
    assert entries == ["https://a.example/page"]
    assert waits and max(waits) <= 3600
