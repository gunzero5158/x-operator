"""Offline dispatch and search regressions with disposable SQLite data."""
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from twikit import errors
from nicegui.testing import User

from scripts.test_batch_delete import pages, task, target
from x_operator.adapters import factory
from x_operator.adapters.base import AuthExpired, FetchResult, NetworkError, TweetData
from x_operator.adapters.real import UnofficialXClient
from x_operator.core.error_types import UNKNOWN_SEND
from x_operator.core.scheduler import Jobs, run_startup_recovery
from x_operator.db.database import get_conn

pytest_plugins = ["nicegui.testing.user_plugin"]


@pytest.fixture
def probe(pages, monkeypatch):
    client = Mock(api_kind="x_mock")
    monkeypatch.setattr(factory, "get_client", lambda account: client)
    with get_conn() as conn:
        conn.execute("UPDATE accounts SET status='active',active_hours_start='00:00',active_hours_end='00:00' WHERE id=1")
        conn.commit()
        yield Jobs(), client, conn


def test_nurture_zero(probe):
    jobs, _, conn = probe
    for post, reply, expected in [(0, 0, (0, 0)), (1, 0, (1, 0)), (0, 6, (0, 3))]:
        conn.execute("UPDATE accounts SET daily_post_limit=?,daily_reply_limit=? WHERE id=1", (post, reply))
        account = conn.execute("SELECT * FROM accounts WHERE id=1").fetchone()
        assert jobs.guard.effective_limits(account) == expected
        for action, limit in zip(("post", "reply"), expected):
            assert jobs.guard.check_daily_limit(account, action, datetime.now(timezone.utc)).ok == bool(limit)


@pytest.mark.parametrize("reply", [False, True])
def test_uncertain_stops(probe, reply):
    jobs, client, conn = probe
    task("approved", tid=target() if reply else None)
    send = client.reply if reply else client.post
    send.side_effect = NetworkError("timeout")
    if reply:
        other = TweetData("42", "me", "one", "different", "en", datetime.now(timezone.utc), False, "1")
        client.get_user_tweets.return_value = FetchResult([other], "42", 1)
    else:
        client.get_me.side_effect = NetworkError("offline")
    for _ in range(3):
        jobs.dispatcher.tick()
    assert send.call_count == 1
    assert tuple(conn.execute("SELECT status,error_msg FROM review_queue").fetchone()) == ("failed", UNKNOWN_SEND)
    assert not conn.execute("SELECT * FROM interactions").fetchall()


def test_legacy_retry(probe):
    jobs, _, conn = probe
    task("approved")
    conn.execute("UPDATE review_queue SET retry_count=1")
    conn.commit()
    run_startup_recovery(jobs)
    assert conn.execute("SELECT status FROM review_queue").fetchone()[0] == "failed"


def test_session_error(probe):
    jobs, client, conn = probe
    adapter = UnofficialXClient.__new__(UnofficialXClient)
    adapter._err = errors
    assert not isinstance(adapter._wrap(errors.ClientTransactionError("manifest"), "reply"), AuthExpired)
    client.post.side_effect = adapter._wrap(errors.InvalidSession("logged-out page shell"), "post")
    task("approved")
    jobs.dispatcher.tick()
    assert conn.execute("SELECT status FROM accounts WHERE id=1").fetchone()[0] == "auth_error"


def test_reassess_once(probe):
    jobs, client, conn = probe
    conn.execute("UPDATE search_rules SET keyword_query='Claude',lang='en,ja',reply_mode='manual',min_llm_score=0")
    conn.execute("UPDATE search_rules SET lang='ru',min_llm_score=8 WHERE id=2")
    conn.execute("INSERT INTO search_rules(name,keyword_query,semantic_criteria,lang,reply_mode,min_llm_score) "
                 "VALUES ('third','Claude','Claude','ru','manual',0)")
    conn.commit()
    tweet = TweetData("321", "123", "author", "Claude тест", "ru", datetime.now(timezone.utc), False, None)
    client.search_recent.return_value = FetchResult([tweet], "321", 1, 1)
    jobs.search.llm.score_relevance = Mock(return_value=[dict(tweet_id="321", score=5)])
    jobs.search.match.run = Mock()
    for rid, count in [(1, 1), (2, 1), (2, 0), (3, 1), (3, 0), (1, 0)]:
        result = jobs.search.run_once(rule_ids=[rid])
        assert not result.errors and result.tweets_fetched == count, result
    assert jobs.search.llm.score_relevance.call_count == 2
    jobs.search.match.run.assert_called_once()
    assert [tuple(r) for r in conn.execute("SELECT id, source_rule_id FROM target_tweets")] == [(1, 3)]


