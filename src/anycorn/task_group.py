"""Task group implementation wrapping anyio for concurrent ASGI request handling."""

from __future__ import annotations

import sys
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import anyio
import anyio.abc
import anyio.from_thread
import anyio.lowlevel
import anyio.streams.memory
import anyio.to_thread

from .typing import AppWrapper, ASGIReceiveCallable, ASGIReceiveEvent, ASGISendEvent, Scope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import TracebackType

    from .config import Config

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from exceptiongroup import BaseExceptionGroup
    from typing_extensions import Self


def _receive_without_leading_checkpoint(
    channel: anyio.streams.memory.MemoryObjectReceiveStream[ASGIReceiveEvent],
) -> ASGIReceiveCallable:
    """Return a receive() that hands over an already-queued event without checkpointing.

    anyio's ``MemoryObjectReceiveStream.receive`` checkpoints before returning even a
    buffered event. Starlette's ``Request.is_disconnected`` polls receive() inside an
    already-cancelled scope to pick up a queued ``http.disconnect`` without waiting;
    the leading checkpoint is cancelled before the disconnect is returned, so the app
    never learns the client has gone. Return a buffered event synchronously, and only
    checkpoint - as a normal receive would - when there is nothing to hand over.
    """
    disconnected = False

    async def receive() -> ASGIReceiveEvent:
        nonlocal disconnected
        try:
            try:
                return channel.receive_nowait()
            except anyio.WouldBlock:
                return await channel.receive()
        except anyio.EndOfStream:
            pass
        # Keep the first disconnect visible to a non-blocking poll, but allow
        # cancellation if the app calls receive repeatedly after disconnect.
        if disconnected:
            await anyio.lowlevel.checkpoint()
        disconnected = True
        return {"type": "http.disconnect"}

    return receive


async def _handle(  # noqa: PLR0913
    app: AppWrapper,
    config: Config,
    scope: Scope,
    channels: tuple[
        anyio.streams.memory.MemoryObjectSendStream[ASGIReceiveEvent],
        anyio.streams.memory.MemoryObjectReceiveStream[ASGIReceiveEvent],
    ],
    send: Callable[[ASGISendEvent | None], Awaitable[None]],
    sync_spawn: Callable,
    call_soon: Callable,
) -> None:
    app_send_channel, app_receive_channel = channels
    try:
        async with app_send_channel, app_receive_channel:
            receive = _receive_without_leading_checkpoint(app_receive_channel)
            await app(scope, receive, send, sync_spawn, call_soon)
    except anyio.get_cancelled_exc_class():
        raise
    except BaseExceptionGroup as error:
        _, other_errors = error.split(anyio.get_cancelled_exc_class())
        if other_errors is not None:
            await config.log.exception("Error in ASGI Framework")
            await send(None)
        else:
            raise
    except Exception:  # noqa: BLE001
        await config.log.exception("Error in ASGI Framework")
    finally:
        await send(None)


class TaskGroup:
    """Manages concurrent ASGI app tasks using an anyio task group."""

    def __init__(self) -> None:
        self._task_group: anyio.abc.TaskGroup | None = None

    async def spawn_app(
        self,
        app: AppWrapper,
        config: Config,
        scope: Scope,
        send: Callable[[ASGISendEvent | None], Awaitable[None]],
    ) -> Callable[[ASGIReceiveEvent], Awaitable[None]]:
        """Spawn an ASGI app task and return a callable to send receive events to it."""
        app_send_channel, app_receive_channel = anyio.create_memory_object_stream[ASGIReceiveEvent](
            config.max_app_queue_size
        )
        assert self._task_group is not None
        self._task_group.start_soon(
            _handle,
            app,
            config,
            scope,
            (app_send_channel, app_receive_channel),
            send,
            anyio.to_thread.run_sync,
            anyio.from_thread.run,
        )

        async def put(message: ASGIReceiveEvent) -> None:
            # The app has finished if the channel is closed, so it will read no more messages
            with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
                if message["type"] == "http.disconnect":
                    # The app may be sending its final response and cannot drain a
                    # full queue until we return. End the stream behind queued events.
                    await anyio.lowlevel.checkpoint()
                    app_send_channel.close()
                else:
                    await app_send_channel.send(message)

        return put

    def spawn(self, func: Callable, *args: Any) -> None:  # noqa: ANN401
        """Spawn an arbitrary coroutine function in the task group."""
        assert self._task_group is not None
        self._task_group.start_soon(func, *args)

    async def __aenter__(self) -> Self:
        tg = anyio.create_task_group()
        self._task_group = await tg.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._task_group is not None
        await self._task_group.__aexit__(exc_type, exc_value, tb)
        self._task_group = None
