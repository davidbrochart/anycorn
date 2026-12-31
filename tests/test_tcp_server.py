"""Tests for TCPServer connection teardown."""

from __future__ import annotations

import errno
import socket
from typing import TYPE_CHECKING, Any

import anyio
import h11
import pytest
import wsproto
import wsproto.events

from anycorn.app_wrappers import ASGIWrapper
from anycorn.config import Config
from anycorn.tcp_server import TCPServer
from anycorn.worker_context import WorkerContext

from .helpers import (
    SANITY_BODY,
    MemorySocketStream,
    memory_socket_stream_pair,
    sanity_framework,
    serve_in_memory,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

    from anycorn.typing import ASGIReceiveCallable, ASGIReceiveEvent, ASGISendCallable, Scope


class _UnreachableOnCloseStream(MemorySocketStream):
    """A stream whose close raises a network-unreachable OSError.

    asyncio maps only a handful of errno (ECONNRESET, EPIPE, ...) to ConnectionError;
    EHOSTUNREACH and its kin (ENETUNREACH, ETIMEDOUT) stay plain OSError, as an abrupt
    client disconnect - a deleted pod, a pulled cable - can produce.
    """

    def __init__(
        self,
        receive_stream: MemoryObjectReceiveStream[bytes],
        send_stream: MemoryObjectSendStream[bytes],
        attributes: Mapping[Any, Callable[[], Any]],
    ) -> None:
        super().__init__(receive_stream, send_stream, attributes)
        self.aclose_called = False

    async def aclose(self) -> None:
        self.aclose_called = True
        await super().aclose()
        raise OSError(errno.EHOSTUNREACH, "No route to host")


@pytest.mark.anyio
async def test_a_connection_whose_close_fails_does_not_crash_the_server() -> None:
    """The teardown OSError must not escape run(), which is where it would land.

    _close() runs from run()'s finally - outside its own `except OSError` - and from
    protocol_send, so an escaping OSError crashes the connection task or propagates
    back into the ASGI app (https://github.com/pgjones/hypercorn/issues/361). Driving
    a whole request through means run() really is what has to survive it, rather than
    _close() being called directly and the caller assumed.
    """
    client_stream, plain_server_stream = memory_socket_stream_pair()
    server_stream = _UnreachableOnCloseStream(
        plain_server_stream._receive_stream,
        plain_server_stream._send_stream,
        plain_server_stream.extra_attributes,
    )
    server = TCPServer(
        ASGIWrapper(sanity_framework), Config(), WorkerContext(None), {}, server_stream
    )

    client = h11.Connection(h11.CLIENT)
    statuses = []
    # Only the client end is closed here: closing the server end is the server's job,
    # and this one raises by design, so doing it again would be the test failing itself
    async with client_stream:
        # An escaping OSError propagates out of the task group, which is the assertion
        with anyio.fail_after(5):
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(server.run)

                await client_stream.send_all(
                    client.send(
                        h11.Request(
                            method="POST",
                            target="/",
                            headers=[
                                (b"host", b"anycorn"),
                                (b"connection", b"close"),
                                (b"content-length", b"%d" % len(SANITY_BODY)),
                            ],
                        )
                    )
                )
                await client_stream.send_all(client.send(h11.Data(data=SANITY_BODY)))
                await client_stream.send_all(client.send(h11.EndOfMessage()))

                while True:
                    event = client.next_event()
                    if event is h11.NEED_DATA:
                        client.receive_data(await client_stream.receive_some(4096))
                    elif isinstance(event, h11.Response):
                        statuses.append(event.status_code)
                    elif isinstance(event, h11.ConnectionClosed):
                        break

                # _read_data stays parked on the memory stream once it is closed, as
                # serve_in_memory also has to allow for, so stop the server rather
                # than wait on a run() that will not return
                task_group.cancel_scope.cancel()

    # The request was served, and the failing teardown did not take run() down with it
    assert statuses == [200]
    assert server_stream.aclose_called


@pytest.mark.anyio
@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Requires Unix sockets")
@pytest.mark.parametrize("protocol", ["http", "websocket"])
async def test_unix_socket_scope(
    protocol: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep the socket name short even when the temporary directory has a long path.
    monkeypatch.chdir(tmp_path)
    path = "anycorn.sock"
    addresses = []

    async def app(scope: Scope, _receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        assert scope["type"] != "lifespan"
        addresses.append((scope["type"], scope["server"], scope["client"]))
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1000, "reason": ""})
        else:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async with (
        await anyio.create_unix_listener(path) as listener,
        await anyio.connect_unix(path) as client,
    ):
        stream = await listener.accept()
        server = TCPServer(ASGIWrapper(app), Config(), WorkerContext(None), {}, stream)
        request = b"GET / HTTP/1.1\r\nHost: anycorn\r\nConnection: close\r\n\r\n"
        if protocol == "websocket":
            ws = wsproto.WSConnection(wsproto.ConnectionType.CLIENT)
            request = ws.send(wsproto.events.Request(host="anycorn", target="/"))

        with anyio.fail_after(5):
            await client.send(request)
            await server.run()

    assert addresses == [(protocol, (path, None), None)]


@pytest.mark.anyio
async def test_early_response_with_full_queue() -> None:
    """An unread end marker must not block the response or the next keep-alive request."""
    config = Config()
    config.max_app_queue_size = 1
    received: list[ASGIReceiveEvent] = []

    async def app(_scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        received.extend([await receive(), await receive()])
        with anyio.CancelScope() as scope:
            scope.cancel()
            await receive()
        assert scope.cancelled_caught
        finished.set()

    async with serve_in_memory(app, config) as client:
        with anyio.fail_after(3):
            for _ in range(2):
                finished = anyio.Event()
                await client.send_all(b"GET / HTTP/1.1\r\nHost: anycorn\r\n\r\n")
                assert (await client.receive_some()).startswith(b"HTTP/1.1 204 ")
                await finished.wait()

    assert (
        received
        == [
            {"type": "http.request", "body": b"", "more_body": False},
            {"type": "http.disconnect"},
        ]
        * 2
    )
