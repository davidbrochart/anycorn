"""Measure HTTP/1.1 keep-alive on a loopback Anycorn server."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import multiprocessing
import os
import sys
from contextlib import AsyncExitStack
from functools import partial
from time import perf_counter
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import anyio

from anycorn import Config, serve

if TYPE_CHECKING:
    from multiprocessing.connection import Connection

    from anycorn.typing import ASGIReceiveCallable, ASGISendCallable, Scope

BODY = b"0123456789abcdef"
LENGTH_HEADER = b"\r\ncontent-length: " + str(len(BODY)).encode() + b"\r\n"
GET = b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n"
TIMEOUT_SECONDS = 15


async def application(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
    """Consume the complete request and send a fixed, length-delimited response."""
    if scope["type"] == "lifespan":
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return
    while True:
        event = await receive()
        if event["type"] == "http.disconnect":
            return
        if event["type"] == "http.request" and not event.get("more_body"):
            break
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-length", str(len(BODY)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": BODY, "more_body": False})


async def server(control: Connection) -> None:
    """Signal readiness only after binding, and drain on the controller's request."""
    config = Config()
    config.bind = ["127.0.0.1:0"]
    config.keep_alive_max_requests = sys.maxsize
    config.loglevel = "ERROR"
    stop = anyio.Event()
    async with anyio.create_task_group() as group:
        binds = await group.start(partial(serve, application, config, shutdown_trigger=stop.wait))
        control.send(urlsplit(binds[0]).port)
        await anyio.to_thread.run_sync(control.recv, abandon_on_cancel=True)
        stop.set()


def worker(control: Connection, backend: str, cpu: int | None) -> None:
    """Run the selected backend in its own interpreter."""
    if cpu is not None:
        os.sched_setaffinity(0, {cpu})
    with control:
        anyio.run(server, control, backend=backend)


async def drive(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, end: float
) -> list[float]:
    """Allow one in-flight request per connection, including its final response."""
    timings = []
    while True:
        start = perf_counter()
        writer.write(GET)
        await writer.drain()
        headers = (await reader.readuntil(b"\r\n\r\n")).lower()
        if (
            not headers.startswith(b"http/1.1 200 ")
            or LENGTH_HEADER not in headers
            or b"\r\nconnection: close\r\n" in headers
            or await reader.readexactly(len(BODY)) != BODY
        ):
            msg = "Expected a complete, reusable 200 response"
            raise ValueError(msg)
        now = perf_counter()
        timings.append((now - start) * 1000)
        if now >= end:
            return timings


async def measure(port: int, connections: int, warmup: float, duration: float) -> dict:
    """Use the same connections across two disjoint, fully drained sampling windows."""
    report = {}
    async with AsyncExitStack() as stack:
        pairs = []
        for _ in range(connections):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            stack.push_async_callback(writer.wait_closed)
            stack.callback(writer.close)
            pairs.append((reader, writer))

        for phase, seconds in (("warmup", warmup), ("measurement", duration)):
            start = perf_counter()
            batches = await asyncio.gather(*(drive(r, w, start + seconds) for r, w in pairs))
            elapsed = perf_counter() - start
            samples = sorted(t for batch in batches for t in batch)
            count = len(samples)
            report[phase] = {
                "elapsed_s": elapsed,
                "requests": count,
                "requests_per_s": count / elapsed,
                "p50_ms": samples[math.ceil(count * 0.50) - 1],
                "p99_ms": samples[math.ceil(count * 0.99) - 1],
            }
    return report


def run(args: argparse.Namespace) -> dict:
    """Bound startup, measurement and shutdown, discarding failed trials."""
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=worker, args=(child, args.backend, args.server_cpu))
    process.start()
    child.close()
    try:
        if not parent.poll(TIMEOUT_SECONDS):
            msg = "Server did not become ready"
            raise TimeoutError(msg)
        trial = measure(parent.recv(), args.connections, args.warmup, args.duration)
        report = asyncio.run(asyncio.wait_for(trial, args.warmup + args.duration + TIMEOUT_SECONDS))
        parent.send("stop")
        process.join(TIMEOUT_SECONDS)
        if process.exitcode != 0:
            msg = f"Server did not exit cleanly (exit code {process.exitcode})"
            raise RuntimeError(msg)
    finally:
        parent.close()
        if process.is_alive():
            process.kill()
            process.join()
    return {"backend": args.backend, "connections": args.connections, **report}


def main() -> None:
    """Emit one JSON object for each independently started server."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("asyncio", "trio"), default="asyncio")
    parser.add_argument("--connections", type=int, default=1)
    parser.add_argument("--warmup", type=float, default=1, help="Warmup seconds")
    parser.add_argument("--duration", type=float, default=5, help="Measurement seconds")
    parser.add_argument("--rounds", type=int, default=1)
    if hasattr(os, "sched_setaffinity"):
        parser.add_argument("--server-cpu", type=int)
    parser.set_defaults(server_cpu=None)
    args = parser.parse_args()
    if args.connections < 1 or args.rounds < 1:
        parser.error("connections and rounds must be positive")
    if not all(math.isfinite(s) and s > 0 for s in (args.warmup, args.duration)):
        parser.error("warmup and duration must be finite and positive")
    for i in range(args.rounds):
        sys.stdout.write(json.dumps({"round": i + 1, **run(args)}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
