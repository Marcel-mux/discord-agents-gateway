"""Unit tests for codex_gateway."""

from pathlib import Path

from codex_gateway.config import StateStore
from codex_gateway.formatting import (
    extract_media_attachments,
    format_codex_usage_report,
    get_latest_codex_rate_limits,
    parse_codex_event,
    split_message,
)
from codex_gateway.runner import build_codex_command


def test_parse_codex_events() -> None:
    ev1 = parse_codex_event('{"type":"thread.started","thread_id":"01a2-uuid"}')
    assert ev1 is not None
    assert ev1.event_type == "thread.started"
    assert ev1.thread_id == "01a2-uuid"

    ev2 = parse_codex_event(
        '{"type":"item.completed","item":{"id":"item_3","type":"agent_message","text":"hello","phase":"final_answer"}}'
    )
    assert ev2 is not None
    assert ev2.item_type == "agent_message"
    assert ev2.text == "hello"
    assert ev2.phase == "final_answer"

    ev3 = parse_codex_event(
        '{"type":"turn.completed","usage":{"input_tokens":1200,"cached_input_tokens":800,"output_tokens":45}}'
    )
    assert ev3 is not None
    assert ev3.usage == {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 45}

    assert parse_codex_event("not json") is None


def test_build_codex_command_fresh_and_resume(tmp_path: Path) -> None:
    fresh = build_codex_command(
        "codex",
        "fix bug",
        workdir=tmp_path,
        sandbox="workspace-write",
        approval_policy="never",
        model="gpt-5.4",
        effort="high",
        images=[tmp_path / "shot.png"],
    )
    assert fresh[:3] == ["codex", "exec", "--json"]
    assert "-C" in fresh and str(tmp_path) in fresh
    assert "-s" in fresh and "workspace-write" in fresh
    assert "-m" in fresh and "gpt-5.4" in fresh
    assert "--effort" in fresh and "high" in fresh
    assert "-i" in fresh and str(tmp_path / "shot.png") in fresh
    assert fresh[-1] == "fix bug"

    resumed = build_codex_command(
        "codex",
        "lanjut",
        thread_id="thread-123",
        workdir=tmp_path,
    )
    assert resumed[:3] == ["codex", "exec", "resume"]
    assert "--json" in resumed
    assert "-C" not in resumed
    assert "-s" not in resumed
    assert resumed[-2:] == ["thread-123", "lanjut"]


def test_split_message_preserves_fences() -> None:
    code_body = "\n".join(f"line_{i} = {i}" for i in range(120))
    text = f"```python\n{code_body}\n```"
    chunks = split_message(text, max_len=400)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= 400
        assert c.count("```") % 2 == 0


def test_state_store_roundtrip(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    store = StateStore(state_file)
    store.update(12345, thread_id="thr-1", model="gpt-5.4", effort="medium")

    reloaded = StateStore(state_file)
    st = reloaded.get(12345)
    assert st.thread_id == "thr-1"
    assert st.model == "gpt-5.4"
    assert st.effort == "medium"


def test_extract_media_attachments_blocks_sensitive(tmp_path: Path) -> None:
    ok_file = tmp_path / "out.png"
    ok_file.write_bytes(b"png")
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=1", encoding="utf-8")

    raw = f"Hasil:\nMEDIA:{ok_file.name}\nMEDIA:{env_file.name}"
    cleaned, paths, warnings = extract_media_attachments(raw, workdir=tmp_path)
    assert cleaned == "Hasil:"
    assert paths == [ok_file.resolve()]
    assert len(warnings) == 1
    assert ".env" in warnings[0]


def test_codex_rate_limits_snapshot(tmp_path: Path) -> None:
    session_file = tmp_path / "2026" / "12" / "rollout.jsonl"
    session_file.parent.mkdir(parents=True)
    session_file.write_text(
        '{"timestamp":"2026-12-25T20:55:11Z","type":"event_msg","payload":{"type":"token_count",'
        '"info":{"model_context_window":258400,"last_token_usage":{"input_tokens":18000}},'
        '"rate_limits":{"plan_type":"team","primary":{"used_percent":17.0,"resets_at":1798233318},'
        '"secondary":{"used_percent":3.0,"resets_at":1798798964}}}}\n',
        encoding="utf-8",
    )
    snap = get_latest_codex_rate_limits(tmp_path)
    report = format_codex_usage_report(snap)
    assert "83% tersisa" in report
    assert "97% tersisa" in report
    assert "team" in report

