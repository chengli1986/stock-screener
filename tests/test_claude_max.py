#!/usr/bin/env python3
"""call_claude_max must run the CLI isolated (2026-12-22).

It is pure text completion for research-peers (monthly) and research-report-data
(yearly). Cron starts them in $HOME, whose auto-memory index is the main
~/.claude memory, and `--allowedTools ""` only pre-approved nothing: the tools
were still there. The contract pinned here: no tools, no account MCP connectors,
auto-memory off, a private empty cwd that is gone afterwards, and no API key.
"""
import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("_claude_max", REPO / "scripts" / "_claude_max.py")
cm = importlib.util.module_from_spec(spec)
sys.modules["_claude_max_under_test"] = cm
spec.loader.exec_module(cm)


def _capture(monkeypatch, returncode=0, stdout="ok\n"):
    seen = {}

    def fake_run(cmd, **kw):
        cwd = Path(kw["cwd"])
        seen.update(cmd=cmd, env=kw["env"], cwd=cwd, cwd_mode=stat.S_IMODE(cwd.stat().st_mode),
                    cwd_entries=list(cwd.iterdir()))
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="boom")

    monkeypatch.setattr(cm.subprocess, "run", fake_run)
    return seen


def test_no_tools_no_mcp(monkeypatch):
    seen = _capture(monkeypatch)
    assert cm.call_claude_max("p", model="sonnet") == "ok"
    cmd = seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in cmd
    assert "--no-session-persistence" in cmd
    assert "--allowedTools" not in cmd
    assert cmd[cmd.index("--model") + 1] == "sonnet"


def test_auto_memory_off_and_no_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-pass")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "0")
    seen = _capture(monkeypatch)
    cm.call_claude_max("p")
    env = seen["env"]
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDECODE" not in env


def test_runs_in_private_empty_cwd_removed_afterwards(monkeypatch):
    seen = _capture(monkeypatch)
    cm.call_claude_max("p")
    assert seen["cwd"] != Path.home()
    assert seen["cwd_mode"] == 0o700
    assert seen["cwd_entries"] == []
    assert not seen["cwd"].exists()


def test_cwd_removed_on_failure_too(monkeypatch):
    seen = _capture(monkeypatch, returncode=1)
    with pytest.raises(RuntimeError, match="exit 1"):
        cm.call_claude_max("p")
    assert not seen["cwd"].exists()
