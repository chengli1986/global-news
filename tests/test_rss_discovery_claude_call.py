"""The discovery script's Claude call must run with auto-memory off and no extra MCP servers.

Why (2026-12-22): the session reads untrusted web pages with Bash/Write allowed.
With auto-memory on, the CLI's system prompt tells it it may save notes to
~/.claude/projects/-home-ubuntu-global-news/memory/ (the 2026-12-13 cron run
created that directory). --strict-mcp-config drops the account-level connectors
(Gmail, Drive, ...) that would otherwise be attached; WebSearch/WebFetch are
built-in tools and stay.

The test runs the script's real invocation line (not a copy of it) against a
fake CLAUDE_BIN that records its argv and environment. The whole script is not
run: its post-AI phase runs the trial manager and git push unconditionally.
"""
import os
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "rss-source-discovery.sh"


def _invocation_line() -> str:
    lines = [ln for ln in SCRIPT.read_text(encoding="utf-8").splitlines()
             if re.search(r'"\$CLAUDE_BIN"\s+-p\b', ln) and not ln.lstrip().startswith("#")]
    assert len(lines) == 1, f"expected exactly one claude invocation, found {lines}"
    return lines[0]


def _run_invocation(tmp_path, extra_env=None):
    record = tmp_path / "record"
    fake = tmp_path / "fake-claude"
    fake.write_text('#!/bin/bash\n'
                    'printf "MEM=%s\\n" "${CLAUDE_CODE_DISABLE_AUTO_MEMORY-unset}" > "$RECORD"\n'
                    'for a in "$@"; do printf "ARG=%s\\n" "$a" >> "$RECORD"; done\n')
    fake.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_DISABLE_AUTO_MEMORY"}
    env.update({"RECORD": str(record), "CLAUDE_BIN": str(fake), "PROMPT": "p"}, **(extra_env or {}))
    r = subprocess.run(["bash", "-c", _invocation_line()], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = record.read_text().splitlines()
    mem = out[0].split("=", 1)[1]
    args = [ln.split("=", 1)[1] for ln in out[1:]]
    return mem, args


def test_claude_runs_with_auto_memory_off(tmp_path):
    mem, _ = _run_invocation(tmp_path)
    assert mem == "1"


def test_auto_memory_off_even_if_caller_sets_zero(tmp_path):
    mem, _ = _run_invocation(tmp_path, {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "0"})
    assert mem == "1"


def test_claude_runs_with_strict_mcp_and_unchanged_tools(tmp_path):
    _, args = _run_invocation(tmp_path)
    assert "--strict-mcp-config" in args
    assert args[args.index("--allowedTools") + 1] == "Bash(*),Write(*),Read(*),WebSearch,WebFetch"
    assert args[args.index("--model") + 1] == "sonnet"
    assert args[-1] == "p"
