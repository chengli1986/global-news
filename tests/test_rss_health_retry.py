#!/usr/bin/env python3
"""rss-health-check.py: an unreachable source gets one sequential retry.

Found 2026-12-03: 纽约时报中文 timed out at the 12:05 check three days running
(10 parallel workers, 15s each) while the 12:15 news run on the same box
fetched it fine and a manual probe returned 200 in 0.03s. A network-level
failure in the parallel pass is now retried once, alone, before it counts.
Content failures (stale, empty, parse) are not retried: a re-fetch would
return the same feed.
"""
import json
import os
import importlib.util

_repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "rss_health_check_retry", os.path.join(_repo, "rss-health-check.py"))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

NAME = "纽约时报中文"
OK = {"ok": True, "error": None, "article_count": 20, "newest_age_hours": 1}


def _fail(err):
    return {"ok": False, "error": err, "article_count": 0, "newest_age_hours": None}


def _setup(tmp_path, monkeypatch, answers):
    """answers: list of results returned on successive calls for NAME."""
    config = tmp_path / "news-sources-config.json"
    config.write_text(json.dumps({"news_sources": {"rss_feeds": [
        {"name": NAME, "url": "https://cn.nytimes.com/rss.html", "keywords": [], "limit": 3},
        {"name": "Other", "url": "https://example.com/rss", "keywords": [], "limit": 3}]}},
        ensure_ascii=False), encoding="utf-8")
    (tmp_path / "rss-health.json").write_text(json.dumps(
        {NAME: {"consecutive_fails": 2, "last_check": None, "last_error": None,
                "swapped_from": None}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(_mod, "CONFIG_FILE", str(config))
    monkeypatch.setattr(_mod, "STATE_FILE", str(tmp_path / "rss-health.json"))
    monkeypatch.setattr(_mod, "LOGS_DIR", str(tmp_path))
    calls = []

    def fake(name, url, st, ma):
        calls.append(name)
        if name != NAME:
            return name, dict(OK)
        return name, dict(answers[min(calls.count(NAME), len(answers)) - 1])
    monkeypatch.setattr(_mod, "check_source", fake)
    return calls


def test_a_timeout_that_clears_on_retry_is_not_a_failure(tmp_path, monkeypatch):
    calls = _setup(tmp_path, monkeypatch, [_fail("unreachable: TimeoutError"), OK])
    results, state, _s, _r = _mod.run_checks()
    assert calls.count(NAME) == 2 and calls.count("Other") == 1
    assert results[NAME]["ok"] and results[NAME].get("retried") is True
    assert state[NAME]["consecutive_fails"] == 0


def test_a_source_unreachable_twice_still_counts(tmp_path, monkeypatch):
    calls = _setup(tmp_path, monkeypatch, [_fail("unreachable: TimeoutError"),
                                           _fail("unreachable: URLError")])
    results, state, _s, _r = _mod.run_checks()
    assert calls.count(NAME) == 2
    assert not results[NAME]["ok"] and state[NAME]["consecutive_fails"] == 3
    assert "URLError" in state[NAME]["last_error"]


def test_content_failures_are_not_retried(tmp_path, monkeypatch):
    for err in ("stale feed (newest 138h, max 72h)", "empty response", "empty feed (0 articles)"):
        calls = _setup(tmp_path, monkeypatch, [_fail(err), OK])
        results, state, _s, _r = _mod.run_checks()
        assert calls.count(NAME) == 1, err
        assert not results[NAME]["ok"] and state[NAME]["consecutive_fails"] == 3


def test_retry_happens_only_once(tmp_path, monkeypatch):
    calls = _setup(tmp_path, monkeypatch, [_fail("unreachable: TimeoutError")] * 5)
    _mod.run_checks()
    assert calls.count(NAME) == 2
