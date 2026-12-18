#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RSS Trial Manager — auto-promote high-scoring candidates into TRIAL_DAYS-day trials.

Daily flow (called from rss-source-discovery.sh after discovery):
  1. If active trial: aggregate today's stats from trial-source-log.jsonl
     - If 7 days elapsed → send 7-day report email → mark trial ended
  2. If no active trial: pick highest-scoring candidate (score >= PROMOTE_THRESHOLD,
     not in history), add to news-sources-config.json, start trial

CLI:
  python3 rss-trial-manager.py run       — normal daily run
  python3 rss-trial-manager.py status    — print current trial state
  python3 rss-trial-manager.py remove    — remove active trial source from config
  python3 rss-trial-manager.py keep      — graduate active trial to permanent source
"""

import json
import math
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(SCRIPT_DIR, "config")
LOGS_DIR = os.path.join(SCRIPT_DIR, "logs")

SOURCES_FILE = os.path.join(SCRIPT_DIR, "news-sources-config.json")

import rss_registry as _reg
TRIAL_LOG_FILE = os.path.join(LOGS_DIR, "trial-source-log.jsonl")
HEALTH_STATE_FILE = os.path.join(LOGS_DIR, "rss-health.json")  # the live copy

# Kept as a list (the scrub loop and tests patch it). It used to also list a
# leftover copy under ~/.openclaw/workspace/logs (a pre-2026-08-05 symlink bug
# wrote a second state file there); ~/.openclaw was deleted 2026-11-24.
HEALTH_STATE_FILES = [
    HEALTH_STATE_FILE,
]
ENV_FILE = os.path.expanduser("~/.stock-monitor.env")

PROMOTE_THRESHOLD = 0.85  # lowered from 0.90 (Apr 29) — let the trial system itself test edge candidates rather than relying on score alone
TRIAL_DAYS = 7
AUTO_KEEP_MIN_SELECTED = 10  # volume gate at the BASELINE of 3 sends/day (chosen 2026-12-18 as the reference; see keep_gate)
MIN_DAYS_WITH_CONTENT = 4   # distribution gate: trial must produce on ≥ N distinct days (mirrors GMIA ≥4/7d)
                            # (Apr 30: prevents promoting bursty sources that pass volume on a single spike day —
                            # Politico Europe trial 2026-04-26→29 had 3 selected on day 1 + 0 on days 2–3)
# How many news sends per day feed the trial log. The volume gate and the anomaly
# marker scale with it. Source: crontab, only global-news-12 (12:15 BJT) has run
# since 2026-06-18 (the 00/08/16 entries are commented `#REDUCED(2026-06-18 1x/day)`).
# It is NOT read from crontab on purpose; if the send frequency changes, change this
# constant too (see README, "Trial gate").
SENDS_PER_DAY = 1
BASELINE_SENDS_PER_DAY = 3     # AUTO_KEEP_MIN_SELECTED is defined at this frequency
ARTICLES_PER_SEND = 3          # per-source cap per send
ANOMALY_TOLERANCE = 2          # a day fetching more than 2x the nominal maximum is flagged


def keep_gate() -> tuple:
    """(min_selected, min_days) a 7-day trial must reach to be kept.

    min_selected scales with the send frequency: 10 at 3 sends/day (the baseline),
    4 at 1 send/day. min_days stays MIN_DAYS_WITH_CONTENT. Read at call time so
    tests can patch SENDS_PER_DAY."""
    min_selected = math.ceil(AUTO_KEEP_MIN_SELECTED * SENDS_PER_DAY / BASELINE_SENDS_PER_DAY)
    return max(1, min_selected), MIN_DAYS_WITH_CONTENT


def fetch_cadence_text() -> str:
    """One wording of the fetch cadence for every trial email: sends/day, per-send cap, daily maximum."""
    return (f"每日 {SENDS_PER_DAY} 次，每次上限 {ARTICLES_PER_SEND} 篇，"
            f"每日最多 {SENDS_PER_DAY * ARTICLES_PER_SEND} 篇")


def fetch_anomaly_limit() -> int:
    """A day with more fetches than this is flagged (*): nominal max per day x tolerance."""
    return ARTICLES_PER_SEND * SENDS_PER_DAY * ANOMALY_TOLERANCE


MAX_CONCURRENT_TRIALS = 2   # how many trials may run simultaneously; promote loop stops when reached
BJT = timezone(timedelta(hours=8))


# ── helpers ──────────────────────────────────────────────────────────────────

def _load_env() -> dict:
    env: dict[str, str] = {}
    if not os.path.isfile(ENV_FILE):
        return env
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _today() -> str:
    return datetime.now(BJT).strftime("%Y-%m-%d")


def _atomic_write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ── news-sources-config.json management ──────────────────────────────────────

def add_trial_to_config(candidate: dict) -> None:
    """Append trial source to rss_feeds in news-sources-config.json."""
    with open(SOURCES_FILE, encoding="utf-8") as f:
        config = json.load(f)

    entry = {
        "name": candidate["name"],
        "url": candidate["url"],
        "keywords": [],
        "limit": 3,
        "trial": True,
    }
    config["news_sources"]["rss_feeds"].append(entry)
    _atomic_write(SOURCES_FILE, config)
    # spec 2026-04-11 §Entry actions #2：试用期显式落 commodity(0.6)。
    # 不写也能靠 _get_tier() 的 fallback 拿到同样的 0.6，但那样源就不在任何
    # tier 列表里，"每个现役源都有显式 tier"这条不变量每次试用都会破。
    _reg.assign_default_tier(candidate["name"], default_tier="commodity")


def _clear_health_state_for(source_name: str) -> None:
    """Remove a source's entry from every distinct health-state file.

    Called when a trial source is de-registered (auto-rejected or manually
    removed). Without this, stale `consecutive_fails` from the trial window
    would persist, and a future re-trial of the same name (or a monitoring
    dashboard query) would still see failures that belonged to a prior run.

    Scrub every distinct location in HEALTH_STATE_FILES (deduped by realpath).
    Since 2026-08-05 the health-check resolves its symlink, so repo and workspace
    paths point at the same file; the extra entry only catches a leftover
    pre-migration copy, where stale consecutive_fails would keep tripping the
    health-check cron (exit 1).
    """
    seen = set()
    for path in HEALTH_STATE_FILES:
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            continue
        if source_name in state:
            del state[source_name]
            try:
                _atomic_write(path, state)
            except Exception:
                pass


def remove_trial_from_config(source_name: str) -> bool:
    """Remove trial source from rss_feeds. Returns True if found and removed."""
    with open(SOURCES_FILE, encoding="utf-8") as f:
        config = json.load(f)

    feeds = config["news_sources"]["rss_feeds"]
    original_len = len(feeds)
    config["news_sources"]["rss_feeds"] = [
        s for s in feeds if s.get("name") != source_name
    ]
    if len(config["news_sources"]["rss_feeds"]) < original_len:
        _atomic_write(SOURCES_FILE, config)
        _clear_health_state_for(source_name)
        # 准入写了 commodity，出池就得清掉，否则留下孤儿 tier
        # （spec §Remove 同款要求，与 rss-demote-source.py 的处理一致）。
        _reg.remove_tier(source_name)
        return True
    return False


def graduate_trial_in_config(source_name: str) -> bool:
    """Remove trial=True flag from source (graduates to permanent).

    Also moves the graduated source from its trial tier to 'standard' in
    digest-tuning.json. Must be set_tier, not assign_default_tier: the latter
    no-ops on a source that already carries a tier, so a trial source admitted
    as commodity(0.6) would stay at 0.6 forever after graduating.
    """
    with open(SOURCES_FILE, encoding="utf-8") as f:
        config = json.load(f)

    found = False
    for s in config["news_sources"]["rss_feeds"]:
        if s.get("name") == source_name and s.get("trial"):
            del s["trial"]
            found = True
            break
    if found:
        _atomic_write(SOURCES_FILE, config)
        _reg.set_tier(source_name, _reg.DEFAULT_GRADUATE_TIER)
    return found


# ── stats aggregation ─────────────────────────────────────────────────────────

def aggregate_today_stats(source_name: str) -> dict:
    """Read trial-source-log.jsonl, sum today's fetched/selected for source_name."""
    today = _today()
    return aggregate_stats_for_range(source_name, today, today)[0]


