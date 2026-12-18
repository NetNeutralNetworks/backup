"""A concurrency gate whose limit is read live."""

from __future__ import annotations

import asyncio
import collections
import contextlib
from collections.abc import Callable
from types import TracebackType


class Slots:
    """At most `limit()` holders at once, the rest waiting in order. The limit
    is read whenever a slot is asked for or given back, so a changed one holds
    without a restart: a lower one as running holders finish. `wake()` lets
    waiters in at once after it was raised."""

    def __init__(self, limit: Callable[[], int]) -> None:
        self._limit = limit
        self._held = 0
        self._waiting: collections.deque[asyncio.Future[None]] = collections.deque()

    def _free(self) -> bool:
        return self._held < max(1, self._limit())

    def wake(self) -> None:
        while self._waiting and self._free():
            waiter = self._waiting.popleft()
            if not waiter.done():
                self._held += 1
                waiter.set_result(None)

    async def __aenter__(self) -> None:
        if not self._waiting and self._free():
            self._held += 1
            return
        waiter = asyncio.get_running_loop().create_future()
        self._waiting.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():  # given a slot meanwhile
                self._held -= 1
                self.wake()
            else:
                with contextlib.suppress(ValueError):  # wake may have popped it
                    self._waiting.remove(waiter)
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._held -= 1
        self.wake()
