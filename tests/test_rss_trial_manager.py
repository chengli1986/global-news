#!/usr/bin/env python3
"""Tests for rss-trial-manager.py"""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import rss_registry as _reg

# Module file uses hyphens; load by path
import importlib.util
spec = importlib.util.spec_from_file_location(
    "rss_trial_manager",
    os.path.join(REPO_DIR, "rss-trial-manager.py"),
)
tm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tm)


# ── helpers ───────────────────────────────────────────────────────────────────

def make_candidate(name="Test Feed", url="https://example.com/rss", score=0.90):
    return {
        "name": name,
        "url": url,
        "language": "en",
        "category": "tech_ai",
        "scores": {"final": score, "authority": 0.8, "uniqueness": 0.8},
        "status": "discovered",
    }


def make_registry(sources=None):
    return {"version": 1, "sources": sources or []}


# ── get_promotable (via rss_registry) ─────────────────────────────────────────

class TestGetPromotableCandidates(unittest.TestCase):

    def _write_registry(self, tmp_dir, sources):
        path = os.path.join(tmp_dir, "rss-registry.json")
        with open(path, "w") as f:
            json.dump({"version": 1, "sources": sources}, f)
        return path

    def test_returns_candidates_above_threshold(self):
        with tempfile.TemporaryDirectory() as d:
            reg_path = self._write_registry(d, [
                make_candidate("A", score=0.95),
                make_candidate("B", score=0.80),  # below threshold (PROMOTE_THRESHOLD=0.90)
                make_candidate("C", score=0.92),
            ])
            registry = _reg.load_registry(reg_path)
            result = _reg.get_promotable(registry, tm.PROMOTE_THRESHOLD)
        names = [c["name"] for c in result]
        self.assertIn("A", names)
        self.assertIn("C", names)
        self.assertNotIn("B", names)

    def test_excludes_already_tried(self):
        with tempfile.TemporaryDirectory() as d:
            # Source that has been trialed before (has trial block → excluded)
            tried = {**make_candidate("A", url="https://a.com/rss", score=0.90),
                     "trial": {"start_date": "2026-01-01", "end_date": "2026-01-04"}}
            reg_path = self._write_registry(d, [tried])
            registry = _reg.load_registry(reg_path)
            result = _reg.get_promotable(registry, tm.PROMOTE_THRESHOLD)
        self.assertEqual(result, [])

    def test_excludes_active_trial(self):
        with tempfile.TemporaryDirectory() as d:
            # Source currently in trialing status (has trial block → excluded)
            trialing = {**make_candidate("A", url="https://a.com/rss", score=0.90),
                        "status": "trialing",
                        "trial": {"start_date": "2026-04-18", "end_date": None}}
            reg_path = self._write_registry(d, [trialing])
            registry = _reg.load_registry(reg_path)
            result = _reg.get_promotable(registry, tm.PROMOTE_THRESHOLD)
        self.assertEqual(result, [])

    def test_sorted_by_score_desc(self):
        with tempfile.TemporaryDirectory() as d:
            reg_path = self._write_registry(d, [
                make_candidate("Low",  score=0.90),
                make_candidate("High", score=0.98),
                make_candidate("Mid",  score=0.93),
            ])
            registry = _reg.load_registry(reg_path)
            result = _reg.get_promotable(registry, tm.PROMOTE_THRESHOLD)
        self.assertEqual(result[0]["name"], "High")
        self.assertEqual(result[-1]["name"], "Low")


# ── news-sources-config management ───────────────────────────────────────────

