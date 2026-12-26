"""Configuration and persistent per-channel state for the Codex Discord Gateway."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

VALID_SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
VALID_EFFORT_LEVELS = ("low", "medium", "high", "xhigh")
VALID_APPROVAL_POLICIES = ("never", "on-request")
VALID_MEMORY_MODES = ("off", "readonly", "readwrite")

CODEX_MODELS_FALLBACK: list[tuple[str, str]] = [
    ("gpt-6.3-astra", "GPT-6.3-Astra"),
    ("gpt-6.2-astra", "GPT-6.2-Astra"),
    ("gpt-6.2-sol", "GPT-6.2-Sol"),
    ("gpt-6.1-terra", "GPT-6.1 Terra"),
    ("gpt-6.1-sol", "GPT-6.1-Sol"),
    ("gpt-6-astra", "GPT-6-Astra"),
    ("gpt-6-sol", "GPT-6-Sol"),
    ("gpt-6-luna", "GPT-6-Luna"),
    ("gpt-5.6-luna", "GPT-5.6-Luna"),
]


def get_available_codex_models(
    cache_path: Path | None = None,
) -> list[tuple[str, str]]:
    """Load visible models from `~/.codex/models_cache.json` with a safe fallback."""
    target = cache_path or (Path.home() / ".codex" / "models_cache.json")
    if target.is_file():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            raw_models = data.get("models") if isinstance(data, dict) else data
            if isinstance(raw_models, list):
                visible: list[tuple[str, str]] = []
                for entry in raw_models:
                    if not isinstance(entry, dict):
                        continue
                    slug = str(entry.get("slug") or entry.get("id") or "").strip()
                    if not slug:
                        continue
                    if entry.get("visibility") == "hide":
                        continue
                    label = str(entry.get("display_name") or slug).strip()
                    visible.append((slug, label))
                if visible:
                    return visible
        except (OSError, json.JSONDecodeError):
            pass
    return list(CODEX_MODELS_FALLBACK)


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            result.add(int(cleaned))
    return result


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "y", "on")


@dataclass
class GatewayConfig:
    """Runtime configuration loaded from environment variables / .env."""

    discord_bot_token: str
    allowed_user_ids: set[int]
    channel_ids: set[int]
    allow_dm: bool = True
    guild_id: int | None = None
    require_mention: bool = True
    free_response_guild_ids: set[int] = field(default_factory=set)
    free_response_channel_ids: set[int] = field(default_factory=set)
    ignore_other_bot_mentions: bool = True
    mention_backfill_limit: int = 15

    codex_bin: str = "codex"
    default_workdir: Path = Path.cwd()
    default_sandbox: str = "workspace-write"
    default_approval_policy: str = "never"
    default_model: str | None = None
    default_effort: str | None = None
    skip_git_check: bool = True
    timeout_seconds: int = 0

    state_file: Path = Path("state.json")
    stream_edit_interval: float = 1.2
    cross_channel_history_limit: int = 15
    context_warn_threshold: int = 150_000

    hermes_memory_mode: str = "readonly"
    hermes_soul_file: Path | None = None
    hermes_memory_file: Path | None = None
    hermes_user_file: Path | None = None

    def is_authorized(
        self,
        user_id: int,
        channel_id: int,
        is_dm: bool,
        *,
        parent_channel_id: int | None = None,
    ) -> bool:
        if user_id not in self.allowed_user_ids:
            return False
        if is_dm:
            return self.allow_dm
        if not self.channel_ids:
            return True
        if channel_id in self.channel_ids:
            return True
        return parent_channel_id is not None and parent_channel_id in self.channel_ids

    def is_free_response_channel(
        self,
        *,
        is_dm: bool,
        guild_id: int | None = None,
        channel_id: int | None = None,
        parent_channel_id: int | None = None,
        in_other_bot_thread: bool = False,
    ) -> bool:
        if is_dm:
            return True
        if in_other_bot_thread:
            return False
        if not self.require_mention:
            return True
        if guild_id is not None and guild_id in self.free_response_guild_ids:
            return True
        if channel_id is not None and channel_id in self.free_response_channel_ids:
            return True
        if parent_channel_id is not None and parent_channel_id in self.free_response_channel_ids:
            return True
        return False

    def should_respond_to_message(
        self,
        *,
        is_dm: bool,
        self_mentioned: bool,
        other_bot_mentioned: bool,
        guild_id: int | None = None,
        channel_id: int | None = None,
        parent_channel_id: int | None = None,
        in_other_bot_thread: bool = False,
    ) -> bool:
        if is_dm:
            return self.allow_dm
        if self.ignore_other_bot_mentions and other_bot_mentioned and not self_mentioned:
            return False
        if self.is_free_response_channel(
            is_dm=False,
            guild_id=guild_id,
            channel_id=channel_id,
            parent_channel_id=parent_channel_id,
            in_other_bot_thread=in_other_bot_thread,
        ):
            return True
        return self_mentioned


PLACEHOLDER_BOT_TOKENS = {
    "your_discord_bot_token_here",
    "your_token_here",
    "changeme",
    "placeholder",
}
PLACEHOLDER_USER_ID = 123456789012345678


def load_config(env_path: Path | None = None) -> GatewayConfig:
    """Load and validate GatewayConfig from .env and process environment."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=True)
    else:
        load_dotenv(override=False)

    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token or token.lower() in PLACEHOLDER_BOT_TOKENS:
        raise ValueError(
            "DISCORD_BOT_TOKEN is missing or still set to the example placeholder. "
            "Run `python gateway.py setup` first."
        )

    allowed_users = _parse_int_set(os.getenv("DISCORD_ALLOWED_USER_IDS", ""))
    if not allowed_users or allowed_users == {PLACEHOLDER_USER_ID}:
        raise ValueError(
            "DISCORD_ALLOWED_USER_IDS must contain at least one real Discord user ID. "
            "Run `python gateway.py setup` first."
        )

    channel_ids = _parse_int_set(os.getenv("DISCORD_CHANNEL_IDS", ""))
    allow_dm = _parse_bool(os.getenv("DISCORD_ALLOW_DM"), default=True)

    guild_raw = os.getenv("DISCORD_GUILD_ID", "").strip()
    guild_id = int(guild_raw) if guild_raw else None

    require_mention = _parse_bool(os.getenv("DISCORD_REQUIRE_MENTION"), default=True)
    free_response_guild_ids = _parse_int_set(os.getenv("DISCORD_FREE_RESPONSE_GUILD_IDS", ""))
    free_response_channel_ids = _parse_int_set(os.getenv("DISCORD_FREE_RESPONSE_CHANNEL_IDS", ""))
    ignore_other_bot_mentions = _parse_bool(
        os.getenv("DISCORD_IGNORE_OTHER_BOT_MENTIONS"), default=True
    )
    mention_backfill_limit = max(
        0, int(os.getenv("DISCORD_MENTION_BACKFILL_LIMIT", "15").strip() or "15")
    )

    sandbox = os.getenv("CODEX_SANDBOX", "workspace-write").strip() or "workspace-write"
    if sandbox not in VALID_SANDBOX_MODES:
        raise ValueError(f"CODEX_SANDBOX must be one of {VALID_SANDBOX_MODES}, got {sandbox!r}")

    approval = os.getenv("CODEX_APPROVAL_POLICY", "never").strip() or "never"
    if approval not in VALID_APPROVAL_POLICIES:
        raise ValueError(
            f"CODEX_APPROVAL_POLICY must be one of {VALID_APPROVAL_POLICIES}, got {approval!r}"
        )

    workdir = Path(os.getenv("CODEX_WORKDIR", str(Path.cwd()))).expanduser().resolve()
    model = os.getenv("CODEX_MODEL", "").strip() or None
    effort = os.getenv("CODEX_EFFORT", "").strip() or None
    if effort and effort not in VALID_EFFORT_LEVELS:
        raise ValueError(f"CODEX_EFFORT must be one of {VALID_EFFORT_LEVELS}, got {effort!r}")

    state_file = Path(os.getenv("GATEWAY_STATE_FILE", "state.json")).expanduser()

    memory_mode = os.getenv("HERMES_MEMORY_MODE", "readonly").strip().lower() or "readonly"
    if memory_mode not in VALID_MEMORY_MODES:
        raise ValueError(
            f"HERMES_MEMORY_MODE must be one of {VALID_MEMORY_MODES}, got {memory_mode!r}"
        )

    def _opt_path(env_key: str) -> Path | None:
        raw = os.getenv(env_key, "").strip()
        return Path(raw).expanduser() if raw else None

    return GatewayConfig(
        discord_bot_token=token,
        allowed_user_ids=allowed_users,
        channel_ids=channel_ids,
        allow_dm=allow_dm,
        guild_id=guild_id,
        require_mention=require_mention,
        free_response_guild_ids=free_response_guild_ids,
        free_response_channel_ids=free_response_channel_ids,
        ignore_other_bot_mentions=ignore_other_bot_mentions,
        mention_backfill_limit=mention_backfill_limit,
        codex_bin=os.getenv("CODEX_BIN", "codex").strip() or "codex",
        default_workdir=workdir,
        default_sandbox=sandbox,
        default_approval_policy=approval,
        default_model=model,
        default_effort=effort,
        skip_git_check=_parse_bool(os.getenv("CODEX_SKIP_GIT_CHECK"), default=True),
        timeout_seconds=int(os.getenv("CODEX_TIMEOUT_SECONDS", "0").strip() or "0"),
        state_file=state_file,
        stream_edit_interval=max(0.5, float(os.getenv("STREAM_EDIT_INTERVAL_SECONDS", "1.2"))),
        cross_channel_history_limit=max(
            1, int(os.getenv("CROSS_CHANNEL_HISTORY_LIMIT", "15").strip() or "15")
        ),
        context_warn_threshold=max(
            0, int(os.getenv("CONTEXT_WARN_THRESHOLD", "150000").strip() or "150000")
        ),
        hermes_memory_mode=memory_mode,
        hermes_soul_file=_opt_path("HERMES_SOUL_FILE"),
        hermes_memory_file=_opt_path("HERMES_MEMORY_FILE"),
        hermes_user_file=_opt_path("HERMES_USER_FILE"),
    )


