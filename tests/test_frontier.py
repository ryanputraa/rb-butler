import sqlite3

import pytest

from rb_butler.frontier import MAX_BOUND_HOSTS, Frontier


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
    assert f.claim(["a.example"]).url == "https://b.example/1"
    assert f.claim(["a.example", "b.example"]) is None


def test_claim_looks_past_busy_hosts_and_future_retries():
    now = [100.0]
    f = Frontier(clock=lambda: now[0])
    for i in range(50):
        f.add(f"https://a.example/{i}", 0)
    f.add("https://b.example/later", 0)
    f.retry_later("https://b.example/later", 200.0, "HTTP 503")
    f.add("https://c.example/low", 9)
    # b has work but none of it is ready, so c is next even though it sorts last.
    assert f.claim(["a.example"]).url == "https://c.example/low"
    assert f.claim(["a.example"]) is None
    now[0] = 201
    assert f.claim(["a.example"]).url == "https://b.example/later"


def test_claim_with_more_busy_hosts_than_sql_parameters():
    f = Frontier()
    busy = {f"h{i}.example" for i in range(MAX_BOUND_HOSTS + 100)}
    for host in sorted(busy)[:20]:
        f.add(f"https://{host}/", 0)
    f.add("https://free.example/", 3)
    assert f.claim(busy).url == "https://free.example/"
    assert f.claim(busy) is None
    assert f.claim(sorted(busy)[1:]).url == "https://h0.example/"


def test_hosts_not_origins_are_excluded():
    # http, https and other ports of one host are one server, so a busy host excludes them all.
    f = Frontier()
    f.add("http://a.example/1", 0)
    f.add("https://a.example:8443/2", 0)
    assert f.claim(["a.example"]) is None


def test_release_hands_back_without_counting_an_attempt():
    f = Frontier()
    f.add("https://a.example/", 0)
    entry = f.claim()
    f.release(entry.url)
    assert f.stats()["pending"] == 1
    assert f.claim().attempts == 1
    f.done("https://a.example/", 200)
    f.release("https://a.example/")  # only in-progress URLs go back
    assert f.stats()["done"] == 1


def test_transactions_commit_once_and_roll_back_on_error():
    f = Frontier()
    with pytest.raises(RuntimeError), f.transaction():
        f.add("https://a.example/1", 0)
        with f.transaction():
            f.add("https://a.example/2", 0)
        raise RuntimeError
    assert f.pending() == 0
    assert f.add_many(["https://a.example/1", "https://a.example/1", "https://a.example/2"], 0) == 2


def test_rows_and_context_manager(tmp_path):
    with Frontier(tmp_path / "s.db", clock=lambda: 5.0) as f:
        f.add("https://a.example/", 0)
        f.skip("https://a.example/", "robots.txt")
        assert f.rows() == [
            {
                "url": "https://a.example/",
                "depth": 0,
                "state": "skipped",
                "attempts": 0,
                "status": None,
                "note": "robots.txt",
                "parent": None,
                "updated_at": 5.0,
            }
        ]
        assert list(f.iter_rows("pending")) == []
        assert f.next_ready_at() is None


def test_opens_state_files_from_before_per_host_pacing(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE urls (url TEXT PRIMARY KEY, origin TEXT NOT NULL, depth INTEGER NOT NULL,"
        " priority INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'pending',"
        " attempts INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0, parent TEXT,"
        " status INTEGER, note TEXT, seq INTEGER NOT NULL, updated_at REAL NOT NULL);"
        "INSERT INTO urls (url, origin, depth, seq, updated_at)"
        " VALUES ('https://a.example:8443/x', 'https://a.example:8443', 0, 1, 0);"
    )
    db.commit()
    db.close()
    with Frontier(path) as f:
        assert f.claim(["a.example"]) is None
        assert f.claim().url == "https://a.example:8443/x"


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
