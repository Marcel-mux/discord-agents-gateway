"""Format a chronological Discord history within a message budget."""


def recent_lines(
    messages: list[tuple[str, str]],
    max_chars: int,
    max_body: int,
    *,
    single_line: bool = False,
) -> list[str]:
    """Keep the newest suffix that fits, then restore reading order."""
    lines: list[str] = []
    remaining = max_chars
    for author, body in reversed(messages):
        text = " ".join(body.split()) if single_line else body.strip()
        if not text:
            continue
        if len(text) > max_body:
            text = text[:max_body - 1] + "…"
        entry = f"- **{author}**: {text}"
        if len(entry) > remaining:
            if not lines and remaining > 0:
                lines.append(entry[:remaining - 1] + "…")
            break
        lines.append(entry)
        remaining -= len(entry) + 1  # Reserve the newline before the next entry.
    lines.reverse()
    return lines
