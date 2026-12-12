"""Resolve discovery inventories with bounded tasks and request concurrency."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable
from string import ascii_lowercase, ascii_uppercase
import sys

from zeroconf import ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from .vault import async_drain_future

RESOLVE_WORKERS = 32
DISCOVERY_WINDOW_SECONDS = 5
RESOLVE_TIMEOUT_MS = 3000
_DNS_CASE = str.maketrans(ascii_uppercase, ascii_lowercase)


def dns_name_key(name: str) -> str:
    return name.translate(_DNS_CASE)


def canonical_service_name(name: str, service_type: str) -> str:
    """Normalize the service suffix without changing the display label."""
    if dns_name_key(name).endswith("." + service_type):
        return name[: -len(service_type)] + service_type
    return name


async def resolve_service(zc: Zeroconf, service_type: str, name: str) -> AsyncServiceInfo | None:
    """Resolve one browsed service using its canonical DNS suffix."""
    info = AsyncServiceInfo(service_type, canonical_service_name(name, service_type))
    if not await info.async_request(zc, RESOLVE_TIMEOUT_MS):
        return None
    return info


@asynccontextmanager
async def browse_services(zc: Zeroconf, service_type: str) -> AsyncIterator[set[str]]:
    """Track active service names until the caller finishes browsing."""
    names: set[str] = set()

    def changed(zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange) -> None:
        if state_change is ServiceStateChange.Removed:
            names.discard(name)
        else:
            names.add(name)

    browser = AsyncServiceBrowser(zc, service_type, handlers=[changed])
    try:
        yield names
    finally:
        await close_browser(browser)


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
