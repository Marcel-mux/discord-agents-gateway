"""Async subprocess runner for the OpenAI Codex CLI (`codex exec`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from codex_gateway.formatting import parse_codex_event
from gateway_common.turns import ChannelTurns, terminate

ProgressCallback = Callable[[str, str], Awaitable[None]]


@dataclass
class CodexRunResult:
    """Outcome of a single `codex exec` execution."""

    response: str
    thread_id: str | None = None
    duration_seconds: float | None = None
    exit_code: int = 0
    error: str | None = None
    cancelled: bool = False
    usage: dict[str, int] | None = None
    context_tokens: int | None = None


def build_codex_command(
    codex_bin: str,
    prompt: str,
    *,
    thread_id: str | None = None,
    workdir: Path | None = None,
    sandbox: str = "workspace-write",
    approval_policy: str = "never",
    model: str | None = None,
    effort: str | None = None,
    skip_git_check: bool = True,
    images: list[Path] | None = None,
    extra_dirs: list[Path] | None = None,
) -> list[str]:
    """Construct `codex exec` (or `codex exec resume`) CLI arguments."""
    cmd = [codex_bin, "exec"]
    if thread_id:
        cmd.append("resume")

    cmd.append("--json")

    if workdir is not None and not thread_id:
        cmd.extend(["-C", str(workdir)])

    if not thread_id:
        cmd.extend(["-s", sandbox])

    if approval_policy:
        cmd.extend(["-c", f'approval_policy="{approval_policy}"'])

    if model:
        cmd.extend(["-m", model.strip()])

    if effort:
        cmd.extend(["--effort", effort.strip()])

    if skip_git_check:
        cmd.append("--skip-git-repo-check")

    if not thread_id:
        for d in extra_dirs or ():
            cmd.extend(["--add-dir", str(d)])

    for img in images or ():
        cmd.extend(["-i", str(img)])

    if thread_id:
        cmd.append(thread_id)

    cmd.append(prompt)
    return cmd


def _item_status_label(item_type: str | None, command: str | None, tool_name: str | None) -> str:
    if item_type == "command_execution":
        short_cmd = (command or "shell").strip()
        if len(short_cmd) > 60:
            short_cmd = short_cmd[:57] + "..."
        return f"🛠️ Running `{short_cmd}`..."
    if item_type == "tool_call":
        return f"🛠️ Tool `{tool_name or 'exec'}`..."
    if item_type == "file_change":
        return "📝 Editing files..."
    if item_type == "web_search":
        return "🌐 Searching web..."
    if item_type == "reasoning":
        return "🧠 Thinking..."
    if item_type == "agent_message":
        return "✍️ Writing response..."
    return "⏳ Codex working..."


class CodexRunner:
    """Manages active `codex exec` subprocesses per Discord channel."""

    def __init__(self, codex_bin: str = "codex") -> None:
        self.codex_bin = codex_bin
        self.turns = ChannelTurns()

    def is_running(self, channel_id: int) -> bool:
        return self.turns.busy(channel_id)

    async def stop(self, channel_id: int) -> bool:
        return await self.turns.stop(channel_id)

    async def run_prompt(
        self,
        channel_id: int,
        prompt: str,
        *,
        workdir: Path,
        thread_id: str | None = None,
        sandbox: str = "workspace-write",
        approval_policy: str = "never",
        model: str | None = None,
        effort: str | None = None,
        skip_git_check: bool = True,
        timeout_seconds: int = 0,
        images: list[Path] | None = None,
        extra_dirs: list[Path] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> CodexRunResult:
        cmd = build_codex_command(
            self.codex_bin,
            prompt,
            thread_id=thread_id,
            workdir=workdir,
            sandbox=sandbox,
            approval_policy=approval_policy,
            model=model,
            effort=effort,
            skip_git_check=skip_git_check,
            images=images,
            extra_dirs=extra_dirs,
        )

        started_at = time.monotonic()
        with self.turns.reserve(channel_id) as turn:
            try:
                async with turn.spawn(cmd, workdir, stdin=asyncio.subprocess.DEVNULL) as proc:
                    if proc is None:
                        return CodexRunResult(response="", thread_id=thread_id, cancelled=True)
                    result = await self._read_output(proc, thread_id, on_progress, timeout_seconds, started_at)
            except (OSError, ValueError) as exc:
                return CodexRunResult(
                    response="", thread_id=thread_id, error=str(exc), exit_code=1,
                    cancelled=turn.cancelled,
                )
            result.cancelled = turn.cancelled
            if result.cancelled:
                result.error = None
            return result

    async def _read_output(
        self,
        proc: asyncio.subprocess.Process,
        thread_id: str | None,
        on_progress: ProgressCallback | None,
        timeout_seconds: int,
        started_at: float,
    ) -> CodexRunResult:
        commentary_parts: list[str] = []
        activity_lines: list[str] = []
        final_answer: str | None = None
        last_agent_text: str | None = None
        observed_thread_id = thread_id
        error_msg: str | None = None
        pending_error: str | None = None
        last_usage: dict[str, int] | None = None
        last_context_tokens: int | None = None

        async def _read_stderr() -> str:
            if proc.stderr is None:
                return ""
            raw = await proc.stderr.read()
            return raw.decode("utf-8", errors="replace").strip()

        stderr_task = asyncio.create_task(_read_stderr())

        async def _consume_stdout() -> None:
            nonlocal observed_thread_id, final_answer, last_agent_text, error_msg
            nonlocal last_usage, last_context_tokens, pending_error
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace")
                ev = parse_codex_event(line)
                if ev is None:
                    continue

                if ev.thread_id:
                    observed_thread_id = ev.thread_id

                if ev.event_type in ("item.started", "item.updated"):
                    status = _item_status_label(ev.item_type, ev.command, ev.tool_name)
                    if ev.item_type not in ("agent_message", "reasoning", None):
                        if not activity_lines or activity_lines[-1] != status:
                            activity_lines.append(status)
                            if len(activity_lines) > 6:
                                activity_lines.pop(0)
                    if on_progress is not None:
                        preview_sections = ["\n".join(activity_lines)] if activity_lines else []
                        if commentary_parts:
                            preview_sections.append("\n\n".join(commentary_parts))
                        await on_progress("\n\n".join(preview_sections), status)
                elif ev.event_type == "item.completed":
                    if ev.item_type == "agent_message" and ev.text:
                        last_agent_text = ev.text
                        if ev.phase == "final_answer":
                            final_answer = ev.text
                        else:
                            commentary_parts.append(ev.text)
                        if on_progress is not None:
                            preview_sections = ["\n".join(activity_lines)] if activity_lines else []
                            preview_sections.append("\n\n".join(commentary_parts) if commentary_parts else ev.text)
                            await on_progress("\n\n".join(preview_sections), "✍️ Writing response...")
                    elif ev.item_type == "command_execution" and on_progress is not None:
                        preview_sections = ["\n".join(activity_lines)] if activity_lines else []
                        if commentary_parts:
                            preview_sections.append("\n\n".join(commentary_parts))
                        await on_progress("\n\n".join(preview_sections), "⏳ Analyzing output...")
                elif ev.event_type == "turn.completed":
                    # The CLI can emit recoverable connection errors before succeeding.
                    pending_error = None
                    if ev.usage:
                        last_usage = ev.usage
                        last_context_tokens = ev.usage.get("input_tokens")
                elif ev.event_type == "turn.failed":
                    error_msg = ev.error_message or "Unknown Codex error"
                elif ev.event_type == "error":
                    pending_error = ev.error_message or "Unknown Codex error"

        try:
            if timeout_seconds > 0:
                await asyncio.wait_for(_consume_stdout(), timeout=timeout_seconds)
            else:
                await _consume_stdout()
            exit_code = await proc.wait()
            stderr_text = await stderr_task
        except asyncio.TimeoutError:
            await terminate(proc)
            exit_code = proc.returncode or 124
            stderr_text = await stderr_task
            error_msg = f"Codex timed out after {timeout_seconds}s"
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stderr_task

        duration_seconds = time.monotonic() - started_at

        response_text = (final_answer or last_agent_text or "\n\n".join(commentary_parts)).strip()
        error_msg = error_msg or pending_error
        if exit_code != 0 and not error_msg:
            error_msg = stderr_text or f"codex exited with code {exit_code}"

        return CodexRunResult(
            response=response_text,
            thread_id=observed_thread_id,
            duration_seconds=duration_seconds,
            exit_code=exit_code,
            error=error_msg,
            usage=last_usage,
            context_tokens=_read_thread_context_tokens(observed_thread_id) or last_context_tokens,
        )


def _read_thread_context_tokens(
    thread_id: str | None,
    sessions_dir: Path | None = None,
) -> int | None:
    """Read the true last_token_usage.input_tokens from Codex's rollout log for thread_id."""
    if not thread_id:
        return None
    root = sessions_dir or (Path.home() / ".codex" / "sessions")
    if not root.is_dir():
        return None
    matches = sorted(root.rglob(f"*{thread_id}.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not matches:
        return None
    try:
        lines = matches[0].read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if '"token_count"' not in line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if data.get("type") != "event_msg":
            continue
        payload = data.get("payload") or {}
        if payload.get("type") != "token_count":
            continue
        info = payload.get("info") or {}
        last_usage = info.get("last_token_usage") or {}
        tokens = last_usage.get("input_tokens")
        if isinstance(tokens, int):
            return tokens
    return None