def build_hermes_context_block(config: GatewayConfig) -> str | None:
    """Read configured Hermes SOUL.md, USER.md, and MEMORY.md into a prompt prefix."""
    if config.hermes_memory_mode == "off":
        return None

    sections: list[str] = []
    sources = (
        ("SOUL.md (Persona & Tone)", config.hermes_soul_file),
        ("USER.md (User Profile)", config.hermes_user_file),
        ("MEMORY.md (Persistent Memory)", config.hermes_memory_file),
    )
    for title, path in sources:
        if path is None or not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if content:
            sections.append(f"### {title} [{path}]\n{content}")

    if not sections:
        return None

    mode_note = (
        "Read-write mode: you may update USER.md or MEMORY.md only when learning durable new facts."
        if config.hermes_memory_mode == "readwrite"
        else "Read-only shared context from Hermes: adopt the persona and remember these facts, "
        "but do NOT modify these Hermes files."
    )
    joined = "\n\n".join(sections)
    return (
        "[Hermes Persona & Memory Context]\n"
        f"{mode_note}\n\n"
        f"{joined}\n"
        "[End Hermes Context]"
    )


def hermes_extra_dirs(config: GatewayConfig) -> list[Path]:
    """Return directories to grant via `--add-dir` when Hermes read-write mode is active."""
    if config.hermes_memory_mode != "readwrite":
        return []
    dirs: list[Path] = []
    seen: set[Path] = set()
    for p in (config.hermes_soul_file, config.hermes_memory_file, config.hermes_user_file):
        if p is None:
            continue
        parent = p.expanduser().resolve().parent
        if parent not in seen and parent.exists():
            seen.add(parent)
            dirs.append(parent)
    return dirs


