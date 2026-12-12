from sopan.html import parse_html

PAGE = """<!doctype html>
<html lang="id">
<head>
  <title>  Toko   Kopi </title>
  <meta name="description" content="Kopi Nusantara">
  <meta name="robots" content="noindex">
  <meta name="sopan" content="nofollow">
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
    doc = parse_html(PAGE, "https://example.com/index.html", "sopan")
    assert doc.title == "Toko Kopi"
    assert doc.description == "Kopi Nusantara"
    assert doc.lang == "id"
    assert doc.canonical == "https://example.com/kopi"  # before <base>, so against the page URL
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
    doc = parse_html('<meta name="otherbot" content="noindex,nofollow"><a href="/a">a</a>', "https://e.com/", "sopan")
    assert not doc.nofollow
    assert doc.links[0].url == "https://e.com/a"


def test_tolerates_broken_markup():
    doc = parse_html("<title>Half<p><a href='/x'>unclosed", "https://e.com/")
    assert doc.links == []  # the anchor never closed, so it never finished
    assert parse_html("<a href=/y>ok</a><a>no href</a>", "https://e.com/").links[0].url == "https://e.com/y"
