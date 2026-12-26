"""Formatting utilities for Discord limits and Codex CLI JSONL event parsing."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DISCORD_MAX_LEN = 1950
DISCORD_MAX_ATTACHMENTS = 10
CHANNEL_MENTION_RE = re.compile(r"<#(\d+)>")
MEDIA_DIRECTIVE_RE = re.compile(r"^\s*MEDIA:\s*(.+?)\s*$")
_SENSITIVE_FILENAMES = frozenset({"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "shadow", "sudoers"})
_SENSITIVE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx"})


@dataclass
class CodexStreamEvent:
    """Normalized event parsed from one `codex exec --json` NDJSON line."""

    event_type: str
    thread_id: str | None = None
    item_type: str | None = None
    item_status: str | None = None
    text: str | None = None
    phase: str | None = None
    command: str | None = None
    tool_name: str | None = None
    error_message: str | None = None
    usage: dict[str, int] | None = None


def _parse_usage(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    parsed: dict[str, int] = {}
    for key in (
        "input_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
    ):
        val = raw.get(key)
        if isinstance(val, (int, float)):
            parsed[key] = int(val)
    return parsed or None


def parse_codex_event(line: str) -> CodexStreamEvent | None:
    """Parse one NDJSON line emitted by `codex exec --json`."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        data: dict[str, Any] = json.loads(stripped)
    except json.JSONDecodeError:
        return None

    ev_type = str(data.get("type") or "")
    if not ev_type:
        return None

    if ev_type == "thread.started":
        return CodexStreamEvent(
            event_type="thread.started",
            thread_id=data.get("thread_id"),
        )

    if ev_type == "turn.started":
        return CodexStreamEvent(event_type="turn.started")

    if ev_type == "turn.completed":
        return CodexStreamEvent(
            event_type="turn.completed",
            usage=_parse_usage(data.get("usage")),
        )

    if ev_type == "turn.failed":
        err = data.get("error")
        msg = err.get("message") if isinstance(err, dict) else str(err or "Codex turn failed")
        return CodexStreamEvent(event_type="turn.failed", error_message=msg)

    if ev_type == "error":
        err = data.get("error") or data.get("message")
        msg = err.get("message") if isinstance(err, dict) else str(err or "Unknown Codex error")
        return CodexStreamEvent(event_type="error", error_message=msg)

    if ev_type in ("item.started", "item.updated", "item.completed"):
        item = data.get("item") or {}
        if not isinstance(item, dict):
            return None
        return CodexStreamEvent(
            event_type=ev_type,
            item_type=item.get("type"),
            item_status=item.get("status"),
            text=item.get("text"),
            phase=item.get("phase"),
            command=item.get("command"),
            tool_name=item.get("tool") or item.get("name"),
        )

    return CodexStreamEvent(event_type=ev_type)


def split_message(text: str, max_len: int = DISCORD_MAX_LEN) -> list[str]:
    """Split text into Discord-safe chunks while preserving fenced code blocks."""
    if not text:
        return ["*(empty response)*"]
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    active_fence: str | None = None

    while remaining:
        prefix = f"{active_fence}\n" if active_fence else ""
        budget = max_len - len(prefix) - 8
        if budget < 200:
            budget = max_len

        if len(prefix) + len(remaining) <= max_len:
            chunks.append(prefix + remaining)
            break

        split_at = _find_split_point(remaining, budget)
        part = remaining[:split_at]
        remaining = remaining[split_at:].lstrip("\n")

        fence_state = active_fence
        for line in part.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                fence_state = None if fence_state is not None else stripped

        chunk = prefix + part
        if fence_state is not None:
            chunk = chunk.rstrip("\n") + "\n```"
        chunks.append(chunk)
        active_fence = fence_state

    return chunks


def _find_split_point(text: str, budget: int) -> int:
    if len(text) <= budget:
        return len(text)
    window = text[:budget]
    for sep in ("\n\n", "\n", " "):
        idx = window.rfind(sep)
        if idx > budget // 3:
            return idx
    return budget


def format_streaming_preview(text: str, status_line: str) -> str:
    """Format an in-progress streaming preview message within Discord's 2000-char limit."""
    clean = text.strip()
    if not clean:
        return status_line
    max_body = 1750
    if len(clean) > max_body:
        clean = "…\n" + clean[-max_body:]
    if clean.count("```") % 2 == 1:
        clean += "\n```"
    return f"{clean}\n\n{status_line}"


def extract_channel_mentions(
    text: str, *, exclude_channel_id: int | None = None, max_channels: int = 3
) -> list[int]:
    seen: set[int] = set()
    result: list[int] = []
    for raw_id in CHANNEL_MENTION_RE.findall(text):
        cid = int(raw_id)
        if exclude_channel_id is not None and cid == exclude_channel_id:
            continue
        if cid in seen:
            continue
        seen.add(cid)
        result.append(cid)
        if len(result) >= max_channels:
            break
    return result


def format_referenced_channel_block(
    channel_name: str,
    channel_id: int,
    messages: list[tuple[str, str]],
    *,
    thread_id: str | None = None,
    max_chars: int = 3500,
) -> str:
    header = f"### #{channel_name} (channel_id={channel_id}"
    if thread_id:
        header += f", codex_thread_id={thread_id}"
    header += ")"

    if not messages:
        return f"{header}\n*(tidak ada riwayat pesan teks)*"

    lines: list[str] = []
    total = 0
    for author, body in messages:
        clean_body = " ".join(body.split())
        if len(clean_body) > 500:
            clean_body = clean_body[:500] + "…"
        entry = f"- **{author}**: {clean_body}"
        if total + len(entry) + 1 > max_chars:
            lines.append("- *(pesan lebih lama dipotong)*")
            break
        lines.append(entry)
        total += len(entry) + 1

    return f"{header}\n" + "\n".join(lines)


