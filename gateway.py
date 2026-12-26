#!/usr/bin/env python3
"""Unified entrypoint for Discord Agents Gateway (Antigravity & Codex)."""

from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    agent = os.environ.get("GATEWAY_AGENT", "").strip().lower()

    if len(args) >= 2 and args[0] == "--agent":
        agent = args[1].strip().lower()
        args = args[2:]
    elif args and args[0].startswith("--agent="):
        agent = args[0].split("=", 1)[1].strip().lower()
        args = args[1:]
    elif args and args[0] in ("agy", "codex"):
        agent = args[0]
        args = args[1:]

    if not agent:
        if os.environ.get("CODEX_WORKDIR") or os.environ.get("CODEX_BIN"):
            agent = "codex"
        else:
            agent = "agy"

    if agent == "codex":
        from codex_gateway.cli import main as codex_main
        return codex_main(args)
    if agent == "agy":
        from agy_gateway.cli import main as agy_main
        return agy_main(args)

    print(f"Unknown agent '{agent}'. Use --agent agy or --agent codex.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
