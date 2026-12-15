"""Test graceful shutdown on both backends when no shutdown trigger is supplied.

With --workers 0, worker_serve handles signals directly. With one or more
workers, the supervisor handles signals and supplies a shutdown trigger.
"""

from __future__ import annotations

import signal
import subprocess
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import anyio
import anyio.to_thread
import httpx2
import pytest

from tests.e2e._subprocess import REPO_ROOT, anycorn_subprocess

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

APP_PATH = "tests/assets/pid_app.py:app"


async def _try_get(base_url: str) -> bool:
    try:
        async with httpx2.AsyncClient(base_url=base_url) as client:
            await client.get("/")
    except httpx2.TransportError:
        return False
    else:
        return True


async def _wait_until_ready(base_url: str) -> None:
    with anyio.fail_after(10):
        while True:
            if await _try_get(base_url):
                return
            await anyio.sleep(0.1)


@pytest.mark.anyio
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Popen.send_signal(SIGTERM) maps directly to TerminateProcess() on "
    "Windows - it isn't real signal delivery, so no handler can intercept it.",
)
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
async def test_workers_0_signal_shutdown(
    anyio_backend_name: str, free_tcp_port: int, signum: signal.Signals
) -> None:
    """Both SIGINT and SIGTERM trigger graceful shutdown."""
    args = [APP_PATH, "--bind", f"127.0.0.1:{free_tcp_port}", "--workers", "0"]
    async with anycorn_subprocess(args, anyio_backend_name=anyio_backend_name) as process:
        await _wait_until_ready(f"http://127.0.0.1:{free_tcp_port}")

        process.send_signal(signum)

        with anyio.fail_after(10):
            returncode = await process.wait()

        assert returncode == 0


def _wait_bounded(process: subprocess.Popen[bytes], timeout: float) -> int:
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()


@asynccontextmanager
async def _new_process_group_subprocess(
    args: Sequence[str], *, anyio_backend_name: str
) -> AsyncIterator[subprocess.Popen[bytes]]:
    """Spawn ``python -m anycorn <args>`` in its own console process group.

    Unlike anycorn_subprocess, this deliberately avoids anyio.open_process: on
    Windows its asyncio backend drives subprocess creation through
    ProactorEventLoop's IOCP-based subprocess_exec(), which conflicts with
    creationflags=CREATE_NEW_PROCESS_GROUP - the child fails or hangs on
    startup instead of running normally. A plain, blocking subprocess.Popen()
    run in a worker thread sidesteps ProactorEventLoop entirely, avoiding that
    conflict; the process itself doesn't care which mechanism spawned it.
    """
    process = await anyio.to_thread.run_sync(
        lambda: subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "anycorn",
                *args,
                "--worker-class",
                anyio_backend_name,
            ],
            cwd=str(REPO_ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
        await anyio.to_thread.run_sync(_wait_bounded, process, 5)


@pytest.mark.anyio
@pytest.mark.skipif(
    sys.platform != "win32",
    reason="CTRL_BREAK_EVENT is a Windows-only console signal.",
)
async def test_workers_0_ctrl_break_shutdown(anyio_backend_name: str, free_tcp_port: int) -> None:
    """CTRL_BREAK_EVENT (SIGBREAK) is the Windows analogue of the SIGINT/SIGTERM test above.

    Real CTRL_C_EVENT can't be aimed at a single child process on Windows:
    GenerateConsoleCtrlEvent only accepts process-group 0 for it, which means
    "every process sharing this console" - including the test runner itself.
    CTRL_BREAK_EVENT is the one console signal that *can* be targeted at just
    the child, via CREATE_NEW_PROCESS_GROUP, and Python maps it to SIGBREAK -
    which is in Anycorn's default signal list alongside SIGINT and SIGTERM.
    """
    args = [APP_PATH, "--bind", f"127.0.0.1:{free_tcp_port}", "--workers", "0"]
    async with _new_process_group_subprocess(
        args, anyio_backend_name=anyio_backend_name
    ) as process:
        await _wait_until_ready(f"http://127.0.0.1:{free_tcp_port}")

        process.send_signal(signal.CTRL_BREAK_EVENT)  # ty:ignore[unresolved-attribute]

        returncode = await anyio.to_thread.run_sync(_wait_bounded, process, 10)

        assert returncode == 0
