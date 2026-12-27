"""Discord interaction tests with synthetic messages and CLI streams."""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import agy_gateway.bot as agy
import codex_gateway.bot as codex
from agy_gateway.runner import AgyRunResult
from codex_gateway import runner as codex_runner


def make_bot(module, tmp_path):
    config = module.GatewayConfig(
        "dummy", {1}, set(), state_file=tmp_path / "session.json", default_workdir=tmp_path,
        require_mention=False, hermes_memory_mode="off", mention_backfill_limit=0,
    )
    cls = agy.AntigravityBot if module is agy else codex.CodexBot
    bot = cls(config)
    bot._connection.user = SimpleNamespace(id=22, bot=True)
    return bot


def message(cid=11, text="halo"):
    return SimpleNamespace(
        author=SimpleNamespace(id=1, bot=False),
        guild=SimpleNamespace(id=1, me=None),
        channel=SimpleNamespace(id=cid, typing=nullcontext, send=AsyncMock()),
        content=text, attachments=[], mentions=[], role_mentions=[], reference=None,
        reply=AsyncMock(),
    )


def process(*events, exit_code=0):
    reader = asyncio.StreamReader()
    for event in events:
        reader.feed_data((json.dumps(event) + "\n").encode())
    reader.feed_eof()
    return SimpleNamespace(
        stdout=reader, stderr=None, returncode=exit_code, wait=AsyncMock(return_value=exit_code)
    )


def test_codex_message_retries_and_saves_id(tmp_path, monkeypatch):
    bot = make_bot(codex, tmp_path)
    msg = message()
    monkeypatch.setattr(codex_runner, "_read_thread_context_tokens", lambda thread_id: None)

    async def spawn(*args, **kwargs):
        return process(
            {"type": "thread.started", "thread_id": "new-id"},
            {"type": "error", "message": "reconnecting"},
            {"type": "item.completed", "item": {
                "type": "agent_message", "phase": "final_answer", "text": "selesai",
            }},
            {"type": "turn.completed", "usage": {"input_tokens": 50}},
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    asyncio.run(bot.on_message(msg))
    assert msg.reply.return_value.edit.await_args.kwargs["content"] == "selesai"
    saved = codex.StateStore(bot.config.state_file).get(11)
    assert (saved.thread_id, saved.last_context_tokens) == ("new-id", 50)


def test_codex_failure_after_commentary_is_visible(tmp_path, monkeypatch):
    bot = make_bot(codex, tmp_path)
    msg = message()

    async def spawn(*args, **kwargs):
        return process(
            {"type": "item.completed", "item": {
                "type": "agent_message", "phase": "commentary", "text": "sedang memeriksa",
            }},
            {"type": "turn.failed", "error": {"message": "service unavailable"}},
            exit_code=1,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    asyncio.run(bot.on_message(msg))
    text = msg.reply.return_value.edit.await_args.kwargs["content"]
    assert "service unavailable" in text and "Hasil sementara" in text and "sedang memeriksa" in text


@pytest.mark.parametrize("module", [agy, codex], ids=["agy", "codex"])
def test_channel_reserved_during_discord_reply_and_stop(tmp_path, monkeypatch, module):
    bot = make_bot(module, tmp_path)
    monkeypatch.setattr(agy, "sync_hermes_skills", Mock())
    spawn = AsyncMock(side_effect=FileNotFoundError("no CLI"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def scenario():
        waiting, release = asyncio.Event(), asyncio.Event()

        async def reply(*args, **kwargs):
            waiting.set()
            await release.wait()
            return SimpleNamespace(edit=AsyncMock())

        first = message()
        first.reply = reply
        pending = asyncio.create_task(bot.on_message(first))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        assert bot.runner.is_running(11)
        duplicate = message()
        await bot.on_message(duplicate)
        assert "stop" in duplicate.reply.await_args.args[0]
        spawn.assert_not_awaited()
        other = message(12)
        await bot.on_message(other)
        assert "no CLI" in other.reply.return_value.edit.await_args.kwargs["content"]
        assert not bot.runner.is_running(12)
        assert bot.runner.is_running(11)
        await bot.on_message(message(text="!stop"))
        release.set()
        await pending
        spawn.assert_awaited_once()  # Only channel 12 reached the CLI.
        assert not bot.runner.is_running(11)

    asyncio.run(scenario())


@pytest.mark.parametrize("module", [agy, codex], ids=["agy", "codex"])
def test_stop_during_process_startup(tmp_path, monkeypatch, module):
    runner = make_bot(module, tmp_path).runner

    async def scenario():
        proc = process()
        proc.returncode = None
        proc.terminate = Mock()
        starting, release = asyncio.Event(), asyncio.Event()

        async def spawn(*args, **kwargs):
            starting.set()
            await release.wait()
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        task = asyncio.create_task(runner.run_prompt(11, "test", workdir=tmp_path))
        await asyncio.wait_for(starting.wait(), timeout=2)
        assert await runner.stop(11)
        release.set()
        assert (await task).cancelled
        proc.terminate.assert_called_once()
        assert not runner.is_running(11)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [
    AgyRunResult(response="", error="timeout", exit_code=1),
    AgyRunResult(response="partial", cancelled=True, conversation_id="aborted"),
    AgyRunResult(response="processed", conversation_id=None),
    AgyRunResult(response="processed", conversation_id="original"),
    AgyRunResult(response="partial", conversation_id="incomplete", exit_code=1),
    OSError("no CLI"),
])
def test_compact_failure_preserves_old_session(tmp_path, failure):
    bot = make_bot(agy, tmp_path)
    bot.state_store.update(11, conversation_id="original", last_context_tokens=1000)
    bot._pending_memory_reload.add(11)
    before = bot.config.state_file.read_bytes()
    bot.runner.run_prompt = AsyncMock(side_effect=[
        AgyRunResult(response="handoff", conversation_id="original"), failure,
    ])
    result = asyncio.run(bot._cmd_compact(11))
    assert "Sesi di-compact!" not in result
    assert bot.config.state_file.read_bytes() == before
    assert bot.state_store.get(11).conversation_id == "original"
    assert 11 in bot._pending_memory_reload
    assert not bot.runner.is_running(11)


def test_compact_write_error_keeps_in_memory_session(tmp_path, monkeypatch):
    bot = make_bot(agy, tmp_path)
    bot.state_store.update(11, conversation_id="original", last_context_tokens=1000)
    bot.runner.run_prompt = AsyncMock(side_effect=[
        AgyRunResult(response="summary"),
        AgyRunResult(response="ready", conversation_id="fresh"),
    ])
    monkeypatch.setattr(bot.state_store, "_save", Mock(side_effect=OSError("disk full")))
    result = asyncio.run(bot._cmd_compact(11))
    assert "disk full" in result
    assert bot.state_store.get(11).conversation_id == "original"
    assert agy.StateStore(bot.config.state_file).get(11).conversation_id == "original"


@pytest.mark.parametrize("module", [agy, codex], ids=["agy", "codex"])
@pytest.mark.parametrize("backfill", [True, False])
def test_history_keeps_newest_in_reading_order(module, backfill):
    messages = [("User", f"[{n:02}]" + "a" * 480) for n in range(1, 16)]
    if backfill:
        text = module.format_channel_backfill_block("test", messages)
    else:
        text = module.format_referenced_channel_block("test", 10, messages)
    assert "[01]" not in text
    assert text.index("[14]") < text.index("[15]")