@dataclass
class ChannelState:
    """Persisted Codex session state for one Discord channel or DM."""

    thread_id: str | None = None
    model: str | None = None
    effort: str | None = None
    sandbox: str | None = None
    workdir: str | None = None
    last_usage: dict[str, int] | None = None
    last_context_tokens: int | None = None


_UNSET = object()


class StateStore:
    """JSON-backed persistence for per-channel Codex sessions and settings."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._channels: dict[str, ChannelState] = {}
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            self._channels = {}
            return
        try:
            raw: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._channels = {}
            return
        channels_raw = raw.get("channels") if isinstance(raw, dict) else {}
        if not isinstance(channels_raw, dict):
            self._channels = {}
            return
        parsed: dict[str, ChannelState] = {}
        for cid, entry in channels_raw.items():
            if isinstance(entry, dict):
                parsed[str(cid)] = ChannelState(
                    thread_id=entry.get("thread_id"),
                    model=entry.get("model"),
                    effort=entry.get("effort"),
                    sandbox=entry.get("sandbox"),
                    workdir=entry.get("workdir"),
                    last_usage=entry.get("last_usage"),
                    last_context_tokens=entry.get("last_context_tokens"),
                )
        self._channels = parsed

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"channels": {cid: asdict(st) for cid, st in self._channels.items()}}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, channel_id: int) -> ChannelState:
        key = str(channel_id)
        if key not in self._channels:
            self._channels[key] = ChannelState()
        return self._channels[key]

    def update(
        self,
        channel_id: int,
        *,
        thread_id: Any = _UNSET,
        model: Any = _UNSET,
        effort: Any = _UNSET,
        sandbox: Any = _UNSET,
        workdir: Any = _UNSET,
        last_usage: Any = _UNSET,
        last_context_tokens: Any = _UNSET,
    ) -> ChannelState:
        st = self.get(channel_id)
        if thread_id is not _UNSET:
            st.thread_id = thread_id
        if model is not _UNSET:
            st.model = model
        if effort is not _UNSET:
            st.effort = effort
        if sandbox is not _UNSET:
            st.sandbox = sandbox
        if workdir is not _UNSET:
            st.workdir = workdir
        if last_usage is not _UNSET:
            st.last_usage = last_usage
        if last_context_tokens is not _UNSET:
            st.last_context_tokens = last_context_tokens
        self.save()
        return st
