"""Resolve discovery inventories with bounded tasks and request concurrency."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterable
import sys

from zeroconf.asyncio import AsyncServiceBrowser

from .vault import async_drain_future

RESOLVE_WORKERS = 32


async def close_browser(browser: AsyncServiceBrowser) -> None:
    """Finish unregistering the listener even if cancellation arrives mid-close."""
    cleanup = asyncio.gather(browser.async_cancel(), return_exceptions=True)
    cancellation = await async_drain_future(cleanup)
    if cancellation is not None:
        raise cancellation
    error = cleanup.result()[0]
    if isinstance(error, BaseException) and sys.exception() is None:
        raise error


async def gather_pair[A, B](first: Coroutine[object, object, A], second: Coroutine[object, object, B]) -> tuple[A, B]:
    """Finish sibling cleanup before propagating discovery errors or cancellation."""
    left = asyncio.create_task(first)
    right = asyncio.create_task(second)
    await _wait_for_discovery(left, right)
    return left.result(), right.result()


async def _wait_for_discovery(*workers: asyncio.Task[object]) -> None:
    try:
        # Observe child cancellation without forwarding caller cancellation
        # through gather while another child is closing its browser.
        async for worker in asyncio.as_completed(workers):
            worker.result()
    except BaseException:
        for task in workers:
            if not task.cancelling():
                task.cancel()
        cancellation = await async_drain_future(asyncio.gather(*workers, return_exceptions=True))
        if cancellation is not None:
            raise cancellation
        raise


async def resolve_all[T, R](
    values: Iterable[T], resolve: Callable[[T], Awaitable[R]], *, limit: int = RESOLVE_WORKERS
) -> list[R]:
    """Retain all results in input order, draining workers on failure or cancel."""
    # Snapshot the browser's mutable inventory before workers yield. Keep all
    # services, but avoid a task and request for every untrusted advertisement.
    # Above 32 cold services, per-service timeouts can span multiple batches;
    # this deliberately trades extreme-LAN latency for bounded concurrency.
    items = tuple(values)
    pending = iter(enumerate(items))
    results: dict[int, R] = {}

    async def worker() -> None:
        for index, value in pending:
            results[index] = await resolve(value)

    workers = [asyncio.create_task(worker()) for _ in range(min(limit, len(items)))]
    await _wait_for_discovery(*workers)
    return [results[index] for index in range(len(items))]
