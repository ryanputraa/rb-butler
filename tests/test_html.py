from rb_butler.html import parse_html

PAGE = """<!doctype html>
<html lang="id">
<head>
  <title>  Toko   Kopi </title>
  <meta name="description" content="Kopi Nusantara">
  <meta name="robots" content="noindex">
  <meta name="butler" content="nofollow">
  <link rel="canonical" href="/kopi">
  <base href="https://example.com/shop/">
  <style>body { color: red }</style>
  <script>var tracking = 1;</script>
</head>
<body>
  <h1>Kopi</h1>
  <p>Arabika <a href="arabika?utm_source=nav">Gayo</a> dan <a href="/robusta" rel="nofollow sponsored">Robusta</a>.</p>
  <a href="mailto:toko@example.com">Email</a>
  <a href="https://other.example/x#top">Elsewhere</a>
  <map><area href="/peta" alt="Peta"></map>
</body>
</html>"""


def test_reads_what_a_crawler_needs():
    doc = parse_html(PAGE, "https://example.com/index.html", "butler")
    assert doc.title == "Toko Kopi"
    assert doc.description == "Kopi Nusantara"
    assert doc.lang == "id"
    assert doc.canonical == "https://example.com/kopi"
    assert doc.noindex and doc.nofollow
    assert [(link.url, link.text, link.nofollow) for link in doc.links] == [
        ("https://example.com/shop/arabika", "Gayo", False),
        ("https://example.com/robusta", "Robusta", True),
        ("https://other.example/x", "Elsewhere", False),
        ("https://example.com/peta", "Peta", False),
    ]
    assert "tracking" not in doc.text and "color" not in doc.text
    assert doc.text.splitlines()[:2] == ["Kopi", "Arabika Gayo dan Robusta."]


def test_meta_for_another_bot_does_not_apply():
    doc = parse_html('<meta name="otherbot" content="noindex,nofollow"><a href="/a">a</a>', "https://e.com/", "butler")
    assert not doc.nofollow
    assert doc.links[0].url == "https://e.com/a"


def test_tolerates_broken_markup():
    assert parse_html("<a href=/y>ok</a><a>no href</a>", "https://e.com/").links[0].url == "https://e.com/y"
    # An <a> left open still links somewhere, whether the page ends or another <a> starts.
    doc = parse_html("<p><a href=/one>one<a href=/two>two", "https://e.com/")
    assert [(link.url, link.text) for link in doc.links] == [("https://e.com/one", "one"), ("https://e.com/two", "two")]


def test_meta_without_a_name_is_not_robots_meta():
    # With no agent token, <meta property=...> has name "" and used to be read as robots meta.
    doc = parse_html(
        '<meta property="og:type" content="none"><meta charset="utf-8"><a href="/a">a</a>', "https://e.com/"
    )
    assert doc.robots == frozenset()
    assert not doc.nofollow


def test_svg_titles_are_not_the_page_title():
    doc = parse_html("<svg><title>menu icon</title></svg><title>Real</title><title>Second</title>", "https://e.com/")
    assert doc.title == "Real"


def test_base_applies_to_urls_before_it():
    doc = parse_html(
        '<link rel="canonical" href="page"><base href="https://cdn.example/docs/"><a href="next">n</a>',
        "https://e.com/a/b",
    )
    assert doc.canonical == "https://cdn.example/docs/page"
    assert doc.links[0].url == "https://cdn.example/docs/next"


def test_relative_base_and_bad_hrefs():
    doc = parse_html(
        '<base href="/v2/"><a href="x">x</a><a href="http://[::1">bad</a><a href="">self</a>', "https://e.com/a"
    )
    assert [link.url for link in doc.links] == ["https://e.com/v2/x"]


def test_a_title_left_open_runs_to_the_end():
    assert parse_html("<title>  Only   a title", "https://e.com/").title == "Only a title"
