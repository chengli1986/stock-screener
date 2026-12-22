#!/usr/bin/env python3
"""Shared helper — call Claude via Claude Code CLI on Max Plan (zero API billing).

研报模块的 LLM 调用统一走 Max 订阅：strip ANTHROPIC_API_KEY 让 `claude` CLI
回落到 Max OAuth（与 wrapper-fetcher-synthesis / narrative wrapper 同一模式）。
用户明确要求：有 API key 也不使用按量计费，全部走 Max 订阅。
"""
import os
import subprocess
import tempfile

_CLAUDE_BIN_DIR = os.path.expanduser("~/.npm-global/bin")


def call_claude_max(prompt: str, *, model: str | None = None, timeout: int = 120) -> str:
    """Run `claude --print` on Max Plan and return stdout text.

    ANTHROPIC_API_KEY / CLAUDECODE are stripped so the CLI uses Max OAuth (no API
    billing). Raises RuntimeError on timeout or non-zero exit.

    Isolation (2026-12-22): pure text completion, so the CLI gets no tools
    (`--tools ""` — the old `--allowedTools ""` only pre-approved nothing and left
    the tools there), no account MCP connectors (`--strict-mcp-config`), auto-memory
    off, and a private empty cwd (0700, removed afterwards). Cron starts these jobs
    in $HOME, whose auto-memory index is the main ~/.claude memory.
    `--no-session-persistence`: no transcript (each random cwd would otherwise get
    its own ~/.claude/projects/-tmp-claude-max-*/ dir; before, they piled into $HOME's).
    """
    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("CLAUDECODE", None)
    env["PATH"] = _CLAUDE_BIN_DIR + os.pathsep + env.get("PATH", "")

    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"

    cmd = ["claude", "--print", "--tools", "", "--strict-mcp-config", "--no-session-persistence"]
    if model:
        cmd += ["--model", model]
    try:
        with tempfile.TemporaryDirectory(prefix="claude-max-") as cwd:  # mkdtemp → 0700
            proc = subprocess.run(
                cmd, input=prompt, capture_output=True, text=True,
                env=env, timeout=timeout, cwd=cwd,
            )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"claude CLI timed out after {timeout}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(
            f"claude CLI failed (exit {proc.returncode}): {proc.stderr.strip()[:300]}"
        )
    return proc.stdout.strip()