@pytest.mark.parametrize("protection", ["queue", "ledger", "monitor"])
def test_reassessment_protects_existing_work(probe, protection):
    from x_operator.core.monitor import store_target
    _, _, conn = probe
    tid = target(source="monitor" if protection == "monitor" else "search")
    if protection == "queue":
        task("pending", tid=tid)
    if protection == "ledger":
        conn.execute("INSERT INTO interactions(account_id, action, tweet_id, author_id, sent_at) "
                     "VALUES (1,'reply','1','author','2026-01-01T00:00:00Z')")
        conn.commit()
    tweet = TweetData("1", "author", "example", "Claude тест", "ru", datetime.now(timezone.utc), False, None)
    assert store_target(tweet, "search", 2) is None
    assert conn.execute("SELECT source_rule_id FROM target_tweets").fetchone()[0] == 1


@pytest.mark.parametrize("operation", ["search_recent", "get_user_tweets"])
def test_read_auth_error(probe, operation):
    from x_operator.version import __version__
    jobs, client, conn = probe
    conn.execute("INSERT INTO watched_users(handle,x_user_id) VALUES ('watch','123')")
    conn.commit()
    getattr(client, operation).side_effect = AuthExpired("private", raw=errors.InvalidSession("cookie-private (159178 bytes, no webpack manifest)"))
    report = jobs.search.run_once(rule_ids=[1]) if operation == "search_recent" else jobs.monitor.run_once()
    msg = report.as_msg()
    assert all(k in msg for k in ("@one", "InvalidSession", __version__, operation)), msg
    assert "private" not in msg
    assert "159178 bytes" in msg and "twifork" in msg
    assert conn.execute("SELECT status FROM accounts WHERE id=1").fetchone()[0] == "auth_error"
    assert not conn.execute("SELECT newest_id_cursor FROM search_rules WHERE id=1").fetchone()[0]


def test_split_and_partial_fallback(probe, monkeypatch):
    from x_operator.llm.client import LLMTruncatedError
    jobs, _, conn = probe
    monkeypatch.setattr(type(jobs.llm), "configured", True)
    calls = []

    def score(criteria, batch, **kw):
        calls.append(len(batch))
        if len(batch) > 4 or batch[0]["tweet_id"] == "8":
            raise LLMTruncatedError("length")
        return [dict(tweet_id=r["tweet_id"], score=9) for r in batch if r["tweet_id"] != "6"]

    jobs.llm.score_relevance = score
    rule = conn.execute("SELECT * FROM search_rules WHERE id=1").fetchone()
    notes = []
    rows = jobs.search._score_batches(rule, [dict(tweet_id=str(i), text="Example tweet") for i in range(9)], False, notes)
    assert calls == [8, 4, 4, 1]
    assert len(rows) == 9 and rows["3"]["score"] == 9
    assert "IncompleteResults" in rows["6"]["reason"]
    assert "length" in rows["8"]["reason"] and "未配置 LLM" not in rows["8"]["reason"]
    assert "成功 7" in notes[0] and "降级 2" in notes[0]


@pytest.mark.parametrize("mode", ["success", "error", "concurrent"])
def test_rescore(probe, monkeypatch, mode):
    from x_operator.llm.client import LLMError
    jobs, _, conn = probe
    monkeypatch.setattr(type(jobs.llm), "configured", True)
    tid = target()
    conn.execute("UPDATE target_tweets SET llm_relevance_score=3")
    conn.commit()
    item = conn.execute("SELECT * FROM target_tweets").fetchone()

    def score(*args, **kw):
        if mode == "error":
            raise LLMError("private")
        if mode == "concurrent":
            task("pending", tid=tid)
        return [dict(tweet_id="1", score=10, reason="ok")]

    jobs.llm.score_relevance = score
    ok, detail = jobs.search.rescore(item)
    assert ok == (mode == "success") and "private" not in detail
    result = conn.execute("SELECT llm_relevance_score,process_status FROM target_tweets").fetchone()
    assert tuple(result) == ((10, "new") if ok else (3, "filtered"))
    assert conn.execute("SELECT count(*) FROM review_queue").fetchone()[0] == int(mode == "concurrent")


async def test_rescore_ui(user: User, pages):
    target()
    with get_conn() as conn:
        conn.execute("UPDATE target_tweets SET llm_relevance_score=3")
        conn.commit()
    await user.open("/targets?status=filtered")
    await user.should_see("AI 重新打分")
    user.find("AI 重新打分").click()
    await user.should_see("未配置 LLM")
