"""Datagram sockets shared by statsd and the QUIC server.

A thin wrapper over anyio's UDP socket that smooths over how UDP reports a peer that
has gone away, which a server talking to many peers off one socket cannot act on.
"""

from __future__ import annotations

import socket
import sys
from typing import TYPE_CHECKING

import anyio
import anyio.abc
from anyio.abc import SocketAttribute

if TYPE_CHECKING:
    IPAddress = tuple[str, int]


class DatagramSocket:
    """Datagram socket backed by anyio.

    `connect()` leaves the socket unconnected and addresses each datagram instead. A
    connected UDP socket is told about ICMP port unreachable, so a peer that is down -
    a statsd daemon, say - surfaces as ECONNREFUSED on a later send, which anyio raises
    as `BrokenResourceError` from whichever caller happened to be sending at the time.
    """

    def __init__(self, sock: anyio.abc.UDPSocket, remote: IPAddress | None = None) -> None:
        self._socket = sock
        self._remote = remote
        self.socket: socket.socket = sock.extra(SocketAttribute.raw_socket)  # noqa: S610

    @classmethod
    async def connect(cls, host: str, port: int) -> DatagramSocket:
        """Open an unconnected socket whose `send()` goes to the given address."""
        return cls(await anyio.create_udp_socket(family=socket.AddressFamily.AF_INET), (host, port))

    @classmethod
    async def from_socket(cls, sock: socket.socket) -> DatagramSocket:
        """Adopt an existing datagram socket, taking ownership of it."""
        return cls(await anyio.abc.UDPSocket.from_socket(sock))

    async def receive(self) -> tuple[bytes, IPAddress]:
        """Receive the next datagram and the address it came from."""
        while True:
            try:
                return await self._socket.receive()
            except anyio.BrokenResourceError as error:  # noqa: PERF203
                # On Windows a datagram sent to a peer that has gone away comes back as
                # an ICMP port unreachable, and the socket reports it as a
                # ConnectionResetError (WinError 10054) on the *next* recvfrom, which
                # anyio raises as BrokenResourceError. A datagram server serves many
                # peers off one socket and cannot act on one peer's ICMP error, so drop
                # it and read the next datagram. The error is delivered once, so the
                # retry then blocks for real traffic rather than spinning. Elsewhere the
                # socket is not told about ICMP errors, so nothing raises this and the
                # loop runs once.
                if sys.platform != "win32" or not isinstance(error.__cause__, ConnectionResetError):
                    raise

    async def send(self, data: bytes) -> None:
        """Send a datagram to the address given to `connect()`."""
        assert self._remote is not None
        host, port = self._remote
        await self._socket.sendto(data, host, port)

    async def sendto(self, data: bytes, host: str, port: int) -> None:
        """Send a datagram to the given address."""
        await self._socket.sendto(data, host, port)

    async def aclose(self) -> None:
        """Close the socket."""
        await self._socket.aclose()


async def connect_datagram_socket(host: str, port: int) -> DatagramSocket:
    """Open a datagram socket that sends to the given address."""
    return await DatagramSocket.connect(host, port)


async def wrap_datagram_socket(sock: socket.socket) -> DatagramSocket:
    """Adopt an existing datagram socket, taking ownership of it."""
    return await DatagramSocket.from_socket(sock)
