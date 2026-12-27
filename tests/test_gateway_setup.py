"""Offline checks for agent selection, systemd configuration, and legacy state."""

import json
import os
import shlex
from pathlib import Path
from unittest.mock import patch

import pytest
from dotenv import dotenv_values

import gateway
from agy_gateway import cli as agy
from agy_gateway.config import StateStore as AgyStore
from codex_gateway import cli as codex
from codex_gateway.config import StateStore as CodexStore


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "gateway project"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(gateway, "__file__", str(root / "gateway.py"))
    for agent, module in (("agy", agy), ("codex", codex)):
        def answer(label, default="", *, secret=False, agent=agent):
            if secret:
                return f"dummy-{agent}"
            return "123" if label.startswith("2.") else default

        monkeypatch.setattr(module, "PROJECT_ROOT", root)
        monkeypatch.setattr(module, "_prompt", answer)
        monkeypatch.setattr(module, "_prompt_bool", lambda *a, **kw: False)
    with patch.dict(os.environ, clear=True):
        yield root


def dispatch(args, env=None):
    """Run just the dispatcher, never an actual Discord client."""
    with (
        patch.dict(os.environ, env or {}, clear=True),
        patch.object(agy, "run_start", side_effect=lambda path: ("agy", path)),
        patch.object(codex, "run_start", side_effect=lambda path: ("codex", path)),
    ):
        return gateway.main(args)


def test_both_wizards_and_instructions(project, capsys):
    legacy = project / ".env"
    legacy.write_text("AGY_BIN=agy\n")
    for agent in ("agy", "codex"):
        assert gateway.main(["--agent", agent, "setup"]) == 0
        command = shlex.split(capsys.readouterr().out.strip().splitlines()[-1])
        assert Path(command[1]) == project / "gateway.py"
        assert dispatch(command[2:]) == (agent, project / f".env.{agent}")

    assert legacy.read_text() == "AGY_BIN=agy\n"
    a = agy.load_config(project / ".env.agy")
    c = codex.load_config(project / ".env.codex")
    assert (a.discord_bot_token, c.discord_bot_token) == ("dummy-agy", "dummy-codex")
    assert "DISCORD_BOT_TOKEN" not in os.environ
    AgyStore(a.state_file).update(10, conversation_id="a10")
    CodexStore(c.state_file).update(10, thread_id="c10")
    assert AgyStore(a.state_file).get(10).conversation_id == "a10"
    assert CodexStore(c.state_file).get(10).thread_id == "c10"


@pytest.mark.parametrize("agent,flag", [("agy", "--env"), ("codex", "--env-file")])
def test_setup_and_service_honor_custom_env(project, monkeypatch, agent, flag):
    path = project / f"custom {agent}.env"
    module = agy if agent == "agy" else codex
    monkeypatch.setattr(module, "_prompt_bool", lambda label, **kw: label.startswith("Generate"))
    for command in ("setup", "service"):
        assert gateway.main(["--agent", agent, command, flag, path.name]) == 0
        unit = project / f"{agent}-gateway.service"
        lines = unit.read_text().splitlines()
        assert f"EnvironmentFile={path}" in lines
        start = next(line.removeprefix("ExecStart=") for line in lines if line.startswith("ExecStart="))
        args = shlex.split(start)[2:]
        env = dotenv_values(path)
        env["GATEWAY_AGENT"] = "agy" if agent == "codex" else "codex"
        assert dispatch(args, env) == (agent, path)
        unit.unlink()


@pytest.mark.parametrize("agent", ["agy", "codex"])
def test_legacy_config_routing(project, agent):
    legacy = project / ".env"
    legacy.write_text(f"{agent.upper()}_BIN={agent}\n")
    other = "codex" if agent == "agy" else "agy"
    assert dispatch(["start"]) == (agent, legacy)
    assert dispatch(["--agent", agent, "start"]) == (agent, legacy)
    assert dispatch([other, "start"]) == (other, project / f".env.{other}")
    with pytest.raises(SystemExit):
        gateway.main([other, "--env", str(legacy), "setup"])
    assert legacy.read_text() == f"{agent.upper()}_BIN={agent}\n"


def test_old_sessions_are_imported_once_and_never_cross_agents(project, monkeypatch):
    state = project / "state.json"
    data = json.dumps({"channels": {
        "1": {"conversation_id": "a", "mode": "plan", "model": "gemini"},
        "2": {"thread_id": "b", "effort": "high", "model": "gpt"},
        "3": {"conversation_id": "c", "thread_id": "d"},
    }})
    state.write_text(data)
    config = project / ".env"
    config.write_text("DISCORD_BOT_TOKEN=dummy\nDISCORD_ALLOWED_USER_IDS=123\nGATEWAY_STATE_FILE=state.json\n")
    monkeypatch.chdir(project.parent)  # A shell need not start in the unit's WorkingDirectory.
    a = AgyStore(agy.load_config(config).state_file)
    c = CodexStore(codex.load_config(config).state_file)
    assert a.path.parent == c.path.parent == project
    assert a.get(1).mode == "plan" and c.get(2).effort == "high"
    assert a.get(2).model is None and c.get(1).model is None
    assert a.get(3).conversation_id == "c" and c.get(3).thread_id == "d"
    a.update(3, conversation_id=None)
    c.update(3, thread_id="next")
    assert AgyStore(state).get(3).conversation_id is None
    assert CodexStore(state).get(3).thread_id == "next"
    assert state.read_text() == data
