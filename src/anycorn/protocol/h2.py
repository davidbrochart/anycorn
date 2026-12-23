"""HTTP/2 protocol implementation with flow control and server push support."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import h2
import h2.config
import h2.connection
import h2.events
import h2.exceptions
import h2.settings
import priority

from anycorn.events import Closed, Event, RawData, Updated
from anycorn.utils import filter_pseudo_headers

from .events import (
    Body,
    Data,
    EndBody,
    EndData,
    InformationalResponse,
    Request,
    Response,
    StreamClosed,
    Trailers,
)
from .events import (
    Event as StreamEvent,
)
from .http_stream import HTTPStream
from .ws_stream import WSStream

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from anycorn.config import Config
    from anycorn.typing import AppWrapper, ConnectionState, TaskGroup, TLSExtension, WorkerContext
    from anycorn.typing import Event as IOEvent

BUFFER_HIGH_WATER = 2 * 2**14  # Twice the default max frame size (two frames worth)
BUFFER_LOW_WATER = BUFFER_HIGH_WATER / 2


class BufferCompleteError(Exception):
    """Raised when data is pushed to an already-complete stream buffer."""


class StreamBuffer:
    """Flow-controlled buffer for outgoing HTTP/2 stream data."""

    def __init__(self, event_class: type[IOEvent]) -> None:
        """Initialize with the event class used for synchronisation."""
        self.buffer = bytearray()
        self._complete = False
        self._is_empty = event_class()
        self._paused = event_class()

    async def drain(self) -> None:
        """Wait until the buffer has been fully consumed."""
        await self._is_empty.wait()

    def set_complete(self) -> None:
        """Mark the buffer as complete (no more data will be pushed)."""
        self._complete = True

    async def close(self) -> None:
        """Close the buffer forcefully, discarding any remaining data."""
        self._complete = True
        self.buffer = bytearray()
        await self._is_empty.set()
        await self._paused.set()

    @property
    def complete(self) -> bool:
        """Return True when marked complete and the buffer is empty."""
        return self._complete and len(self.buffer) == 0

    async def push(self, data: bytes) -> None:
        """Push data into the buffer, pausing if the high-water mark is reached."""
        if self._complete:
            raise BufferCompleteError
        self.buffer.extend(data)
        await self._is_empty.clear()
        if len(self.buffer) >= BUFFER_HIGH_WATER:
            await self._paused.wait()
            await self._paused.clear()

    async def pop(self, max_length: int) -> bytes:
        """Pop up to max_length bytes from the buffer."""
        length = min(len(self.buffer), max_length)
        data = bytes(self.buffer[:length])
        del self.buffer[:length]
        # On what is left, not on what was taken. Keying this on the size of the
        # chunk popped let a zero-length pop - which is what _send_data does once
        # the peer's flow control window is exhausted - release the writer with the
        # buffer still above the high water mark, so the marks did not mean what
        # they say.
        if len(self.buffer) < BUFFER_LOW_WATER:
            await self._paused.set()
        if len(self.buffer) == 0:
            await self._is_empty.set()
        return data


class H2Protocol:
    """HTTP/2 server-side protocol handler."""

    def __init__(  # noqa: PLR0913
        self,
        app: AppWrapper,
        config: Config,
        context: WorkerContext,
        task_group: TaskGroup,
        connection_state: ConnectionState,
        client: tuple[str, int] | None,
        server: tuple[str, int | None] | None,
        send: Callable[[Event], Awaitable[None]],
        tls: TLSExtension | None,
        *,
        zero_copy_send: bool = False,
    ) -> None:
        """Initialize the H2 protocol handler."""
        self.app = app
        self.client = client
        self.closed = False
        self.config = config
        self.context = context
        self.task_group = task_group
        self.connection_state = connection_state
        self.tls = tls
        # HTTP/2 frames the body so it never does a real os.sendfile; carried only to keep
        # the stream constructor uniform with HTTP/1.1, where the extension is advertised.
        self.zero_copy_send = zero_copy_send

        self.connection = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding=None)
        )
        self.connection.DEFAULT_MAX_INBOUND_FRAME_SIZE = config.h2_max_inbound_frame_size
        self.connection.local_settings = h2.settings.Settings(
            client=False,
            initial_values={
                h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: config.h2_max_concurrent_streams,
                h2.settings.SettingCodes.MAX_HEADER_LIST_SIZE: config.h2_max_header_list_size,
                h2.settings.SettingCodes.ENABLE_CONNECT_PROTOCOL: 1,
            },
        )

        self.keep_alive_requests = 0
        self.send = send
        self.server = server
        self.streams: dict[int, HTTPStream | WSStream] = {}
        # The below are used by the sending task
        self.has_data = self.context.event_class()
        self.priority = priority.PriorityTree()
        self.stream_buffers: dict[int, StreamBuffer] = {}

    @property
    def idle(self) -> bool:
        """Return True when all streams are idle."""
        return len(self.streams) == 0 or all(stream.idle for stream in self.streams.values())

    async def initiate(
        self, headers: list[tuple[bytes, bytes]] | None = None, settings: str | None = None
    ) -> None:
        """Initiate the HTTP/2 connection, optionally from an h2c upgrade."""
        if settings is not None:
            self.connection.initiate_upgrade_connection(settings.encode())
        else:
            self.connection.initiate_connection()
        await self._flush()
        if headers is not None:
            event = h2.events.RequestReceived(stream_id=1)
            event.headers = headers
            # An h2c upgrade carries whatever method the HTTP/1.1 request used, so this
            # can be a CONNECT that is answered rather than served - there is then no
            # stream to end the body of.
            if await self._create_stream(event):
                await self.streams[event.stream_id].handle(EndBody(stream_id=event.stream_id))
        self.task_group.spawn(self.send_task)

    async def send_task(self) -> None:
        """Send queued stream data in priority order; run in a separate task."""
        while not self.closed:
            try:
                stream_id = next(self.priority)
            except priority.DeadlockError:  # noqa: PERF203
                await self.has_data.wait()
                await self.has_data.clear()
            else:
                await self._send_data(stream_id)

    async def _send_data(self, stream_id: int) -> None:
        try:
            chunk_size = min(
                self.connection.local_flow_control_window(stream_id),
                self.connection.max_outbound_frame_size,
            )
            chunk_size = max(0, chunk_size)
            data = await self.stream_buffers[stream_id].pop(chunk_size)
            if data:
                self.connection.send_data(stream_id, data)
                await self._flush()
            else:
                self.priority.block(stream_id)

            if self.stream_buffers[stream_id].complete:
                self.connection.end_stream(stream_id)
                await self._flush()
                del self.stream_buffers[stream_id]
                self.priority.remove_stream(stream_id)
        except (h2.exceptions.StreamClosedError, KeyError, h2.exceptions.ProtocolError):
            # Stream or connection has closed whilst waiting to send
            # data, not a problem - just force close it.
            await self._discard_send_state(stream_id)

    async def handle(self, event: Event) -> None:
        """Handle an incoming connection event."""
        if isinstance(event, RawData):
            try:
                events = self.connection.receive_data(event.data)
            except h2.exceptions.ProtocolError:
                await self._flush()
                await self.send(Closed())
            else:
                await self._handle_events(events)
        elif isinstance(event, Closed):
            self.closed = True
            stream_ids = list(self.streams.keys())
            for stream_id in stream_ids:
                await self._close_stream(stream_id)
            await self.has_data.set()

    async def stream_send(self, event: StreamEvent) -> None:
        """Send a stream event to the remote client."""
        try:
            if isinstance(event, (InformationalResponse, Response)):
                self.connection.send_headers(
                    event.stream_id,
                    [
                        (b":status", b"%d" % event.status_code),
                        *event.headers,
                        *self.config.response_headers("h2"),
                    ],
                )
                await self._flush()
            elif isinstance(event, (Body, Data)):
                self.priority.unblock(event.stream_id)
                await self.has_data.set()
                await self.stream_buffers[event.stream_id].push(event.data)
            elif isinstance(event, (EndBody, EndData)):
                self.stream_buffers[event.stream_id].set_complete()
                self.priority.unblock(event.stream_id)
                await self.has_data.set()
                await self.stream_buffers[event.stream_id].drain()
            elif isinstance(event, Trailers):
                self.priority.unblock(event.stream_id)
                await self.has_data.set()
                await self.stream_buffers[event.stream_id].drain()
                self.connection.send_headers(event.stream_id, event.headers, end_stream=True)
                await self._flush()
            elif isinstance(event, StreamClosed):
                await self._close_stream(event.stream_id)
                idle = len(self.streams) == 0 or all(
                    stream.idle for stream in self.streams.values()
                )
                if idle and self.context.terminated.is_set():
                    self.connection.close_connection()
                    await self._flush()
                await self.send(Updated(idle=idle))
            elif isinstance(event, Request):
                await self._create_server_push(event.stream_id, event.raw_path, event.headers)
        except (
            BufferCompleteError,
            KeyError,
            priority.MissingStreamError,
            h2.exceptions.ProtocolError,
        ):
            # Connection has closed whilst blocked on flow control or
            # connection has advanced ahead of the last emitted event.
            return

    async def _handle_events(self, events: list[h2.events.Event]) -> None:  # noqa: C901, PLR0912
        for event in events:
            if isinstance(event, h2.events.RequestReceived):
                if self.context.terminated.is_set():
                    self.connection.reset_stream(event.stream_id)
                    self.connection.update_settings(
                        {h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: 0}
                    )
                elif await self._create_stream(event):
                    await self.send(Updated(idle=False))

                if self.keep_alive_requests > self.config.keep_alive_max_requests:
                    self.connection.close_connection()
            elif isinstance(event, h2.events.DataReceived):
                # The stream is gone if the request was refused as it arrived - a
                # target with no ASGI path, a server name this server does not
                # answer to - and the peer sent a body before hearing the response.
                # The window still has to be given back either way, or a connection
                # that sends several such requests stalls.
                stream = self.streams.get(event.stream_id)
                if stream is not None:
                    await stream.handle(Body(stream_id=event.stream_id, data=event.data))
                self.connection.acknowledge_received_data(
                    event.flow_controlled_length, event.stream_id
                )
            elif isinstance(event, h2.events.StreamEnded):
                with contextlib.suppress(KeyError):
                    await self.streams[event.stream_id].handle(EndBody(stream_id=event.stream_id))
            elif isinstance(event, h2.events.StreamReset):
                await self._close_stream(event.stream_id)
                # The send side is tracked apart from self.streams and is only tidied
                # up by _send_data once a response finishes. A reset stream never gets
                # there, so its buffer and its place in the priority tree would
                # outlive it, for the life of the connection.
                await self._discard_send_state(event.stream_id)
                await self._window_updated(event.stream_id)
            elif isinstance(event, h2.events.WindowUpdated):
                await self._window_updated(event.stream_id)
            elif isinstance(event, h2.events.PriorityUpdated):
                await self._priority_updated(event)
            elif isinstance(event, h2.events.RemoteSettingsChanged):
                if h2.settings.SettingCodes.INITIAL_WINDOW_SIZE in event.changed_settings:
                    await self._window_updated(None)
            elif isinstance(event, h2.events.ConnectionTerminated):
                await self.send(Closed())
        await self._flush()

    async def _flush(self) -> None:
        data = self.connection.data_to_send()
        if data != b"":
            await self.send(RawData(data=data))

    async def _window_updated(self, stream_id: int | None) -> None:
        if stream_id is None or stream_id == 0:
            # Unblock all streams
            for sid in list(self.stream_buffers.keys()):
                self.priority.unblock(sid)
        elif stream_id is not None and stream_id in self.stream_buffers:
            self.priority.unblock(stream_id)
        await self.has_data.set()

    async def _priority_updated(self, event: h2.events.PriorityUpdated) -> None:
        assert event.stream_id is not None
        assert event.weight is not None
        assert event.exclusive is not None
        depends_on: int | None = event.depends_on or None
        try:
            self.priority.reprioritize(
                stream_id=event.stream_id,
                depends_on=depends_on,
                weight=event.weight,
                exclusive=event.exclusive,
            )
        except priority.MissingStreamError:
            # Received PRIORITY frame before HEADERS frame
            self.priority.insert_stream(
                stream_id=event.stream_id,
                depends_on=depends_on,
                weight=event.weight,
                exclusive=event.exclusive,
            )
            self.priority.block(event.stream_id)
        await self.has_data.set()

    async def _create_stream(self, request: h2.events.RequestReceived) -> bool:
        """Hand the request to a new stream, returning whether one was created."""
        # Defaulted in step with the h3 handler: guard against a CONNECT reaching here
        # without a :path. The h2 library rejects that before it arrives (no stream is
        # created), so this is defensive only rather than the live crash it is over
        # HTTP/3.
        method = ""
        raw_path = b""
        protocol = None
        for name, value in request.headers:
            if name == b":method":
                method = value.decode("ascii").upper()
            elif name == b":path":
                raw_path = value
            elif name == b":protocol":
                protocol = value.lower()

        if method == "CONNECT":
            if protocol != b"websocket":
                # WebSockets are the only protocol this server tunnels, and this is
                # not a forward proxy, so a CONNECT naming anything else - or naming
                # nothing, which is a request for a plain TCP tunnel - is turned away.
                # RFC 8441 s4 and RFC 9113 s8.5 both say 501 for exactly this.
                await self._reject_connect(request.stream_id)
                return False
            self.streams[request.stream_id] = WSStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                self.client,
                self.server,
                self.stream_send,
                request.stream_id,
                self.tls,
            )
        else:
            self.streams[request.stream_id] = HTTPStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                self.client,
                self.server,
                self.stream_send,
                request.stream_id,
                self.tls,
                zero_copy_send=self.zero_copy_send,
            )
        self.stream_buffers[request.stream_id] = StreamBuffer(self.context.event_class)
        try:
            self.priority.insert_stream(request.stream_id)
        except priority.DuplicateStreamError:
            # Recieved PRIORITY frame before HEADERS frame
            pass
        else:
            self.priority.block(request.stream_id)

        await self.streams[request.stream_id].handle(
            Request(
                stream_id=request.stream_id,
                headers=filter_pseudo_headers(request.headers),
                http_version="2",
                method=method,
                raw_path=raw_path,
                state=self.connection_state,
            )
        )
        self.keep_alive_requests += 1
        await self.context.mark_request()
        return True

    async def _reject_connect(self, stream_id: int) -> None:
        """Answer a CONNECT this server will not tunnel, without opening a stream."""
        self.connection.send_headers(
            stream_id,
            [
                (b":status", b"501"),
                (b"content-length", b"0"),
                *self.config.response_headers("h2"),
            ],
            end_stream=True,
        )
        await self._flush()

    async def _create_server_push(
        self, stream_id: int, path: bytes, headers: list[tuple[bytes, bytes]]
    ) -> None:
        push_stream_id = self.connection.get_next_available_stream_id()
        request_headers = [(b":method", b"GET"), (b":path", path)]
        request_headers.extend(headers)
        request_headers.extend(self.config.response_headers("h2"))
        try:
            self.connection.push_stream(
                stream_id=stream_id,
                promised_stream_id=push_stream_id,
                request_headers=request_headers,
            )
            await self._flush()
        except h2.exceptions.ProtocolError:
            # Client does not accept push promises or we are trying to
            # push on a push promises request.
            pass
        else:
            event = h2.events.RequestReceived(stream_id=push_stream_id)
            event.headers = request_headers
            # Counted towards keep_alive_requests once, by _create_stream, like any
            # other request - not again here.
            if await self._create_stream(event):
                await self.streams[event.stream_id].handle(EndBody(stream_id=event.stream_id))

    async def _close_stream(self, stream_id: int) -> None:
        if stream_id in self.streams:
            stream = self.streams.pop(stream_id)
            await stream.handle(StreamClosed(stream_id=stream_id))
            await self.has_data.set()

    async def _discard_send_state(self, stream_id: int) -> None:
        """Drop a stream's send buffer and priority entry, however often it is called."""
        buffer = self.stream_buffers.pop(stream_id, None)
        if buffer is not None:
            await buffer.close()
        with contextlib.suppress(priority.MissingStreamError):
            self.priority.remove_stream(stream_id)
