from sopan.frontier import Frontier


def test_dedupes_and_orders():
    f = Frontier()
    assert f.add("https://a.example/1", 1)
    assert not f.add("https://a.example/1", 0)
    f.add("https://a.example/0", 0)
    f.add("https://a.example/urgent", 3, priority=5)
    assert f.claim().url == "https://a.example/urgent"
    assert f.claim().url == "https://a.example/0"
    assert f.claim().url == "https://a.example/1"
    assert f.claim() is None
    assert f.stats()["in_progress"] == 3


def test_claim_skips_busy_hosts():
    f = Frontier()
    f.add("https://a.example/1", 0)
    f.add("https://a.example/2", 0)
    f.add("https://b.example/1", 0)
    assert f.claim(["https://a.example"]).url == "https://b.example/1"
    assert f.claim(["https://a.example", "https://b.example"]) is None


def test_retries_wait_their_turn():
    now = [100.0]
    f = Frontier(clock=lambda: now[0])
    f.add("https://a.example/", 0)
    entry = f.claim()
    assert entry.attempts == 1
    f.retry_later(entry.url, 130.0, "HTTP 503", 503)
    assert f.claim() is None
    assert f.next_ready_at() == 130.0
    now[0] = 131
    again = f.claim()
    assert again.attempts == 2
    f.fail(again.url, "HTTP 503", 503)
    assert f.rows("failed")[0]["note"] == "HTTP 503"


def test_resume_after_a_crash(tmp_path):
    path = tmp_path / "crawl.db"
    f = Frontier(path)
    f.add_many(["https://a.example/1", "https://a.example/2"], 0)
    f.claim()
    f.close()

    g = Frontier(path)
    assert g.resume() == 1
    assert g.pending() == 2
    assert g.seen("https://a.example/1")
    g.add("https://a.example/3", 0)
    assert [r["url"] for r in g.rows()] == ["https://a.example/1", "https://a.example/2", "https://a.example/3"]
