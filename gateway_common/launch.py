"""Select one agent and use the same configuration in the shell and systemd."""

from __future__ import annotations

import argparse
import os
import shlex
from pathlib import Path

from dotenv import dotenv_values


def file_agent(path: Path) -> str | None:
    """Identify a config produced by either the old or the new setup wizard."""
    if not path.is_file():
        return None
    values = dotenv_values(path, interpolate=False)
    agent = (values.get("GATEWAY_AGENT") or "").strip().lower()
    if agent:
        return agent
    if "CODEX_BIN" in values or "CODEX_WORKDIR" in values:
        return "codex"
    if "AGY_BIN" in values or "AGY_WORKDIR" in values:
        return "agy"
    return None


def default_env(project: Path, agent: str) -> Path:
    preferred = project / f".env.{agent}"
    legacy = project / ".env"
    if not preferred.exists() and legacy.is_file() and (file_agent(legacy) or "agy") == agent:
        return legacy
    return preferred


def parse_args(argv: list[str] | None, project: Path, agent: str) -> tuple[str, Path]:
    parser = argparse.ArgumentParser(
        prog=f"gateway.py --agent {agent}",
        description="Discord Agents Gateway (choose --agent agy or --agent codex)",
    )
    parser.add_argument("command", nargs="?", default="start", choices=["setup", "start", "service"])
    parser.add_argument(
        "--env", "--env-file", type=Path, help=f"Configuration file (default: .env.{agent})"
    )
    args = parser.parse_args(argv)
    if args.env is not None:
        path = args.env.expanduser().absolute()
        if args.command == "start" and not path.is_file():
            parser.error(f"Configuration file not found: {path}")
    elif args.command == "setup":
        # A legacy .env may still be in use by an installed unit.
        path = project / f".env.{agent}"
    else:
        path = default_env(project, agent)
    owner = file_agent(path)
    if owner and owner != agent:
        parser.error(f"{path} is configured for {owner}. Choose a different --env file for {agent}.")
    return args.command, path


def settings(agent: str, path: Path | None) -> dict[str, str]:
    """Read one config without leaking its settings into later loads of the other agent."""
    source = path if path is not None else default_env(Path.cwd(), agent)
    env = dict(os.environ)
    if source.is_file():
        values = {k: v for k, v in dotenv_values(source).items() if v is not None}
        return env | values if path is not None else values | env
    return env


def start_command(project: Path, python: Path, agent: str, env_path: Path) -> str:
    return shlex.join([
        str(python), str(project / "gateway.py"), "--agent", agent,
        "--env", str(env_path.expanduser().absolute()), "start",
    ])


def systemd_unit(
    project: Path, python: Path, user: str, agent: str, env_path: Path | None
) -> str:
    path = (env_path or default_env(project, agent)).expanduser().absolute()
    name = "Antigravity" if agent == "agy" else "Codex"
    command = start_command(project, python, agent, path)
    search_path = f"{Path.home()}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    return (
        "[Unit]\n"
        f"Description={name} Discord Gateway\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={user}\n"
        f"WorkingDirectory={project}\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        f'Environment="PATH={search_path}"\n'
        f"EnvironmentFile={path}\n"
        f"ExecStart={command}\n"
        "Restart=always\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