def aggregate_stats_for_range(source_name: str, start_date: str, end_date: str) -> list:
    """Return one stats dict per date in [start_date, end_date] inclusive.
    Dates with no log entries get fetched=0/selected=0 so callers can blindly
    upsert each entry. Used by cmd_run to backfill day-1 (trial-creation-day)
    data, which would otherwise be lost — the day-1 cmd_run promotes the trial
    at the very end and never gets a chance to update its stats."""
    start = datetime.strptime(start_date, "%Y-%m-%d").date()
    end = datetime.strptime(end_date, "%Y-%m-%d").date()
    if end < start:
        return []

    by_date: dict = {}
    cursor = start
    while cursor <= end:
        by_date[cursor.isoformat()] = {"fetched": 0, "selected": 0}
        cursor += timedelta(days=1)

    if os.path.isfile(TRIAL_LOG_FILE):
        with open(TRIAL_LOG_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("source") != source_name:
                    continue
                entry_date = entry.get("ts", "")[:10]
                if entry_date not in by_date:
                    continue
                by_date[entry_date]["fetched"] += entry.get("fetched", 0)
                by_date[entry_date]["selected"] += entry.get("selected", 0)

    return [
        {"date": d, "fetched": v["fetched"], "selected": v["selected"]}
        for d, v in sorted(by_date.items())
    ]


# ── report generation ─────────────────────────────────────────────────────────

SCORE_DIMENSIONS = {
    "reliability": ("可靠性", "Feed 能否稳定访问、解析成功、文章数量充足（≥10 篇视为满分）"),
    "freshness": ("时效性", "最新文章距当前的时间，1.5h 内满分，超过 24h 得分趋近 0"),
    "content_quality": ("内容质量", "是否包含描述文本、作者、分类标签，描述越详细分越高"),
    "content_depth": ("内容深度", "描述文本平均长度，反映文章是否有实质内容而非标题党"),
    "authority": ("权威度", "基于来源知名度的固定评分，The Guardian 等主流媒体约 0.88"),
    "uniqueness": ("独特性", "与现有 40 个源在话题/地区/语言上的差异化程度，越互补越高"),
}


def _load_candidate_detail(url: str) -> dict:
    """Load candidate detail from rss-registry.json by URL."""
    try:
        registry = _reg.load_registry()
        return _reg.get_by_url(registry, url) or {}
    except Exception:
        return {}


def _build_score_rows(scores: dict) -> str:
    rows = ""
    dim_order = ["reliability", "freshness", "content_quality", "content_depth", "authority", "uniqueness"]
    for dim in dim_order:
        val = scores.get(dim)
        if val is None:
            continue
        label, explanation = SCORE_DIMENSIONS.get(dim, (dim, ""))
        bar_width = int(val * 80)
        bar_color = "#2e7d32" if val >= 0.9 else "#f57c00" if val >= 0.7 else "#c62828"
        rows += f"""
        <tr>
          <td style="padding:6px 10px;border-bottom:1px solid #eee;width:90px;"><strong>{label}</strong></td>
          <td style="padding:6px 10px;border-bottom:1px solid #eee;width:50px;text-align:center;font-weight:bold;color:{bar_color};">{val:.2f}</td>
          <td style="padding:6px 10px;border-bottom:1px solid #eee;">
            <div style="background:#eee;border-radius:3px;height:8px;margin-bottom:4px;">
              <div style="background:{bar_color};border-radius:3px;height:8px;width:{bar_width}px;"></div>
            </div>
            <span style="color:#666;font-size:12px;">{_html_escape(explanation)}</span>
          </td>
        </tr>"""
    return rows


def _build_stats_rows(stats: list, normal_daily_limit: int = None) -> str:
    rows = ""
    for d in stats:
        date = _html_escape(d.get("date", ""))
        fetched = d.get("fetched", 0)
        selected = d.get("selected", 0)
        rate = f"{selected/fetched*100:.0f}%" if fetched > 0 else "—"
        limit = fetch_anomaly_limit() if normal_daily_limit is None else normal_daily_limit * ANOMALY_TOLERANCE
        anomaly = fetched > limit
        note = " <span style='color:#f57c00;font-size:11px;'>*</span>" if anomaly else ""
        rows += (
            f"<tr>"
            f"<td style='padding:6px 12px;border-bottom:1px solid #eee;'>{date}</td>"
            f"<td style='padding:6px 12px;border-bottom:1px solid #eee;text-align:center;'>{fetched}{note}</td>"
            f"<td style='padding:6px 12px;border-bottom:1px solid #eee;text-align:center;'>{selected}</td>"
            f"<td style='padding:6px 12px;border-bottom:1px solid #eee;text-align:center;color:#555;'>{rate}</td>"
            f"</tr>"
        )
    return rows


def generate_report_html(trial: dict) -> str:
    # `trial` is the source object; trial-specific fields live in trial["trial"]
    trial_data = trial.get("trial", {})
    name = _html_escape(trial["name"])
    url = _html_escape(trial["url"])
    score = trial_data.get("candidate_score") or trial.get("scores", {}).get("final", 0)
    start = trial_data.get("start_date", "?")
    end = trial_data.get("end_date", "?")
    stats = trial_data.get("daily_stats", [])

    total_fetched = sum(d.get("fetched", 0) for d in stats)
    total_selected = sum(d.get("selected", 0) for d in stats)
    overall_rate = f"{total_selected/total_fetched*100:.0f}%" if total_fetched > 0 else "—"
    has_anomaly = any(d.get("fetched", 0) > fetch_anomaly_limit() for d in stats)

    candidate = _load_candidate_detail(trial.get("url", ""))
    scores = candidate.get("scores", {})
    validation = candidate.get("validation", {})
    score_rows = _build_score_rows(scores) if scores else ""
    stats_rows = _build_stats_rows(stats)
    now_str = datetime.now(BJT).strftime("%Y-%m-%d %H:%M BJT")

    validation_html = ""
    if validation:
        art_count = validation.get("article_count", "?")
        newest_h = validation.get("newest_age_hours")
        newest_h = newest_h if newest_h is not None else "?"
        avg_desc = validation.get("avg_description_length")
        avg_desc = avg_desc if avg_desc is not None else "?"
        newest_h_str = f"{newest_h:.1f}" if isinstance(newest_h, (int, float)) else "未知"
        avg_desc_str = f"{avg_desc:.0f}" if isinstance(avg_desc, (int, float)) else "未知"
        validation_html = f"""
<h3 style="color:#333;margin-top:24px;">发现时质量快照</h3>
<p style="color:#555;font-size:13px;margin-top:0;">以下数据为 RSS 源首次被发现时的实测结果，用于衡量其入选试用的客观依据。</p>
<table width="100%" cellpadding="0" cellspacing="0" style="background:#f8f9fa;border-radius:6px;padding:12px 16px;">
  <tr>
    <td style="padding:4px 8px;"><strong>可用文章数：</strong>{art_count} 篇（RSS feed 当时可抓取的总量）</td>
  </tr>
  <tr>
    <td style="padding:4px 8px;"><strong>最新文章时效：</strong>{newest_h_str}h 前发布（越低说明更新越及时）</td>
  </tr>
  <tr>
    <td style="padding:4px 8px;"><strong>平均描述长度：</strong>{avg_desc_str} 字符（反映文章是否有实质摘要，而非空标题）</td>
  </tr>
</table>"""

    anomaly_note = ""
    if has_anomaly:
        anomaly_note = """
<p style="color:#f57c00;font-size:12px;margin-top:8px;">
  * 标注日当天抓取数显著偏高，可能是该天 cron 多次触发或 feed 发布了大量补发文章，不代表常态。
</p>"""

    score_section = ""
    if score_rows:
        score_section = f"""
<h3 style="color:#333;margin-top:24px;">发现评分解析（综合 {score:.3f}）</h3>
<p style="color:#555;font-size:13px;margin-top:0;">
  发现评分由 RSS 源发现系统在首次检测时自动计算，决定是否进入试用队列（门槛 ≥ 0.85）。
</p>
<table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #ddd;border-radius:4px;border-collapse:collapse;">
  <thead>
    <tr style="background:#1a1a2e;color:#fff;">
      <th style="padding:8px 10px;text-align:left;">维度</th>
      <th style="padding:8px 10px;text-align:center;">得分</th>
      <th style="padding:8px 10px;text-align:left;">含义</th>
    </tr>
  </thead>
  <tbody>{score_rows}
  </tbody>
</table>"""

    return f"""MIME-Version: 1.0
Content-Type: text/html; charset=utf-8
Subject: [RSS试用报告] {trial['name']} — {TRIAL_DAYS}天试用结束
From: RSS Trial Manager <no-reply@163.com>

<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family:Arial,sans-serif;max-width:640px;margin:0 auto;padding:20px;color:#333;">

<h2 style="color:#1a1a2e;border-bottom:2px solid #e8e8e8;padding-bottom:8px;">
  📊 RSS 试用源 {TRIAL_DAYS} 天报告
</h2>

<table width="100%" cellpadding="0" cellspacing="0"
       style="background:#f8f9fa;border-radius:6px;padding:16px;margin-bottom:20px;">
  <tr><td style="padding:4px 0;"><strong>源名称：</strong>{name}</td></tr>
  <tr><td style="padding:4px 0;"><strong>RSS URL：</strong>
    <a href="{url}" style="color:#0066cc;">{url}</a></td></tr>
  <tr><td style="padding:4px 0;"><strong>类别：</strong>{_html_escape(trial.get("category","?"))} / {_html_escape(trial.get("language","?"))}</td></tr>
  <tr><td style="padding:4px 0;"><strong>试用期：</strong>{start} → {end}（{TRIAL_DAYS} 天）</td></tr>
</table>

<h3 style="color:#333;margin-top:0;">{TRIAL_DAYS} 天贡献统计</h3>
<p style="color:#555;font-size:13px;margin-top:0;">
  <strong>抓取数</strong>：每次 news 发送时从该源拉取的文章数（{fetch_cadence_text()}）。<br>
  <strong>入选数</strong>：通过 LLM 分类过滤、去重、配额竞争后真正出现在摘要邮件中的文章数。<br>
  入选率反映该源在竞争 100 篇文章配额时的实际贡献价值，并非越高越好，而是要稳定。
</p>
<table width="100%" cellpadding="0" cellspacing="0"
       style="border:1px solid #ddd;border-radius:4px;border-collapse:collapse;">
  <thead>
    <tr style="background:#1a1a2e;color:#fff;">
      <th style="padding:8px 12px;text-align:left;">日期</th>
      <th style="padding:8px 12px;text-align:center;">抓取数</th>
      <th style="padding:8px 12px;text-align:center;">入选数</th>
      <th style="padding:8px 12px;text-align:center;">入选率</th>
    </tr>
  </thead>
  <tbody>{stats_rows}
  </tbody>
  <tfoot>
    <tr style="background:#f0f0f0;font-weight:bold;">
      <td style="padding:8px 12px;">{TRIAL_DAYS} 天合计</td>
      <td style="padding:8px 12px;text-align:center;">{total_fetched}</td>
      <td style="padding:8px 12px;text-align:center;">{total_selected}</td>
      <td style="padding:8px 12px;text-align:center;">{overall_rate}</td>
    </tr>
  </tfoot>
</table>
{anomaly_note}

{validation_html}

{score_section}

<div style="margin-top:24px;padding:16px;background:#fff8e1;border-left:4px solid #f9a825;border-radius:0 4px 4px 0;">
  <strong>📋 下一步操作</strong><br><br>
  请根据 {TRIAL_DAYS} 天实际邮件体验判断是否保留此源：<br><br>
  <code style="background:#f0f0f0;padding:2px 6px;border-radius:3px;">
    python3 ~/global-news/rss-trial-manager.py keep
  </code>
  &nbsp;→&nbsp; 正式纳入（去掉试用标记）<br><br>
  <code style="background:#f0f0f0;padding:2px 6px;border-radius:3px;">
    python3 ~/global-news/rss-trial-manager.py remove
  </code>
  &nbsp;→&nbsp; 删除此源
</div>

<p style="color:#999;font-size:12px;margin-top:20px;">
  生成时间：{now_str}<br>
  RSS Trial Manager · global-news
</p>
</body>
</html>"""


def _render_auto_decision_html(trial: dict, kept: bool, total_selected: int,
                               smtp_user: str, mail_to: str) -> str:
    """Render the auto-decision email body. `trial` is the source object;
    trial-specific fields live in trial["trial"]."""
    trial_data = trial.get("trial", {})
    name = _html_escape(trial["name"])
    url = _html_escape(trial["url"])
    score = trial_data.get("candidate_score") or trial.get("scores", {}).get("final", 0)
    start = trial_data.get("start_date", "?")
    stats = trial_data.get("daily_stats", [])
    total_fetched = sum(d.get("fetched", 0) for d in stats)
    days_with_content = sum(1 for d in stats if d.get("selected", 0) > 0)
    overall_rate = f"{total_selected/total_fetched*100:.0f}%" if total_fetched > 0 else "—"
    now_str = datetime.now(BJT).strftime("%Y-%m-%d %H:%M BJT")
    decision_color = "#2e7d32" if kept else "#c62828"
    decision_label = "✅ 自动保留" if kept else "❌ 自动移除"
    min_selected, min_days = keep_gate()
    gate_summary = (
        f"保留门槛：≥ {min_selected} 篇入选 + ≥ {min_days} 天有产出（按每日 {SENDS_PER_DAY} 次发信折算）"
    )

    if kept:
        decision_reason = (
            f"{TRIAL_DAYS} 天内共 <strong>{total_selected}</strong> 篇文章成功入选摘要邮件，"
            f"覆盖 <strong>{days_with_content}</strong> 天有产出。"
            f"两道门槛均满足（{gate_summary}）。"
            f"说明该源在与其他 40 个源的配额竞争中持续有贡献，内容质量达标。"
        )
    else:
        volume_ok = total_selected >= min_selected
        distribution_ok = days_with_content >= min_days
        fail_bits = []
        if not volume_ok:
            fail_bits.append(f"入选数 {total_selected} 篇 < {min_selected} 篇")
        if not distribution_ok:
            fail_bits.append(
                f"产出天数 {days_with_content}/{len(stats)} 天 < "
                f"{min_days} 天")
        decision_reason = (
            f"{TRIAL_DAYS} 天内 <strong>{total_selected}</strong> 篇文章入选，"
            f"覆盖 <strong>{days_with_content}</strong> 天有产出。"
            f"未达保留标准：{'；'.join(fail_bits)}（{gate_summary}）。"
            f"说明该源贡献不足或发布节奏不稳定，无法在配额竞争中持续产出。"
        )

    candidate = _load_candidate_detail(trial.get("url", ""))
    scores = candidate.get("scores", {})
    score_rows = _build_score_rows(scores) if scores else ""

    score_section = ""
    if score_rows:
        score_section = f"""
<h3 style="color:#333;margin-top:24px;">发现评分解析（综合 {score:.3f}）</h3>
<p style="color:#555;font-size:13px;margin-top:0;">
  发现评分决定了该源是否有资格进入试用队列（门槛 ≥ 0.85）。
  综合评分高并不等于实际贡献大——试用期才是真实检验。
</p>
<table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #ddd;border-radius:4px;border-collapse:collapse;">
  <thead>
    <tr style="background:#1a1a2e;color:#fff;">
      <th style="padding:8px 10px;text-align:left;">维度</th>
      <th style="padding:8px 10px;text-align:center;">得分</th>
      <th style="padding:8px 10px;text-align:left;">含义</th>
    </tr>
  </thead>
  <tbody>{score_rows}</tbody>
</table>"""

    stats_rows = _build_stats_rows(stats)
    has_anomaly = any(d.get("fetched", 0) > fetch_anomaly_limit() for d in stats)
    anomaly_note = ""
    if has_anomaly:
        anomaly_note = (
            "<p style='color:#f57c00;font-size:12px;margin-top:6px;'>"
            "* 标注日抓取数偏高，可能是当天 cron 多次触发或 feed 集中补发，不代表常态。</p>"
        )

    return f"""MIME-Version: 1.0
Content-Type: text/html; charset=utf-8
Subject: [RSS试用] {trial['name']} — {decision_label}
From: RSS Trial Manager <{smtp_user}>
To: {mail_to}

<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:Arial,sans-serif;max-width:640px;margin:0 auto;padding:20px;color:#333;">

<h2 style="border-bottom:2px solid #e8e8e8;padding-bottom:8px;">📊 RSS {TRIAL_DAYS} 天试用结果</h2>

<div style="padding:14px 16px;background:{decision_color};color:#fff;border-radius:4px;font-size:17px;font-weight:bold;margin-bottom:16px;">
  {decision_label} — {name}
</div>

<p style="color:#444;line-height:1.7;margin-bottom:20px;">{decision_reason}</p>

<table width="100%" cellpadding="0" cellspacing="0" style="background:#f8f9fa;border-radius:6px;padding:14px 16px;margin-bottom:20px;">
  <tr><td style="padding:4px 0;"><strong>RSS URL：</strong><a href="{url}" style="color:#0066cc;">{url}</a></td></tr>
  <tr><td style="padding:4px 0;"><strong>发现评分：</strong>{score:.3f}（发现系统综合打分，≥ 0.85 才进入试用队列）</td></tr>
  <tr><td style="padding:4px 0;"><strong>类别：</strong>{_html_escape(trial.get("category","?"))} / {_html_escape(trial.get("language","?"))}</td></tr>
  <tr><td style="padding:4px 0;"><strong>试用期：</strong>{start} → {_today()}（{TRIAL_DAYS} 天）</td></tr>
</table>

<h3 style="margin-bottom:4px;">{TRIAL_DAYS} 天贡献统计</h3>
<p style="color:#555;font-size:13px;margin-top:0;">
  <strong>抓取数</strong>：每次 news 发送从该源拉取的文章数（{fetch_cadence_text()}）。<br>
  <strong>入选数</strong>：经 LLM 分类 + 去重 + 地区配额竞争后真正出现在邮件中的文章数。<br>
  入选率衡量该源在 40 个源中的实际竞争力，稳定且高于 50% 是理想状态。
</p>
<table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #ddd;border-collapse:collapse;">
  <thead><tr style="background:#1a1a2e;color:#fff;">
    <th style="padding:8px 12px;text-align:left;">日期</th>
    <th style="padding:8px 12px;text-align:center;">抓取数</th>
    <th style="padding:8px 12px;text-align:center;">入选数</th>
    <th style="padding:8px 12px;text-align:center;">入选率</th>
  </tr></thead>
  <tbody>{stats_rows}</tbody>
  <tfoot><tr style="background:#f0f0f0;font-weight:bold;">
    <td style="padding:8px 12px;">{TRIAL_DAYS} 天合计</td>
    <td style="padding:8px 12px;text-align:center;">{total_fetched}</td>
    <td style="padding:8px 12px;text-align:center;">{total_selected}</td>
    <td style="padding:8px 12px;text-align:center;">{overall_rate}</td>
  </tr></tfoot>
</table>
{anomaly_note}

{score_section}

<p style="color:#999;font-size:12px;margin-top:24px;">生成时间：{now_str} · RSS Trial Manager · global-news</p>
</body></html>"""


def send_auto_decision_email(trial: dict, kept: bool, total_selected: int) -> bool:
    """Send auto-decision notification email (keep or remove)."""
    env = _load_env()
    smtp_user = env.get("SMTP_USER_163", env.get("SMTP_USER", ""))
    smtp_pass = env.get("SMTP_PASS_163", env.get("SMTP_PASS", ""))
    mail_to = env.get("REPORT_EMAIL", env.get("MAIL_TO", smtp_user))

    if not smtp_user or not smtp_pass:
        print("ERROR: SMTP credentials not found in env", file=sys.stderr)
        return False

    html = _render_auto_decision_html(trial, kept, total_selected, smtp_user, mail_to)

    fd, mail_file = tempfile.mkstemp(suffix=".eml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(html)
        result = subprocess.run(
            ["curl", "--silent", "--ssl-reqd", "--max-time", "30",
             "--url", "smtps://smtp.163.com:465",
             "--user", f"{smtp_user}:{smtp_pass}",
             "--mail-from", smtp_user,
             "--mail-rcpt", mail_to,
             "--upload-file", mail_file],
            capture_output=True, text=True, timeout=45,
        )
        if result.returncode == 0:
            print(f"Auto-decision email sent to {mail_to}")
            return True
        print(f"Email failed: {result.stderr}", file=sys.stderr)
        return False
    except Exception as e:
        print(f"Email error: {e}", file=sys.stderr)
        return False
    finally:
        if os.path.exists(mail_file):
            os.unlink(mail_file)


def send_report_email(trial: dict) -> bool:
    env = _load_env()
    smtp_user = env.get("SMTP_USER_163", "")
    smtp_pass = env.get("SMTP_PASS_163", "")
    mail_to = env.get("REPORT_EMAIL", smtp_user)

    if not smtp_user or not smtp_pass:
        print("ERROR: SMTP credentials not found in env", file=sys.stderr)
        return False

    html = generate_report_html(trial)
    # Replace placeholder From header with real address
    html = html.replace("no-reply@163.com", smtp_user)
    # Inject To: header (RFC 2822 requires it; missing causes spam filtering)
    html = html.replace(f"From: RSS Trial Manager <{smtp_user}>",
                        f"From: RSS Trial Manager <{smtp_user}>\nTo: {mail_to}")

    fd, mail_file = tempfile.mkstemp(suffix=".eml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(html)
        result = subprocess.run(
            [
                "curl", "--silent", "--ssl-reqd",
                "--max-time", "30",
                "--url", f"smtps://smtp.163.com:465",
                "--user", f"{smtp_user}:{smtp_pass}",
                "--mail-from", smtp_user,
                "--mail-rcpt", mail_to,
                "--upload-file", mail_file,
            ],
            capture_output=True, text=True, timeout=45,
        )
        if result.returncode == 0:
            print(f"Report email sent to {mail_to}")
            return True
        else:
            print(f"Email failed: {result.stderr}", file=sys.stderr)
            return False
    except Exception as e:
        print(f"Email error: {e}", file=sys.stderr)
        return False
    finally:
        if os.path.exists(mail_file):
            os.unlink(mail_file)


# ── commands ──────────────────────────────────────────────────────────────────

def cmd_run() -> None:
    """Normal daily run: update stats and check expiry for each active trial,
    then optionally promote one new candidate (up to MAX_CONCURRENT_TRIALS,
    max one promotion per day, category-mutex against active trials)."""
    registry = _reg.load_registry()
    today = _today()
    actives = _reg.get_active_trials(registry)

    # 1. Backfill stats for [start_date, today] + check expiry for each active trial
    for active in actives:
        name = active["name"]
        start_date = active["trial"]["start_date"]
        range_stats = aggregate_stats_for_range(name, start_date, today)
        for day_stats in range_stats:
            _reg.update_trial_stats(registry, name, day_stats)
        _reg.save_registry(registry)
        # Re-read this specific source after stats update
        active = _reg.get_by_url(registry, active["url"])
        trial = active["trial"]
        stats = trial.get("daily_stats", [])
        today_stats = next((s for s in range_stats if s["date"] == today),
                           {"fetched": 0, "selected": 0})
        print(f"[trial-manager] {name}: day {len(stats)}/{TRIAL_DAYS}"
              f" — today fetched={today_stats['fetched']} selected={today_stats['selected']}")

        start = datetime.strptime(trial["start_date"], "%Y-%m-%d").replace(tzinfo=BJT)
        elapsed_days = (datetime.now(BJT) - start).days
        if elapsed_days >= TRIAL_DAYS and not trial.get("auto_decided"):
            total_selected = sum(d.get("selected", 0) for d in stats)
            days_with_content = sum(1 for d in stats if d.get("selected", 0) > 0)
            min_selected, min_days = keep_gate()
            volume_ok = total_selected >= min_selected
            distribution_ok = days_with_content >= min_days
            kept = volume_ok and distribution_ok
            outcome = "auto-graduated" if kept else "auto-removed"
            if kept:
                graduate_trial_in_config(name)
                _reg.set_production_config(registry, name, keywords=[], limit=3)
                print(f"[trial-manager] Auto-keep '{name}' "
                      f"({total_selected} selected >= {min_selected}, "
                      f"{days_with_content}/{len(stats)} days with content "
                      f">= {min_days})")
            else:
                remove_trial_from_config(name)
                fail_reasons = []
                if not volume_ok:
                    fail_reasons.append(
                        f"volume {total_selected} < {min_selected}")
                if not distribution_ok:
                    fail_reasons.append(
                        f"distribution {days_with_content} < "
                        f"{min_days} days")
                print(f"[trial-manager] Auto-remove '{name}' "
                      f"({'; '.join(fail_reasons)})")
            _reg.end_trial(registry, name, outcome=outcome, kept=kept, today=today)
            _reg.save_registry(registry)
            send_auto_decision_email(active, kept, total_selected)

    # 2. Promote up to one new candidate if a slot is open
    actives_after = _reg.get_active_trials(registry)
    if len(actives_after) >= MAX_CONCURRENT_TRIALS:
        print(f"[trial-manager] {len(actives_after)}/{MAX_CONCURRENT_TRIALS} trial slots in use. "
              f"No promotion.")
        return

    # Daily promotion budget: at most one new trial starts per day
    promoted_today = any(
        a.get("trial", {}).get("start_date") == today
        for a in actives_after
    )
    if promoted_today:
        print(f"[trial-manager] Already promoted one trial today. "
              f"No further promotion until tomorrow.")
        return

    # Category mutex: skip candidates whose category matches an active trial
    active_categories = {a.get("category") for a in actives_after if a.get("category")}
    candidates = _reg.get_promotable(registry, PROMOTE_THRESHOLD,
                                     exclude_categories=active_categories)
    if not candidates:
        if active_categories:
            print(f"[trial-manager] No promotable candidates outside categories "
                  f"{sorted(active_categories)} (score >= {PROMOTE_THRESHOLD}).")
        else:
            print(f"[trial-manager] No promotable candidates (score >= {PROMOTE_THRESHOLD}).")
        return

    best = candidates[0]
    score = (best.get("scores") or {}).get("final", 0)
    print(f"[trial-manager] Promoting '{best['name']}' (score={score:.3f}, "
          f"category={best.get('category', '?')}) to trial...")

    add_trial_to_config(best)
    _reg.start_trial(registry, best, today)
    _reg.save_registry(registry)

    print(f"[trial-manager] '{best['name']}' added to news-sources-config.json "
          f"(trial=true). Trial runs until "
          f"{(datetime.now(BJT) + timedelta(days=TRIAL_DAYS)).strftime('%Y-%m-%d')}.")


def cmd_status() -> None:
    """Print current trial state."""
    registry = _reg.load_registry()
    active = _reg.get_active_trial(registry)
    if not active:
        print("No active trial.")
        candidates = _reg.get_promotable(registry, PROMOTE_THRESHOLD)
        print(f"Next in queue: {len(candidates)} candidates with score >= {PROMOTE_THRESHOLD}")
        if candidates:
            best = candidates[0]
            print(f"  → '{best['name']}' score={(best.get('scores') or {}).get('final', 0):.3f}")
        return

    trial = active["trial"]
    start = datetime.strptime(trial["start_date"], "%Y-%m-%d").replace(tzinfo=BJT)
    elapsed = (datetime.now(BJT) - start).days
    stats = trial.get("daily_stats", [])
    total_fetched = sum(d.get("fetched", 0) for d in stats)
    total_selected = sum(d.get("selected", 0) for d in stats)

    print(f"Active trial: {active['name']}")
    print(f"  URL:     {active['url']}")
    print(f"  Score:   {trial['candidate_score']:.3f}")
    print(f"  Started: {trial['start_date']}  (day {elapsed+1}/{TRIAL_DAYS})")
    print(f"  Stats:   {total_fetched} fetched, {total_selected} selected over {len(stats)} days")
    print(f"  Report:  {'sent' if trial.get('report_sent') else 'pending'}")


def _resolve_active_trial_for_admin(actives: list, action: str) -> dict:
    """Pick which active trial a manual admin command should target.

    - 0 actives → exit 0 with message
    - 1 active and no name given → use it
    - 2+ actives → require explicit name argument; otherwise exit 1
    """
    name_arg = sys.argv[2] if len(sys.argv) >= 3 else None
    if not actives:
        print(f"No active trial to {action}.")
        sys.exit(0)
    if name_arg:
        match = next((a for a in actives if a["name"] == name_arg), None)
        if match is None:
            print(f"ERROR: '{name_arg}' is not an active trial. "
                  f"Active: {[a['name'] for a in actives]}", file=sys.stderr)
            sys.exit(1)
        return match
    if len(actives) > 1:
        print(f"ERROR: {len(actives)} active trials — name required. "
              f"Usage: rss-trial-manager.py {action} \"<source name>\". "
              f"Active: {[a['name'] for a in actives]}", file=sys.stderr)
        sys.exit(1)
    return actives[0]


def cmd_remove() -> None:
    """Remove an active trial source from news config and close trial as rejected.

    Usage: rss-trial-manager.py remove [<source name>]
    Name is required when MAX_CONCURRENT_TRIALS > 1 and 2+ trials are active.
    """
    registry = _reg.load_registry()
    actives = _reg.get_active_trials(registry)
    target = _resolve_active_trial_for_admin(actives, "remove")
    name = target["name"]

    removed = remove_trial_from_config(name)
    if removed:
        print(f"Removed '{name}' from news-sources-config.json.")
    else:
        print(f"WARNING: '{name}' not found in config (may already be removed).")

    _reg.end_trial(registry, name, outcome="removed", kept=False, today=_today(), auto_decided=False)
    _reg.save_registry(registry)
    print("Trial closed as 'removed'. Registry updated.")


def cmd_keep() -> None:
    """Graduate an active trial to permanent source (remove trial flag).

    Usage: rss-trial-manager.py keep [<source name>]
    Name is required when MAX_CONCURRENT_TRIALS > 1 and 2+ trials are active.
    """
    registry = _reg.load_registry()
    actives = _reg.get_active_trials(registry)
    target = _resolve_active_trial_for_admin(actives, "keep")
    name = target["name"]

    graduated = graduate_trial_in_config(name)
    if graduated:
        print(f"'{name}' graduated to permanent source.")
    else:
        print(f"WARNING: '{name}' trial flag not found in config.")

    _reg.end_trial(registry, name, outcome="graduated", kept=True, today=_today(), auto_decided=False)
    _reg.set_production_config(registry, name, keywords=[], limit=3)
    _reg.save_registry(registry)
    print("Trial closed as 'graduated'. Source is now permanent.")


def cmd_retry() -> None:
    """Reset a previously auto-removed trial source back to 'discovered' so it
    can be re-trialled.

    Use case: a source was auto-rejected because its feed was down during the
    trial window, or because the 4-stage classifier happened to drop all its
    articles into quota-trimmed regions. Once the transient cause is resolved,
    `retry <name>` clears the trial metadata and makes the source eligible for
    promotion again at the next discovery run.

    Eligible: trial.outcome == 'auto-removed', or a source that reached production
    and was later demoted for a *technical* reason (persistent 403/timeout/DNS) —
    rss-production-review's revival probe reports those as alive again, and without
    this path the only way back into the queue is hand-editing registry JSON.

    Not eligible: quality rejections (pool-cap, rotation-group-laggard, zombie,
    duplicate…, see _reg.QUALITY_REJECT_MARKERS). Those are deliberate decisions —
    a source voted out for a bottom-of-group selection rate must not slip back in
    through retry. A blank reject_reason counts as quality too: an unexplained
    demotion doesn't get auto-forgiven.

    Usage: rss-trial-manager.py retry "<source name>"
    """
    if len(sys.argv) < 3:
        print("Usage: rss-trial-manager.py retry \"<source name>\"", file=sys.stderr)
        sys.exit(1)
    name = sys.argv[2]

    # Re-read REGISTRY_FILE from the module at call time so tests can patch it.
    registry_path = _reg.REGISTRY_FILE
    registry = _reg.load_registry(registry_path)
    target = next(
        (s for s in _reg.get_sources(registry) if s.get("name") == name),
        None,
    )
    if target is None:
        print(f"ERROR: source '{name}' not found in registry.", file=sys.stderr)
        sys.exit(1)

    prior_trial = target.get("trial") or {}
    was_auto_removed = prior_trial.get("outcome") == "auto-removed"
    # 曾进过生产、因技术原因（403/timeout/DNS…）被摘的源同样可以回队列——
    # 复活探测报了它活过来，却没有入口能送它回去，就只能手改 registry JSON。
    was_technically_demoted = bool(target.get("production")) and not _reg.is_quality_rejection(target)
    if target.get("status") != "rejected" or not (was_auto_removed or was_technically_demoted):
        print(f"ERROR: '{name}' is not retry-eligible "
              f"(status={target.get('status')}, outcome={prior_trial.get('outcome')}, "
              f"reject_reason={target.get('reject_reason')}). Only auto-removed trials "
              f"or technically-demoted production sources can be retried.", file=sys.stderr)
        sys.exit(1)

    # Preserve the old trial run as history on the source for audit trail
    history = target.setdefault("trial_history", [])
    history.append(prior_trial)

    # Reset for re-entry into the trial queue
    target["status"] = "discovered"
    target["trial"] = None
    target.pop("reject_reason", None)

    _reg.save_registry(registry, registry_path)
    print(f"Reset '{name}' → status=discovered, trial cleared ({len(history)} prior trial run(s) archived).")
    print("It will be re-considered at the next rss-trial-manager run "
          "if its score remains ≥ PROMOTE_THRESHOLD.")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "run":
        cmd_run()
    elif cmd == "status":
        cmd_status()
    elif cmd == "remove":
        cmd_remove()
    elif cmd == "keep":
        cmd_keep()
    elif cmd == "retry":
        cmd_retry()
    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        print("Usage: rss-trial-manager.py [run|status|remove|keep|retry <name>]",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
