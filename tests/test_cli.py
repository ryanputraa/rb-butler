import io
import json

from sopan.cli import main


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
    summary = json.loads(err.splitlines()[0])
    assert summary["fetched"] == 3 and summary["queue"]["done"] == 3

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