class TestConfigManagement(unittest.TestCase):

    def _write_config(self, tmp_dir, feeds=None):
        path = os.path.join(tmp_dir, "news-sources-config.json")
        config = {"news_sources": {"rss_feeds": feeds or [], "sina_api": [], "hn_api": []}}
        with open(path, "w") as f:
            json.dump(config, f)
        return path

    def test_add_trial_to_config(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._write_config(d)
            candidate = make_candidate("ProPublica", url="https://pp.org/rss")
            tuning = os.path.join(d, "digest-tuning.json")
            with open(tuning, "w") as f:
                json.dump({"source_tiers": {"standard": [], "commodity": []}}, f)
            # 准入现在也写 digest-tuning.json，不隔离就会改到真实生产配置
            with patch.object(tm, "SOURCES_FILE", cfg), \
                 patch.object(_reg, "TUNING_FILE", tuning):
                tm.add_trial_to_config(candidate)
            with open(cfg) as f:
                config = json.load(f)
        feeds = config["news_sources"]["rss_feeds"]
        self.assertEqual(len(feeds), 1)
        self.assertEqual(feeds[0]["name"], "ProPublica")
        self.assertTrue(feeds[0]["trial"])
        self.assertEqual(feeds[0]["limit"], 3)

    def test_remove_trial_from_config(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._write_config(d, feeds=[
                {"name": "Existing", "url": "https://ex.com/rss", "keywords": [], "limit": 3},
                {"name": "ProPublica", "url": "https://pp.org/rss", "keywords": [], "limit": 3, "trial": True},
            ])
            tuning = os.path.join(d, "digest-tuning.json")
            with open(tuning, "w") as f:
                json.dump({"source_tiers": {"standard": [], "commodity": ["ProPublica"]}}, f)
            # 出池现在也清 tier，不隔离就会改到真实生产配置
            with patch.object(tm, "SOURCES_FILE", cfg), \
                 patch.object(_reg, "TUNING_FILE", tuning):
                removed = tm.remove_trial_from_config("ProPublica")
            with open(cfg) as f:
                config = json.load(f)
        self.assertTrue(removed)
        feeds = config["news_sources"]["rss_feeds"]
        self.assertEqual(len(feeds), 1)
        self.assertEqual(feeds[0]["name"], "Existing")

    def test_graduate_removes_trial_flag(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._write_config(d, feeds=[
                {"name": "ProPublica", "url": "https://pp.org/rss", "keywords": [], "limit": 3, "trial": True},
            ])
            tuning = os.path.join(d, "digest-tuning.json")
            with open(tuning, "w") as f:
                json.dump({"source_tiers": {"standard": []}}, f)
            with patch.object(tm, "SOURCES_FILE", cfg), \
                 patch.object(_reg, "TUNING_FILE", tuning):
                graduated = tm.graduate_trial_in_config("ProPublica")
            with open(cfg) as f:
                config = json.load(f)
            with open(tuning) as f:
                tuning_data = json.load(f)
        self.assertTrue(graduated)
        feed = config["news_sources"]["rss_feeds"][0]
        self.assertNotIn("trial", feed)
        self.assertEqual(feed["name"], "ProPublica")
        # Verify auto-tier side-effect: graduated source got added to default tier
        self.assertIn("ProPublica", tuning_data["source_tiers"]["standard"])


# ── aggregate_today_stats ─────────────────────────────────────────────────────

class TestAggregateStats(unittest.TestCase):

    def test_sums_todays_entries(self):
        today = tm._today()
        entries = [
            json.dumps({"ts": f"{today}T08:00:00+08:00", "source": "ProPublica", "fetched": 5, "selected": 5}),
            json.dumps({"ts": f"{today}T16:00:00+08:00", "source": "ProPublica", "fetched": 3, "selected": 3}),
            json.dumps({"ts": f"{today}T08:00:00+08:00", "source": "OtherSource", "fetched": 9, "selected": 9}),
        ]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write("\n".join(entries) + "\n")
            log_path = f.name
        try:
            with patch.object(tm, "TRIAL_LOG_FILE", log_path):
                stats = tm.aggregate_today_stats("ProPublica")
        finally:
            os.unlink(log_path)
        self.assertEqual(stats["fetched"], 8)
        self.assertEqual(stats["date"], today)

    def test_ignores_other_days(self):
        entries = [
            json.dumps({"ts": "2026-01-01T08:00:00+08:00", "source": "ProPublica", "fetched": 99, "selected": 99}),
        ]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write("\n".join(entries) + "\n")
            log_path = f.name
        try:
            with patch.object(tm, "TRIAL_LOG_FILE", log_path):
                stats = tm.aggregate_today_stats("ProPublica")
        finally:
            os.unlink(log_path)
        self.assertEqual(stats["fetched"], 0)


class TestClearHealthStateForRemovedTrial(unittest.TestCase):
    """remove_trial_from_config should also clear rss-health.json entry so that
    stale consecutive_fails from the trial window doesn't bleed into future runs."""

    def test_removes_health_state_entry(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Seed a mock sources config containing a trial source
            sources_path = os.path.join(tmp_dir, "news-sources-config.json")
            with open(sources_path, "w") as f:
                json.dump({
                    "news_sources": {
                        "rss_feeds": [
                            {"name": "Trial Foo", "url": "https://foo/rss", "trial": True},
                            {"name": "Other", "url": "https://other/rss"},
                        ]
                    }
                }, f)
            # Seed health-state with entries for both
            health_path = os.path.join(tmp_dir, "rss-health.json")
            with open(health_path, "w") as f:
                json.dump({
                    "Trial Foo": {"consecutive_fails": 2, "last_check": "2026-04-21 BJT"},
                    "Other":     {"consecutive_fails": 0, "last_check": "2026-04-21 BJT"},
                }, f)
            with patch.object(tm, "SOURCES_FILE", sources_path), \
                 patch.object(tm, "HEALTH_STATE_FILES", [health_path]):
                removed = tm.remove_trial_from_config("Trial Foo")
            self.assertTrue(removed)
            with open(health_path) as f:
                state_after = json.load(f)
            self.assertNotIn("Trial Foo", state_after)  # cleared
            self.assertIn("Other", state_after)         # untouched

    def test_no_health_file_is_safe(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            sources_path = os.path.join(tmp_dir, "news-sources-config.json")
            with open(sources_path, "w") as f:
                json.dump({"news_sources": {"rss_feeds": [
                    {"name": "Trial Foo", "url": "https://foo/rss", "trial": True}]}}, f)
            health_path = os.path.join(tmp_dir, "rss-health.json")  # intentionally absent
            with patch.object(tm, "SOURCES_FILE", sources_path), \
                 patch.object(tm, "HEALTH_STATE_FILES", [health_path]):
                # Must not raise even when health state file doesn't exist
                self.assertTrue(tm.remove_trial_from_config("Trial Foo"))

    def test_clears_from_all_health_state_locations(self):
        """A removal must scrub the source from EVERY distinct health-state location,
        else stale consecutive_fails survives in a copy that is still read and keeps
        tripping the health-check cron (exit 1). Historically the health-check wrote a
        separate workspace copy (symlink not resolved — fixed 2026-08-05); the
        multi-location scrub still guards leftover/relocated state files."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            sources_path = os.path.join(tmp_dir, "news-sources-config.json")
            with open(sources_path, "w") as f:
                json.dump({"news_sources": {"rss_feeds": [
                    {"name": "Trial Foo", "url": "https://foo/rss", "trial": True}]}}, f)
            repo_health = os.path.join(tmp_dir, "repo-rss-health.json")
            ws_health = os.path.join(tmp_dir, "workspace-rss-health.json")
            for p in (repo_health, ws_health):
                with open(p, "w") as f:
                    json.dump({
                        "Trial Foo": {"consecutive_fails": 2},
                        "Other":     {"consecutive_fails": 0},
                    }, f)
            with patch.object(tm, "SOURCES_FILE", sources_path), \
                 patch.object(tm, "HEALTH_STATE_FILES", [repo_health, ws_health]):
                self.assertTrue(tm.remove_trial_from_config("Trial Foo"))
            for p in (repo_health, ws_health):
                with open(p) as f:
                    state = json.load(f)
                self.assertNotIn("Trial Foo", state, f"stale entry not cleared in {p}")
                self.assertIn("Other", state)  # untouched


class TestCmdRetry(unittest.TestCase):
    """cmd_retry: reset auto-removed trials so they can re-enter the queue."""

    def _seed_registry(self, tmp_dir, target):
        path = os.path.join(tmp_dir, "rss-registry.json")
        with open(path, "w") as f:
            json.dump({"version": 1, "sources": [target]}, f)
        return path

    def test_retry_resets_auto_removed_to_discovered(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            target = {
                "name": "Flaky Feed",
                "url": "https://flaky.example.com/rss",
                "status": "rejected",
                "scores": {"final": 0.93},
                "trial": {"start_date": "2026-04-20", "end_date": "2026-04-23",
                          "outcome": "auto-removed", "daily_stats": [],
                          "auto_decided": True, "candidate_score": 0.93},
            }
            reg_path = self._seed_registry(tmp_dir, target)
            with patch.object(_reg, "REGISTRY_FILE", reg_path), \
                 patch.object(sys, "argv", ["rss-trial-manager.py", "retry", "Flaky Feed"]):
                tm.cmd_retry()
            with open(reg_path) as f:
                reg = json.load(f)
            s = reg["sources"][0]
            self.assertEqual(s["status"], "discovered")
            self.assertIsNone(s["trial"])
            self.assertEqual(len(s["trial_history"]), 1)
            self.assertEqual(s["trial_history"][0]["outcome"], "auto-removed")

    def test_retry_refuses_pool_cap_rejection(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            target = {
                "name": "Low Score",
                "url": "https://low.example.com/rss",
                "status": "rejected",
                "reject_reason": "pool-cap",
                "scores": {"final": 0.62},
                "trial": None,
            }
            reg_path = self._seed_registry(tmp_dir, target)
            with patch.object(_reg, "REGISTRY_FILE", reg_path), \
                 patch.object(sys, "argv", ["rss-trial-manager.py", "retry", "Low Score"]):
                with self.assertRaises(SystemExit) as cm:
                    tm.cmd_retry()
                self.assertEqual(cm.exception.code, 1)
            with open(reg_path) as f:
                reg = json.load(f)
            # Unchanged
            self.assertEqual(reg["sources"][0]["status"], "rejected")
            self.assertEqual(reg["sources"][0]["reject_reason"], "pool-cap")

    def test_retry_accepts_technically_demoted_production_source(self):
        """曾进过生产、因技术原因（403/timeout）下线的源，也该能回 trial 队列。

        rss-production-review 的复活探测会报"这个源又能抓到文章了"，但在此之前
        没有任何受支持的入口能把它送回队列——邮件只能建议手改 registry JSON。
        Nikkei Asia via rsshub 就是这种：trial 期 21/21 全入选、auto-graduated
        毕业进生产，两周后 persistent-timeout 被摘，outcome 不是 auto-removed。
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            target = {
                "name": "Nikkei Asia via rsshub",
                "url": "https://rsshub.rssforever.com/nikkei/asia",
                "status": "rejected",
                "reject_reason": "persistent-timeout-removed-from-sources-2026-05-21",
                "scores": {"final": 0.899},
                "trial": {"start_date": "2026-05-03", "end_date": "2026-05-06",
                          "outcome": "auto-graduated", "daily_stats": [],
                          "auto_decided": True, "candidate_score": 0.899},
                "production": {"keywords": [], "limit": 3},
            }
            reg_path = self._seed_registry(tmp_dir, target)
            with patch.object(_reg, "REGISTRY_FILE", reg_path), \
                 patch.object(sys, "argv", ["rss-trial-manager.py", "retry",
                                            "Nikkei Asia via rsshub"]):
                tm.cmd_retry()
            with open(reg_path) as f:
                s = json.load(f)["sources"][0]
            self.assertEqual(s["status"], "discovered")
            self.assertIsNone(s["trial"])
            self.assertNotIn("reject_reason", s)
            self.assertEqual(s["trial_history"][0]["outcome"], "auto-graduated")

    def test_retry_refuses_rotation_demoted_production_source(self):
        """因入选率垫底被轮换掉的源，曾进过生产也不能靠 retry 溜回来。"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            target = {
                "name": "Laggard Feed",
                "url": "https://laggard.example.com/rss",
                "status": "rejected",
                "reject_reason": "rotation-group-laggard",
                "scores": {"final": 0.88},
                "trial": {"outcome": "auto-graduated", "daily_stats": []},
                "production": {"keywords": [], "limit": 3},
            }
            reg_path = self._seed_registry(tmp_dir, target)
            with patch.object(_reg, "REGISTRY_FILE", reg_path), \
                 patch.object(sys, "argv", ["rss-trial-manager.py", "retry", "Laggard Feed"]):
                with self.assertRaises(SystemExit) as cm:
                    tm.cmd_retry()
                self.assertEqual(cm.exception.code, 1)
            with open(reg_path) as f:
                s = json.load(f)["sources"][0]
            self.assertEqual(s["status"], "rejected")
            self.assertEqual(s["reject_reason"], "rotation-group-laggard")

    def test_retry_refuses_unknown_name(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            reg_path = self._seed_registry(tmp_dir, {
                "name": "Something Else", "url": "https://x/r", "status": "discovered",
                "scores": {"final": 0.8}, "trial": None,
            })
            with patch.object(_reg, "REGISTRY_FILE", reg_path), \
                 patch.object(sys, "argv", ["rss-trial-manager.py", "retry", "Nonexistent"]):
                with self.assertRaises(SystemExit):
                    tm.cmd_retry()


# ── cmd_run multi-trial logic ────────────────────────────────────────────────

from datetime import datetime, timedelta, timezone

_BJT = timezone(timedelta(hours=8))


def _days_ago(n: int) -> str:
    return (datetime.now(_BJT) - timedelta(days=n)).strftime("%Y-%m-%d")


def _today_str() -> str:
    return datetime.now(_BJT).strftime("%Y-%m-%d")


def _trialing(name, url, category, start_days_ago=0, daily_stats=None, score=0.95):
    """Build a registry entry for an active trial."""
    return {
        "name": name, "url": url, "status": "trialing", "category": category,
        "scores": {"final": score},
        "trial": {
            "start_date": _days_ago(start_days_ago),
            "end_date": None,
            "daily_stats": daily_stats or [],
            "outcome": None,
            "auto_decided": False,
            "candidate_score": score,
            "report_sent": False,
        },
    }


def _discovered(name, url, category, score=0.95):
    return {
        "name": name, "url": url, "status": "discovered", "category": category,
        "scores": {"final": score},
        "trial": None, "production": None,
    }


class _CmdRunHarness:
    """Set up tmp paths + initial config for cmd_run integration tests."""

    def __init__(self, tmp_dir):
        self.tmp = tmp_dir
        self.reg_path = os.path.join(tmp_dir, "rss-registry.json")
        self.cfg_path = os.path.join(tmp_dir, "news-sources-config.json")
        self.health_path = os.path.join(tmp_dir, "rss-health.json")
        self.log_path = os.path.join(tmp_dir, "trial-source-log.jsonl")
        with open(self.cfg_path, "w") as f:
            json.dump({"news_sources": {"rss_feeds": [], "sina_api": [], "hn_api": []}}, f)

    def write_registry(self, sources):
        with open(self.reg_path, "w") as f:
            json.dump({"version": 1, "sources": sources}, f)

    def read_registry(self):
        with open(self.reg_path) as f:
            return json.load(f)

    def read_config(self):
        with open(self.cfg_path) as f:
            return json.load(f)

    def patch_all(self):
        """Returns a list of patch context managers — apply via ExitStack."""
        self.tuning_path = os.path.join(self.tmp, "digest-tuning.json")
        with open(self.tuning_path, "w") as f:
            json.dump({"source_tiers": {"premium": [], "standard": [], "commodity": [], "suppressed": []}}, f)
        return [
            patch.object(_reg, "REGISTRY_FILE", self.reg_path),
            patch.object(_reg, "TUNING_FILE", self.tuning_path),
            patch.object(tm, "SOURCES_FILE", self.cfg_path),
            patch.object(tm, "HEALTH_STATE_FILES", [self.health_path]),
            patch.object(tm, "TRIAL_LOG_FILE", self.log_path),
            patch.object(tm, "send_auto_decision_email", MagicMock(return_value=True)),
        ]


import contextlib


def _run_cmd_run(harness):
    with contextlib.ExitStack() as stack:
        for p in harness.patch_all():
            stack.enter_context(p)
        tm.cmd_run()


class TestMaxConcurrentTrialsConstant(unittest.TestCase):

    def test_constant_is_2(self):
        self.assertEqual(tm.MAX_CONCURRENT_TRIALS, 2)


class TestCmdRunMultipleTrials(unittest.TestCase):

    def test_promotes_when_no_active_and_pool_has_candidates(self):
        """Baseline: 0 active, 1 promotable → it gets promoted."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            h.write_registry([
                _discovered("CandA", "https://a.com/f", category="europe", score=0.95),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["CandA"], "trialing")

    def test_promotes_second_trial_when_one_active_and_slot_available(self):
        """1 active + slot available + diff category → second trial promoted."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            h.write_registry([
                _trialing("Active1", "https://a.com/f", category="healthcare", start_days_ago=1),
                _discovered("CandTech", "https://t.com/f", category="tech_ai", score=0.95),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["Active1"], "trialing")
        self.assertEqual(statuses["CandTech"], "trialing")

    def test_does_not_promote_when_max_concurrent_reached(self):
        """2 active (=MAX) → no new promotion even if pool has high-scoring candidates."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            h.write_registry([
                _trialing("Active1", "https://a.com/f", category="healthcare", start_days_ago=1),
                _trialing("Active2", "https://b.com/f", category="europe", start_days_ago=1),
                _discovered("CandTech", "https://t.com/f", category="tech_ai", score=0.99),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["CandTech"], "discovered")

    def test_skips_promotion_of_same_category_as_active(self):
        """1 active in healthcare + pool has higher-scoring healthcare and lower-scoring europe.
        Mutex must skip healthcare and promote europe."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            h.write_registry([
                _trialing("ActiveHealth", "https://a.com/f", category="healthcare", start_days_ago=1),
                _discovered("CandHealth", "https://h.com/f", category="healthcare", score=0.99),
                _discovered("CandEurope", "https://e.com/f", category="europe", score=0.91),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["CandHealth"], "discovered")
        self.assertEqual(statuses["CandEurope"], "trialing")

    def test_does_not_promote_twice_in_one_day(self):
        """1 active started today + slot avail + pool has candidate.
        Daily promotion budget = 1, so no second promotion same day even though slot is open."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            h.write_registry([
                _trialing("PromotedToday", "https://a.com/f", category="healthcare", start_days_ago=0),
                _discovered("CandTech", "https://t.com/f", category="tech_ai", score=0.99),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["CandTech"], "discovered")

    def test_updates_stats_for_each_active_trial(self):
        """Each active trial gets daily_stats backfilled for [start_date, today].
        With start_days_ago=1, that's 2 days of zero-stats (no JSONL entries)."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            h.write_registry([
                _trialing("A", "https://a.com/f", category="healthcare", start_days_ago=1),
                _trialing("B", "https://b.com/f", category="europe", start_days_ago=1),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        for s in reg["sources"]:
            stats = s["trial"]["daily_stats"]
            self.assertEqual(len(stats), 2, f"{s['name']} should have 2 days of stats")
            dates = [x["date"] for x in stats]
            self.assertIn(_days_ago(1), dates)
            self.assertIn(_today_str(), dates)

    def test_evaluates_each_trial_independently_for_expiry(self):
        """One trial expired (>= 7 days, ≥10 selected, ≥4 days → auto-graduate),
        one not yet expired (started today). Only the expired one ends.
        The expired trial's selections live in trial-source-log so backfill
        can reconstruct them — this is the real production data flow."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            log_entries = [
                {"ts": f"{_days_ago(7)}T08:00:00+08:00", "source": "Ripe", "fetched": 3, "selected": 3},
                {"ts": f"{_days_ago(5)}T08:00:00+08:00", "source": "Ripe", "fetched": 3, "selected": 3},
                {"ts": f"{_days_ago(3)}T08:00:00+08:00", "source": "Ripe", "fetched": 3, "selected": 3},
                {"ts": f"{_days_ago(1)}T08:00:00+08:00", "source": "Ripe", "fetched": 3, "selected": 3},
            ]
            with open(h.log_path, "w") as f:
                for e in log_entries:
                    f.write(json.dumps(e) + "\n")
            h.write_registry([
                _trialing("Ripe", "https://r.com/f", category="europe",
                          start_days_ago=8, daily_stats=[]),
                _trialing("Fresh", "https://f.com/f", category="healthcare",
                          start_days_ago=0),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["Ripe"], "production")  # graduated
        self.assertEqual(statuses["Fresh"], "trialing")   # still active


class TestCmdRemoveAndKeepWithMultiple(unittest.TestCase):
    """When multiple trials are active, manual cmd_remove/cmd_keep require a name."""

    def _seed(self, d, sources, config_feeds):
        reg_path = os.path.join(d, "rss-registry.json")
        cfg_path = os.path.join(d, "news-sources-config.json")
        with open(reg_path, "w") as f:
            json.dump({"version": 1, "sources": sources}, f)
        with open(cfg_path, "w") as f:
            json.dump({"news_sources": {"rss_feeds": config_feeds, "sina_api": [], "hn_api": []}}, f)
        return reg_path, cfg_path

    def test_remove_requires_name_when_multiple_active(self):
        with tempfile.TemporaryDirectory() as d:
            reg_path, cfg_path = self._seed(d, [
                _trialing("A", "https://a.com/f", category="healthcare", start_days_ago=1),
                _trialing("B", "https://b.com/f", category="europe", start_days_ago=1),
            ], [
                {"name": "A", "url": "https://a.com/f", "trial": True, "limit": 3},
                {"name": "B", "url": "https://b.com/f", "trial": True, "limit": 3},
            ])
            with patch.object(_reg, "REGISTRY_FILE", reg_path), \
                 patch.object(tm, "SOURCES_FILE", cfg_path), \
                 patch.object(tm, "HEALTH_STATE_FILES", [os.path.join(d, "h.json")]), \
                 patch.object(sys, "argv", ["rss-trial-manager.py", "remove"]):
                with self.assertRaises(SystemExit):
                    tm.cmd_remove()
            # Both trials untouched
            with open(reg_path) as f:
                reg = json.load(f)
            statuses = {s["name"]: s["status"] for s in reg["sources"]}
            self.assertEqual(statuses["A"], "trialing")
            self.assertEqual(statuses["B"], "trialing")

    def test_remove_with_name_targets_specific_trial(self):
        with tempfile.TemporaryDirectory() as d:
            reg_path, cfg_path = self._seed(d, [
                _trialing("A", "https://a.com/f", category="healthcare", start_days_ago=1),
                _trialing("B", "https://b.com/f", category="europe", start_days_ago=1),
            ], [
                {"name": "A", "url": "https://a.com/f", "trial": True, "limit": 3},
                {"name": "B", "url": "https://b.com/f", "trial": True, "limit": 3},
            ])
            with patch.object(_reg, "REGISTRY_FILE", reg_path), \
                 patch.object(tm, "SOURCES_FILE", cfg_path), \
                 patch.object(tm, "HEALTH_STATE_FILES", [os.path.join(d, "h.json")]), \
                 patch.object(sys, "argv", ["rss-trial-manager.py", "remove", "A"]):
                tm.cmd_remove()
            with open(reg_path) as f:
                reg = json.load(f)
            statuses = {s["name"]: s["status"] for s in reg["sources"]}
            self.assertEqual(statuses["A"], "rejected")
            self.assertEqual(statuses["B"], "trialing")

    def test_keep_requires_name_when_multiple_active(self):
        with tempfile.TemporaryDirectory() as d:
            reg_path, cfg_path = self._seed(d, [
                _trialing("A", "https://a.com/f", category="healthcare", start_days_ago=1),
                _trialing("B", "https://b.com/f", category="europe", start_days_ago=1),
            ], [
                {"name": "A", "url": "https://a.com/f", "trial": True, "limit": 3},
                {"name": "B", "url": "https://b.com/f", "trial": True, "limit": 3},
            ])
            with patch.object(_reg, "REGISTRY_FILE", reg_path), \
                 patch.object(tm, "SOURCES_FILE", cfg_path), \
                 patch.object(tm, "HEALTH_STATE_FILES", [os.path.join(d, "h.json")]), \
                 patch.object(sys, "argv", ["rss-trial-manager.py", "keep"]):
                with self.assertRaises(SystemExit):
                    tm.cmd_keep()
            with open(reg_path) as f:
                reg = json.load(f)
            statuses = {s["name"]: s["status"] for s in reg["sources"]}
            self.assertEqual(statuses["A"], "trialing")
            self.assertEqual(statuses["B"], "trialing")


# ── daily-stats backfill across [start_date, today] ──────────────────────────

class TestAggregateStatsForRange(unittest.TestCase):
    """aggregate_stats_for_range returns one stats dict per date in [start, end],
    filling gaps with zeros so callers can blindly upsert each entry."""

    def _write_log(self, path, entries):
        with open(path, "w") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def test_returns_one_entry_per_date_inclusive(self):
        with tempfile.TemporaryDirectory() as d:
            log_path = os.path.join(d, "log.jsonl")
            self._write_log(log_path, [
                {"ts": "2026-04-26T08:00:00+08:00", "source": "X", "fetched": 3, "selected": 2},
                {"ts": "2026-04-26T16:00:00+08:00", "source": "X", "fetched": 3, "selected": 3},
                {"ts": "2026-04-28T08:00:00+08:00", "source": "X", "fetched": 3, "selected": 3},
            ])
            with patch.object(tm, "TRIAL_LOG_FILE", log_path):
                result = tm.aggregate_stats_for_range("X", "2026-04-26", "2026-04-29")
        self.assertEqual(len(result), 4)
        self.assertEqual(result[0], {"date": "2026-04-26", "fetched": 6, "selected": 5})
        self.assertEqual(result[1], {"date": "2026-04-27", "fetched": 0, "selected": 0})
        self.assertEqual(result[2], {"date": "2026-04-28", "fetched": 3, "selected": 3})
        self.assertEqual(result[3], {"date": "2026-04-29", "fetched": 0, "selected": 0})

    def test_ignores_other_sources(self):
        with tempfile.TemporaryDirectory() as d:
            log_path = os.path.join(d, "log.jsonl")
            self._write_log(log_path, [
                {"ts": "2026-04-26T08:00:00+08:00", "source": "Y", "fetched": 99, "selected": 99},
                {"ts": "2026-04-26T08:00:00+08:00", "source": "X", "fetched": 3, "selected": 3},
            ])
            with patch.object(tm, "TRIAL_LOG_FILE", log_path):
                result = tm.aggregate_stats_for_range("X", "2026-04-26", "2026-04-26")
        self.assertEqual(result, [{"date": "2026-04-26", "fetched": 3, "selected": 3}])

    def test_returns_zeros_when_log_missing(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(tm, "TRIAL_LOG_FILE", os.path.join(d, "no_such.jsonl")):
                result = tm.aggregate_stats_for_range("X", "2026-04-26", "2026-04-27")
        self.assertEqual(result, [
            {"date": "2026-04-26", "fetched": 0, "selected": 0},
            {"date": "2026-04-27", "fetched": 0, "selected": 0},
        ])


class TestDailyStatsBackfill(unittest.TestCase):
    """cmd_run must backfill daily_stats for every date in [start_date, today],
    not just today. Otherwise day-1 (trial-creation-day) data is permanently
    lost because cmd_run runs "update active trials → promote new" — on day-1
    the trial is created at the end, so the same cmd_run never updates its
    stats. Subsequent cmd_run calls only aggregated today, missing day-1."""

    def _write_log(self, path, entries):
        with open(path, "w") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def test_backfills_missing_day1_data(self):
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            day_minus_2 = _days_ago(2)
            day_minus_1 = _days_ago(1)
            today = _today_str()
            self._write_log(h.log_path, [
                {"ts": f"{day_minus_2}T08:00:00+08:00", "source": "A", "fetched": 3, "selected": 2},
                {"ts": f"{day_minus_2}T16:00:00+08:00", "source": "A", "fetched": 3, "selected": 3},
                {"ts": f"{day_minus_1}T00:00:00+08:00", "source": "A", "fetched": 3, "selected": 1},
                # today: no entries yet
            ])
            h.write_registry([
                _trialing("A", "https://a.com/f", category="europe",
                          start_days_ago=2, daily_stats=[]),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        stats = reg["sources"][0]["trial"]["daily_stats"]
        by_date = {s["date"]: s for s in stats}
        self.assertEqual(set(by_date.keys()), {day_minus_2, day_minus_1, today})
        self.assertEqual(by_date[day_minus_2], {"date": day_minus_2, "fetched": 6, "selected": 5})
        self.assertEqual(by_date[day_minus_1], {"date": day_minus_1, "fetched": 3, "selected": 1})
        self.assertEqual(by_date[today], {"date": today, "fetched": 0, "selected": 0})

    def test_backfill_updates_existing_dates_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            day_minus_1 = _days_ago(1)
            today = _today_str()
            self._write_log(h.log_path, [
                {"ts": f"{day_minus_1}T08:00:00+08:00", "source": "A", "fetched": 3, "selected": 3},
                {"ts": f"{today}T08:00:00+08:00", "source": "A", "fetched": 3, "selected": 2},
            ])
            stale_stats = [{"date": day_minus_1, "fetched": 0, "selected": 0}]
            h.write_registry([
                _trialing("A", "https://a.com/f", category="europe",
                          start_days_ago=1, daily_stats=stale_stats),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        stats = reg["sources"][0]["trial"]["daily_stats"]
        dates = [s["date"] for s in stats]
        self.assertEqual(len(dates), 2, f"expected 2 entries, got {dates}")
        self.assertEqual(len(set(dates)), 2, "no duplicates")
        by_date = {s["date"]: s for s in stats}
        self.assertEqual(by_date[day_minus_1]["fetched"], 3)
        self.assertEqual(by_date[day_minus_1]["selected"], 3)


# ── email rendering: nested-trial-field access (bug fix) ─────────────────────

class TestEmailRenderingNestedFields(unittest.TestCase):
    """generate_report_html and _render_auto_decision_html receive the source
    object (top-level), but candidate_score / start_date / daily_stats live in
    the nested `trial` sub-object. Earlier code did `trial.get("daily_stats")`
    on the source object, returning [] / 0 / "?" instead of real values."""

    def _source(self):
        return {
            "name": "Politico Europe",
            "url": "https://www.politico.eu/feed/",
            "category": "europe",
            "language": "en",
            "scores": {
                "final": 0.91,
                "reliability": 0.8, "freshness": 1.0, "content_quality": 1.0,
                "content_depth": 0.6, "authority": 0.8, "uniqueness": 0.95,
            },
            "trial": {
                "start_date": "2026-04-26",
                "end_date": "2026-04-29",
                "daily_stats": [
                    {"date": "2026-04-27", "fetched": 3, "selected": 3},
                    {"date": "2026-04-28", "fetched": 0, "selected": 0},
                    {"date": "2026-04-29", "fetched": 0, "selected": 0},
                ],
                "candidate_score": 0.91,
                "outcome": "auto-graduated",
                "auto_decided": True,
                "report_sent": False,
            },
        }

    def test_generate_report_html_renders_nested_candidate_score(self):
        html = tm.generate_report_html(self._source())
        self.assertIn("0.910", html)
        self.assertNotIn("综合评分：0.000", html)

    def test_generate_report_html_renders_nested_start_date(self):
        html = tm.generate_report_html(self._source())
        self.assertIn("2026-04-26", html)
        # The footer label "试用期" should not show "?" for start date
        self.assertNotIn("? →", html)

    def test_generate_report_html_aggregates_fetched_from_nested_daily_stats(self):
        html = tm.generate_report_html(self._source())
        # Footer row "3 天合计" must show fetched=3 (sum of 3+0+0), not 0
        # The structure is: <td>... 3 天合计</td><td>{total_fetched}</td><td>{total_selected}</td>
        idx = html.find("天合计")
        self.assertNotEqual(idx, -1, "footer not found")
        footer_tail = html[idx:idx + 600]
        # First numeric cell after "天合计" is total_fetched
        import re
        cells = re.findall(r">(\d+)<", footer_tail)
        self.assertGreaterEqual(len(cells), 2, f"need at least 2 numeric cells, got {cells}")
        self.assertEqual(cells[0], "3", f"total_fetched should be 3, got {cells[0]} (full cells={cells})")

    def test_render_auto_decision_html_renders_nested_candidate_score(self):
        html = tm._render_auto_decision_html(self._source(), kept=True, total_selected=3,
                                             smtp_user="x@example.com", mail_to="y@example.com")
        self.assertIn("0.910", html)
        self.assertNotIn("发现评分：</strong>0.000", html)

    def test_render_auto_decision_html_renders_nested_start_date(self):
        html = tm._render_auto_decision_html(self._source(), kept=True, total_selected=3,
                                             smtp_user="x@example.com", mail_to="y@example.com")
        self.assertIn("2026-04-26", html)
        self.assertNotIn("? →", html)

    def test_render_auto_decision_html_aggregates_fetched_from_nested_daily_stats(self):
        html = tm._render_auto_decision_html(self._source(), kept=True, total_selected=3,
                                             smtp_user="x@example.com", mail_to="y@example.com")
        idx = html.find("天合计")
        self.assertNotEqual(idx, -1, "footer not found")
        footer_tail = html[idx:idx + 600]
        import re
        cells = re.findall(r">(\d+)<", footer_tail)
        self.assertGreaterEqual(len(cells), 2)
        self.assertEqual(cells[0], "3", f"total_fetched should be 3, got {cells[0]} (full cells={cells})")


# ── strict auto-keep gates (volume + distribution) ────────────────────────────

class TestStrictAutoKeepThresholds(unittest.TestCase):
    """Auto-keep requires BOTH gates to pass:
      • volume: total_selected ≥ AUTO_KEEP_MIN_SELECTED (10)
      • distribution: days_with_content ≥ MIN_DAYS_WITH_CONTENT (4)
    Either gate failing → auto-remove. Distribution gate prevents promoting
    sources that pass the volume gate via a single bursty day (Politico Europe
    pattern: 3 articles all on day 1, 0 on days 2-3 under old rules).
    Trial window extended to 7 days (mirrors GMIA ≥4/7d gate).

    These cases describe the BASELINE (3 sends/day → 10 篇); the production default
    is 1 send/day (see TestKeepGateBySendsPerDay), so they pin SENDS_PER_DAY = 3."""

    def setUp(self):
        p = patch.object(tm, "SENDS_PER_DAY", 3)
        p.start()
        self.addCleanup(p.stop)

    def test_constants_match_strict_thresholds(self):
        self.assertEqual(tm.AUTO_KEEP_MIN_SELECTED, 10)
        self.assertEqual(tm.MIN_DAYS_WITH_CONTENT, 4)

    def test_auto_keep_at_exact_thresholds(self):
        """10 selected over exactly 4 days (4+3+2+1) → auto-graduated."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            log_entries = [
                {"ts": f"{_days_ago(4)}T08:00:00+08:00", "source": "Borderline",
                 "fetched": 4, "selected": 4},
                {"ts": f"{_days_ago(3)}T08:00:00+08:00", "source": "Borderline",
                 "fetched": 3, "selected": 3},
                {"ts": f"{_days_ago(2)}T08:00:00+08:00", "source": "Borderline",
                 "fetched": 2, "selected": 2},
                {"ts": f"{_days_ago(1)}T08:00:00+08:00", "source": "Borderline",
                 "fetched": 1, "selected": 1},
            ]
            with open(h.log_path, "w") as f:
                for e in log_entries:
                    f.write(json.dumps(e) + "\n")
            h.write_registry([
                _trialing("Borderline", "https://b.com/f", category="europe",
                          start_days_ago=8),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["Borderline"], "production")

    def test_auto_remove_below_selected_threshold(self):
        """9 selected over 4 days (3+2+2+2) → auto-removed.
        Distribution OK (4 ≥ 4) but volume fails (9 < 10)."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            log_entries = [
                {"ts": f"{_days_ago(7)}T08:00:00+08:00", "source": "LowVolume",
                 "fetched": 3, "selected": 3},
                {"ts": f"{_days_ago(5)}T08:00:00+08:00", "source": "LowVolume",
                 "fetched": 2, "selected": 2},
                {"ts": f"{_days_ago(3)}T08:00:00+08:00", "source": "LowVolume",
                 "fetched": 2, "selected": 2},
                {"ts": f"{_days_ago(1)}T08:00:00+08:00", "source": "LowVolume",
                 "fetched": 2, "selected": 2},
            ]
            with open(h.log_path, "w") as f:
                for e in log_entries:
                    f.write(json.dumps(e) + "\n")
            h.write_registry([
                _trialing("LowVolume", "https://l.com/f", category="europe",
                          start_days_ago=8),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["LowVolume"], "rejected")

    def test_auto_remove_below_days_threshold_politico_pattern(self):
        """15 selected ALL on a single day → auto-removed.
        Volume OK (15 ≥ 10) but distribution fails (1 < 4). This is the exact
        pattern that motivated the rule: Politico Europe trial 2026-04-26→29
        had 3 selected on day 1, 0 on days 2–3."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            log_entries = [
                {"ts": f"{_days_ago(2)}T08:00:00+08:00", "source": "Spike",
                 "fetched": 15, "selected": 15},
            ]
            with open(h.log_path, "w") as f:
                for e in log_entries:
                    f.write(json.dumps(e) + "\n")
            h.write_registry([
                _trialing("Spike", "https://s.com/f", category="europe",
                          start_days_ago=8),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["Spike"], "rejected")

    def test_auto_remove_when_both_gates_fail(self):
        """3 selected on a single day → both gates fail (3 < 10 AND 1 < 4)."""
        with tempfile.TemporaryDirectory() as d:
            h = _CmdRunHarness(d)
            log_entries = [
                {"ts": f"{_days_ago(2)}T08:00:00+08:00", "source": "Both",
                 "fetched": 3, "selected": 3},
            ]
            with open(h.log_path, "w") as f:
                for e in log_entries:
                    f.write(json.dumps(e) + "\n")
            h.write_registry([
                _trialing("Both", "https://b.com/f", category="europe",
                          start_days_ago=8),
            ])
            _run_cmd_run(h)
            reg = h.read_registry()
        statuses = {s["name"]: s["status"] for s in reg["sources"]}
        self.assertEqual(statuses["Both"], "rejected")

    def test_auto_decision_email_references_both_thresholds(self):
        """Auto-decision email body must reference both numerical thresholds
        (≥ 10 篇 + ≥ 4 天) so the recipient can interpret the decision."""
        trial = {
            "name": "Politico Pattern",
            "url": "https://p.com/f",
            "category": "europe",
            "language": "en",
            "scores": {"final": 0.91},
            "trial": {
                "start_date": "2026-04-26",
                "end_date": "2026-04-29",
                "candidate_score": 0.91,
                "daily_stats": [
                    {"date": "2026-04-27", "fetched": 6, "selected": 6},
                    {"date": "2026-04-28", "fetched": 0, "selected": 0},
                    {"date": "2026-04-29", "fetched": 0, "selected": 0},
                ],
            },
        }
        html = tm._render_auto_decision_html(
            trial, kept=False, total_selected=6,
            smtp_user="bot@example.com", mail_to="user@example.com",
        )
        self.assertIn("≥ 10", html, "volume threshold (10 篇) must appear")
        self.assertIn("≥ 4", html, "distribution threshold (4 天) must appear")


# ── gate scales with sends per day (2026-12-18) ───────────────────────────────

def _fetched_log(h, name, per_day):
    """One log line per day for the 7 trial days; per_day = [(fetched, selected)] * 7."""
    with open(h.log_path, "w") as f:
        for i, (fe, se) in enumerate(per_day):
            f.write(json.dumps({"ts": f"{_days_ago(7 - i)}T12:16:00+08:00", "source": name,
                                "fetched": fe, "selected": se}) + "\n")


class TestKeepGateBySendsPerDay(unittest.TestCase):

    def test_gate_values(self):
        with patch.object(tm, "SENDS_PER_DAY", 3):
            self.assertEqual(tm.keep_gate(), (10, 4))
        with patch.object(tm, "SENDS_PER_DAY", 1):
            self.assertEqual(tm.keep_gate(), (4, 4))
        self.assertEqual(tm.SENDS_PER_DAY, 1, "production default follows crontab (1 send/day)")

    def test_mongabay_numbers_pass_at_one_send_and_fail_at_three(self):
        """4 selected on 4 days: kept at 1 send/day, removed at the 3-send baseline."""
        outcomes = {}
        for sends in (1, 3):
            with tempfile.TemporaryDirectory() as d, patch.object(tm, "SENDS_PER_DAY", sends):
                h = _CmdRunHarness(d)
                _fetched_log(h, "Mongabay", [(3, 0), (3, 1), (3, 0), (3, 1), (3, 1), (3, 0), (3, 1)])
                h.write_registry([_trialing("Mongabay", "https://m.com/f", category="vertical", start_days_ago=8)])
                _run_cmd_run(h)
                outcomes[sends] = {s["name"]: s["status"] for s in h.read_registry()["sources"]}["Mongabay"]
        self.assertEqual(outcomes, {1: "production", 3: "rejected"})

    def test_decision_and_email_use_the_same_gate(self):
        """Full chain cmd_run -> send_auto_decision_email -> render: the stored outcome,
        the subject's kept flag, the threshold digits and the reason all agree."""
        for sends, expect_kept, gate_text in ((1, True, "≥ 4 篇入选"), (3, False, "≥ 10 篇入选")):
            seen = {}
            with tempfile.TemporaryDirectory() as d, patch.object(tm, "SENDS_PER_DAY", sends):
                h = _CmdRunHarness(d)
                _fetched_log(h, "Edge", [(3, 1), (3, 1), (3, 1), (3, 1), (3, 0), (3, 0), (3, 0)])
                h.write_registry([_trialing("Edge", "https://e.com/f", category="europe", start_days_ago=8)])

                def fake_send(trial, kept, total_selected, _seen=seen):
                    _seen["html"] = tm._render_auto_decision_html(
                        trial, kept, total_selected, smtp_user="b@x", mail_to="u@x")
                    _seen["kept"] = kept
                    return True
                with contextlib.ExitStack() as stack:
                    for p in h.patch_all():
                        stack.enter_context(p)
                    stack.enter_context(patch.object(tm, "send_auto_decision_email", fake_send))
                    tm.cmd_run()
                status = {s["name"]: s["status"] for s in h.read_registry()["sources"]}["Edge"]
            self.assertEqual(status == "production", expect_kept, sends)
            self.assertEqual(seen["kept"], expect_kept)
            self.assertIn(gate_text, seen["html"])
            self.assertIn(f"每日 {sends} 次", seen["html"])
            if not expect_kept:
                self.assertIn("入选数 4 篇 < 10 篇", seen["html"])
            else:
                self.assertNotIn("未达保留标准", seen["html"])

    def test_real_send_path_one_send_per_day_rejection(self):
        """cmd_run -> the REAL send_auto_decision_email -> render, with only SMTP (curl) stubbed:
        a 1-send/day source with 3 selected is removed and the mail it sends says so with the
        1-send gate (4 篇), not the 10 篇 baseline."""
        sent = {}

        def fake_run(cmd, **kw):
            sent["eml"] = open(cmd[cmd.index("--upload-file") + 1], encoding="utf-8").read()
            return MagicMock(returncode=0, stderr="")
        with tempfile.TemporaryDirectory() as d, patch.object(tm, "SENDS_PER_DAY", 1):
            h = _CmdRunHarness(d)
            _fetched_log(h, "Short", [(3, 1), (3, 1), (3, 1), (3, 0), (3, 0), (3, 0), (3, 0)])
            h.write_registry([_trialing("Short", "https://s.com/f", category="europe", start_days_ago=8)])
            with contextlib.ExitStack() as stack:
                for p in h.patch_all()[:-1]:        # the last patch is the send_auto_decision_email mock
                    stack.enter_context(p)
                stack.enter_context(patch.object(tm, "_load_env", lambda: {"SMTP_USER": "b@x", "SMTP_PASS": "p", "MAIL_TO": "u@x"}))
                stack.enter_context(patch.object(tm.subprocess, "run", fake_run))
                tm.cmd_run()
            status = {s["name"]: s["status"] for s in h.read_registry()["sources"]}["Short"]
        self.assertEqual(status, "rejected")
        eml = sent["eml"]
        self.assertIn("自动移除", eml)
        self.assertIn("入选数 3 篇 < 4 篇", eml)
        self.assertIn("≥ 4 篇入选", eml)
        self.assertNotIn("10 篇", eml)

    def test_reports_say_the_actual_send_frequency(self):
        trial = {"name": "N", "url": "https://n.com/f", "category": "x", "language": "en",
                 "scores": {"final": 0.9},
                 "trial": {"start_date": "2026-12-11", "end_date": "2026-12-18", "candidate_score": 0.9,
                           "daily_stats": [{"date": "2026-12-11", "fetched": 3, "selected": 1}]}}
        with patch.object(tm, "SENDS_PER_DAY", 1):
            for html in (tm.generate_report_html(trial),
                         tm._render_auto_decision_html(trial, True, 4, smtp_user="b@x", mail_to="u@x")):
                self.assertIn("每日 1 次，每次上限 3 篇，每日最多 3 篇", html)
                self.assertNotIn("每日 3 次", html)
        with patch.object(tm, "SENDS_PER_DAY", 3):
            for html in (tm.generate_report_html(trial),
                         tm._render_auto_decision_html(trial, True, 4, smtp_user="b@x", mail_to="u@x")):
                self.assertIn("每日 3 次，每次上限 3 篇，每日最多 9 篇", html)

    def test_anomaly_marker_and_footnote_switch_together_at_the_boundary(self):
        def render(sends, fetched):
            trial = {"name": "N", "url": "https://n.com/f", "category": "x", "language": "en",
                     "scores": {"final": 0.9},
                     "trial": {"start_date": "2026-12-11", "end_date": "2026-12-18", "candidate_score": 0.9,
                               "daily_stats": [{"date": "2026-12-11", "fetched": fetched, "selected": 1}]}}
            with patch.object(tm, "SENDS_PER_DAY", sends):
                normal = tm.generate_report_html(trial)
                auto = tm._render_auto_decision_html(trial, True, 4, smtp_user="b@x", mail_to="u@x")
            return normal, auto
        for sends, limit in ((1, 6), (3, 18)):
            with patch.object(tm, "SENDS_PER_DAY", sends):
                self.assertEqual(tm.fetch_anomaly_limit(), limit)
            for fetched, flagged in ((limit, False), (limit + 1, True)):
                for html in render(sends, fetched):
                    self.assertEqual("color:#f57c00;font-size:11px;'>*</span>" in html, flagged, (sends, fetched))
                    self.assertEqual("标注日" in html, flagged, (sends, fetched))   # both templates word the footnote with 标注日

    def test_normal_one_send_data_is_not_flagged(self):
        with patch.object(tm, "SENDS_PER_DAY", 1):
            self.assertNotIn("*</span>", tm._build_stats_rows([{"date": "d", "fetched": 3, "selected": 1}]))


if __name__ == "__main__":
    unittest.main()


class TestTrialTierLifecycle(unittest.TestCase):
    """试用期 tier 生命周期 —— spec 2026-04-11 §Entry actions 第 2 条 / §Decision 表。

    spec 明确：试用期 tier = commodity(boost 0.6)，理由「Low priority prevents
    displacing proven sources」。此前准入只做了 entry action 1（写 rss_feeds），
    漏了 action 2（写 source_tiers.commodity），于是试用源不在任何 tier 列表里，
    只是靠 digest_pipeline._get_tier() 的 fallback 意外拿到 commodity。
    排名结果相同，但「每个现役源都有显式 tier」这条不变量被真实破坏了
    （test_region_rules_liveness 每次试用都会红）。
    """

    def _cfg(self, d, feeds=None):
        path = os.path.join(d, "news-sources-config.json")
        with open(path, "w") as f:
            json.dump({"news_sources": {"rss_feeds": feeds or [],
                                        "sina_api": [], "hn_api": []}}, f)
        return path

    def _tuning(self, d, tiers=None):
        path = os.path.join(d, "digest-tuning.json")
        with open(path, "w") as f:
            json.dump({"source_tiers": tiers if tiers is not None
                       else {"premium": [], "standard": [], "commodity": []},
                       "tier_boost": {"premium": 1.5, "standard": 1.0,
                                      "commodity": 0.6, "suppressed": 0.1}}, f)
        return path

    def _tiers(self, path):
        with open(path) as f:
            return json.load(f)["source_tiers"]

    def test_trial_admission_writes_explicit_commodity_tier(self):
        """准入必须显式写 commodity，而不是靠 ranker 的 fallback 兜底。"""
        with tempfile.TemporaryDirectory() as d:
            cfg, tuning = self._cfg(d), self._tuning(d)
            with patch.object(tm, "SOURCES_FILE", cfg), \
                 patch.object(_reg, "TUNING_FILE", tuning):
                tm.add_trial_to_config(make_candidate("Newcomer", url="https://n.org/rss"))
            tiers = self._tiers(tuning)
        self.assertIn("Newcomer", tiers["commodity"])
        self.assertNotIn("Newcomer", tiers["standard"])

    def test_graduation_promotes_commodity_to_standard(self):
        """毕业必须把 commodity 升成 standard。

        assign_default_tier 遇到"已在某个 tier 里"就返回 False 什么都不做——
        准入写了 commodity 之后，若毕业仍只调它，源会永远停在 0.6，
        比不写 tier 还糟。这条测试就是钉住这个回归。
        """
        with tempfile.TemporaryDirectory() as d:
            cfg = self._cfg(d, feeds=[{"name": "Newcomer", "url": "https://n.org/rss",
                                       "keywords": [], "limit": 3, "trial": True}])
            tuning = self._tuning(d, {"premium": [], "standard": [], "commodity": ["Newcomer"]})
            with patch.object(tm, "SOURCES_FILE", cfg), \
                 patch.object(_reg, "TUNING_FILE", tuning):
                self.assertTrue(tm.graduate_trial_in_config("Newcomer"))
            tiers = self._tiers(tuning)
        self.assertIn("Newcomer", tiers["standard"])
        self.assertNotIn("Newcomer", tiers["commodity"])

    def test_trial_rejection_clears_tier(self):
        """被拒的试用源要把 commodity 条目一并清掉，否则留下孤儿 tier。"""
        with tempfile.TemporaryDirectory() as d:
            cfg = self._cfg(d, feeds=[{"name": "Newcomer", "url": "https://n.org/rss",
                                       "keywords": [], "limit": 3, "trial": True}])
            tuning = self._tuning(d, {"premium": [], "standard": [], "commodity": ["Newcomer"]})
            with patch.object(tm, "SOURCES_FILE", cfg), \
                 patch.object(_reg, "TUNING_FILE", tuning):
                self.assertTrue(tm.remove_trial_from_config("Newcomer"))
            tiers = self._tiers(tuning)
        self.assertNotIn("Newcomer", [n for names in tiers.values() for n in names])

    def test_untiered_source_falls_back_to_commodity_not_standard(self):
        """锁住 ranker 的 fallback 语义。

        rss_registry.assign_default_tier / rss-trial-manager.graduate_trial_in_config
        的 docstring 曾写"missing from source_tiers silently get tier_boost=1.0"——
        实测是 0.6（_get_tier 找不到时返回 'commodity'）。spec 要的就是 0.6，
        所以代码对、注释错。这条测试防止有人照着错注释把 fallback 改成 standard。
        """
        import digest_pipeline
        tiers = {"premium": ["FT"], "standard": ["BBC"], "commodity": ["CNA"]}
        self.assertEqual(digest_pipeline._get_tier("从未见过的源", tiers), "commodity")