def format_channel_backfill_block(
    channel_name: str,
    messages: list[tuple[str, str]],
    *,
    max_chars: int = 3000,
) -> str:
    if not messages:
        return ""
    header = f"[Recent messages in #{channel_name} before this mention (context only)]"
    lines: list[str] = []
    total = 0
    for author, body in messages:
        clean_body = " ".join(body.split())
        if len(clean_body) > 400:
            clean_body = clean_body[:400] + "…"
        entry = f"- **{author}**: {clean_body}"
        if total + len(entry) + 1 > max_chars:
            lines.append("- *(pesan lebih lama dipotong)*")
            break
        lines.append(entry)
        total += len(entry) + 1
    return f"{header}\n" + "\n".join(lines) + "\n[End recent channel context]"


def strip_bot_mention(text: str, bot_user_id: int) -> str:
    if not text:
        return ""
    return re.sub(rf"<@!?{bot_user_id}>\s*", "", text).strip()


def _is_safe_media_path(path: Path) -> bool:
    name = path.name.lower()
    if name == ".env" or name.startswith(".env."):
        return False
    if name in _SENSITIVE_FILENAMES or path.suffix.lower() in _SENSITIVE_SUFFIXES:
        return False
    if ".ssh" in path.parts or "gnupg" in path.parts:
        return False
    return True


def extract_media_attachments(
    text: str, *, workdir: Path, max_files: int = DISCORD_MAX_ATTACHMENTS
) -> tuple[str, list[Path], list[str]]:
    """Extract `MEDIA:<path>` lines from Codex output, returning cleaned text, paths, and warnings."""
    kept_lines: list[str] = []
    media_paths: list[Path] = []
    seen: set[Path] = set()
    warnings: list[str] = []

    for line in text.splitlines():
        match = MEDIA_DIRECTIVE_RE.match(line)
        if not match:
            kept_lines.append(line)
            continue

        raw_path = match.group(1).strip().strip('"').strip("'")
        if not raw_path:
            continue
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = workdir / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            warnings.append(f"⚠️ Path MEDIA tidak valid: `{raw_path}`")
            continue

        if not _is_safe_media_path(resolved):
            warnings.append(f"⛔ File sensitif diblokir untuk upload: `{resolved.name}`")
            continue
        if not resolved.is_file():
            warnings.append(f"⚠️ File MEDIA tidak ditemukan: `{raw_path}`")
            continue
        if resolved in seen:
            continue
        if len(media_paths) >= max_files:
            warnings.append(f"⚠️ Batas maksimal {max_files} lampiran tercapai; `{resolved.name}` dilewati.")
            continue

        seen.add(resolved)
        media_paths.append(resolved)

    cleaned = "\n".join(kept_lines).strip()
    return cleaned, media_paths, warnings


def format_context_usage(context_tokens: int | None, usage: dict[str, int] | None = None) -> str:
    if context_tokens is None and not usage:
        return "belum ada data"
    parts: list[str] = []
    if context_tokens is not None:
        parts.append(f"~{context_tokens:,} input tokens")
    if usage:
        out = usage.get("output_tokens", 0)
        cached = usage.get("cached_input_tokens", 0)
        if cached:
            parts.append(f"cached {cached:,}")
        if out:
            parts.append(f"output {out:,}")
    return " · ".join(parts)


def get_latest_codex_rate_limits(sessions_dir: Path | None = None) -> dict[str, Any] | None:
    """Read the newest `token_count` payload (including `rate_limits`) from `~/.codex/sessions`."""
    root = sessions_dir or (Path.home() / ".codex" / "sessions")
    if not root.is_dir():
        return None
    try:
        files = sorted(root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for fpath in files[:5]:
        try:
            lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"token_count"' not in line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = data.get("payload") if isinstance(data, dict) else None
            if isinstance(payload, dict) and payload.get("type") == "token_count":
                if isinstance(payload.get("rate_limits"), dict):
                    return {
                        "rate_limits": payload["rate_limits"],
                        "info": payload.get("info") or {},
                        "timestamp": data.get("timestamp"),
                    }
    return None


def format_codex_usage_report(snapshot: dict[str, Any] | None) -> str:
    """Format Codex 5-hour / weekly rate-limit snapshot for Discord."""
    if not snapshot or not isinstance(snapshot.get("rate_limits"), dict):
        return "ℹ️ Belum ada data rate limit Codex di `~/.codex/sessions/` (kirim minimal 1 chat ke Codex dulu)."

    rl = snapshot["rate_limits"]
    info = snapshot.get("info") or {}
    plan = rl.get("plan_type") or "unknown"

    lines = [f"**Codex Quota & Limit** (Plan: `{plan}`)"]

    for key, label in (("primary", "5-Hour Window"), ("secondary", "Weekly Window")):
        bucket = rl.get(key)
        if not isinstance(bucket, dict):
            continue
        used = bucket.get("used_percent")
        resets_at = bucket.get("resets_at")
        if isinstance(used, (int, float)):
            left = max(0.0, 100.0 - float(used))
            reset_str = f" · reset <t:{int(resets_at)}:R>" if isinstance(resets_at, (int, float)) else ""
            lines.append(f"- **{label}:** **{left:.0f}% tersisa** (`{used:.0f}%` terpakai){reset_str}")

    ctx_win = info.get("model_context_window")
    last_tok = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
    last_in = last_tok.get("input_tokens")
    if isinstance(ctx_win, int) and isinstance(last_in, int):
        pct = (last_in / ctx_win) * 100 if ctx_win else 0
        lines.append(f"- **Last Context:** `{last_in:,} / {ctx_win:,}` (`{pct:.1f}%`)")

    return "\n".join(lines)
