"""One Discord turn per channel, including preparation and subprocess startup."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any


async def terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=3)
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


@dataclass
class Turn:
    owner: asyncio.Task[Any] | None
    process: asyncio.subprocess.Process | None = None
    cancelled: bool = False

    @asynccontextmanager
    async def spawn(
        self, cmd: list[str], workdir: Path, *, stdin: int | None = None
    ) -> AsyncIterator[asyncio.subprocess.Process | None]:
        if self.cancelled:
            yield None
            return
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(workdir), stdin=stdin, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=4 * 1024 * 1024,
        )
        self.process = proc
        try:
            if self.cancelled:  # /stop arrived while create_subprocess_exec was pending.
                await terminate(proc)
                yield None
            else:
                yield proc
        except BaseException:
            await terminate(proc)
            raise
        finally:
            self.process = None


class ChannelTurns:
    def __init__(self) -> None:
        self._active: dict[int, Turn] = {}

    def busy(self, channel_id: int) -> bool:
        return channel_id in self._active

    @contextmanager
    def reserve(self, channel_id: int) -> Iterator[Turn]:
        """Only the owning task may run a CLI inside an existing reservation."""
        owner = asyncio.current_task()
        turn = self._active.get(channel_id)
        if turn is not None:
            if turn.owner is not owner or turn.process is not None:
                raise RuntimeError("Channel is already busy")
            yield turn
            return
        turn = Turn(owner)
        self._active[channel_id] = turn
        try:
            yield turn
        finally:
            del self._active[channel_id]

    async def stop(self, channel_id: int) -> bool:
        turn = self._active.get(channel_id)
        if turn is None or turn.cancelled:
            return False
        turn.cancelled = True
        if turn.process is not None:
            await terminate(turn.process)
        return True
