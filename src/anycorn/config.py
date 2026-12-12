"""Configuration classes and utilities for Anycorn."""

from __future__ import annotations

import importlib
import importlib.util
import os
import pathlib
import socket
import stat
import sys
import types
import warnings
from dataclasses import dataclass
from ssl import (
    OP_NO_COMPRESSION,
    Purpose,
    SSLContext,
    TLSVersion,
    VerifyFlags,
    VerifyMode,
    create_default_context,
)
from time import time
from typing import TYPE_CHECKING, Any, AnyStr, ClassVar
from wsgiref.handlers import format_date_time

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

import contextlib

from .logging import Logger

if TYPE_CHECKING:
    import logging
    from collections.abc import Mapping

BYTES = 1
OCTETS = 1
SECONDS = 1.0

FilePath = AnyStr | os.PathLike
SocketKind = int | socket.SocketKind


def _set_reuse_socket_option(sock: socket.socket) -> None:
    """Claim the address so a second server on the same port fails instead of stealing it.

    On Windows SO_REUSEADDR does not mean what it does on Unix: it lets an unrelated
    socket rebind an address already in active use and hijack it, so a second server
    started on a busy port binds silently rather than raising. asyncio omits
    SO_REUSEADDR on Windows for exactly this reason. Use SO_EXCLUSIVEADDRUSE there -
    the Microsoft-recommended way to reserve the port - and SO_REUSEADDR everywhere
    else, where it only relaxes the TIME_WAIT rebind and does not permit hijacking.

    https://github.com/pgjones/hypercorn/issues/171
    """
    if sys.platform == "win32":
        # SO_EXCLUSIVEADDRUSE exists only on Windows, so resolve it dynamically to keep
        # the module importable (and statically checkable) on other platforms.
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE")  # noqa: B009
        sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


@dataclass
class Sockets:
    """Container for server sockets grouped by protocol type."""

    secure_sockets: list[socket.socket]
    insecure_sockets: list[socket.socket]
    quic_sockets: list[socket.socket]


class SocketTypeError(Exception):
    """Raised when a socket has an unexpected type."""

    def __init__(self, expected: SocketKind, actual: SocketKind) -> None:
        """Initialise with the expected and actual socket kinds."""
        super().__init__(
            f'Unexpected socket type, wanted "{socket.SocketKind(expected)}" got '
            f'"{socket.SocketKind(actual)}"'
        )


class Config:
    """Anycorn server configuration."""

    _bind: list[str]
    _insecure_bind: list[str]
    _quic_bind: list[str]
    _quic_addresses: list[tuple]
    _log: Logger | None
    _root_path: str

    def __init__(self) -> None:
        """Initialise per-instance mutable defaults."""
        self._bind = ["127.0.0.1:8000"]
        self._insecure_bind = []
        self._quic_bind = []
        self._quic_addresses = []
        self._log = None
        self._root_path = ""
        self.alpn_protocols = ["h2", "http/1.1"]

    access_log_format = '%(h)s %(l)s %(l)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s"'
    accesslog: logging.Logger | str | None = None
    alpn_protocols: list[str]
    alt_svc_headers: ClassVar[list[str]] = []
    application_path: str
    # The ASGI HTTP/WebSocket (www) spec version advertised to apps in the scope.
    # Behaviour follows it: >= "2.4" makes send() raise once the client has gone,
    # and >= "2.5" carries the peer's reason on a websocket.disconnect.
    asgi_spec_version: str = "2.5"
    backlog = 100
    ca_certs: str | None = None
    certfile: str | None = None
    ciphers: str = "ECDHE+AESGCM"
    daemon = True
    debug = False
    dogstatsd_tags = ""
    errorlog: logging.Logger | str | None = "-"
    graceful_timeout: float = 3 * SECONDS
    read_timeout: int | None = None
    group: int | None = None
    h11_max_incomplete_size = 16 * 1024 * BYTES
    h11_pass_raw_headers = False
    h2_max_concurrent_streams = 100
    h2_max_header_list_size = 2**16
    h2_max_inbound_frame_size = 2**14 * OCTETS
    include_date_header = True
    include_server_header = True
    keep_alive_timeout = 5 * SECONDS
    keep_alive_max_requests = 1000
    keyfile: str | None = None
    keyfile_password: str | None = None
    logconfig: str | None = None
    logconfig_dict: dict | None = None
    logger_class = Logger
    loglevel: str = "INFO"
    max_app_queue_size: int = 10
    max_requests: int | None = None
    max_requests_jitter: int = 0
    pid_path: str | None = None
    server_names: list[str] = []  # noqa: RUF012
    shutdown_timeout = 60 * SECONDS
    ssl_handshake_timeout = 60 * SECONDS
    startup_timeout = 60 * SECONDS
    statsd_host: str | None = None
    statsd_prefix = ""
    umask: int | None = None
    # Bind TLS to the accepted socket and ask OpenSSL to enable kernel TLS, so a TLS
    # response body can still be sent with os.sendfile (the zerocopysend/pathsend
    # extensions). Only takes effect on Linux with an OpenSSL that supports kTLS; where it
    # cannot, TLS is still served, just in userspace. Off by default as it replaces anyio's
    # TLS handling with a socket-backed implementation.
    use_ktls = False
    use_reloader = False
    user: int | None = None
    verify_flags: VerifyFlags | None = None
    verify_mode: VerifyMode | None = None
    websocket_max_message_size = 16 * 1024 * 1024 * BYTES
    websocket_ping_interval: float | None = None
    websocket_permessage_deflate = True
    worker_class = "asyncio"
    workers = 1
    wsgi_max_body_size = 16 * 1024 * 1024 * BYTES

    def set_cert_reqs(self, value: int) -> None:
        """Set certificate requirements (deprecated, use verify_mode instead)."""
        warnings.warn("Please use verify_mode instead", Warning, stacklevel=2)
        self.verify_mode = VerifyMode(value)

    cert_reqs = property(None, set_cert_reqs)

    @property
    def log(self) -> Logger:
        """Return the logger, creating it if necessary."""
        if self._log is None:
            self._log = self.logger_class(self)
        return self._log

    @property
    def bind(self) -> list[str]:
        """Return the list of bind addresses."""
        return self._bind

    @bind.setter
    def bind(self, value: list[str] | str) -> None:
        """Set the bind addresses, accepting a string or list of strings."""
        if isinstance(value, str):
            self._bind = [value]
        else:
            self._bind = value

    @property
    def insecure_bind(self) -> list[str]:
        """Return the list of insecure bind addresses."""
        return self._insecure_bind

    @insecure_bind.setter
    def insecure_bind(self, value: list[str] | str) -> None:
        """Set the insecure bind addresses, accepting a string or list of strings."""
        if isinstance(value, str):
            self._insecure_bind = [value]
        else:
            self._insecure_bind = value

    @property
    def quic_bind(self) -> list[str]:
        """Return the list of QUIC bind addresses."""
        return self._quic_bind

    @quic_bind.setter
    def quic_bind(self, value: list[str] | str) -> None:
        """Set the QUIC bind addresses, accepting a string or list of strings."""
        if isinstance(value, str):
            self._quic_bind = [value]
        else:
            self._quic_bind = value

    @property
    def root_path(self) -> str:
        """Return the root path."""
        return self._root_path

    @root_path.setter
    def root_path(self, value: str) -> None:
        """Set the root path, stripping any trailing slash."""
        self._root_path = value.rstrip("/")

    def create_ssl_context(self) -> SSLContext | None:
        """Create and return an SSL context, or None if SSL is not enabled."""
        if not self.ssl_enabled:
            return None

        context = create_default_context(Purpose.CLIENT_AUTH)
        context.set_ciphers(self.ciphers)
        context.minimum_version = TLSVersion.TLSv1_2  # RFC 7540 Section 9.2: MUST be TLS >=1.2
        # OR the flag in rather than assigning it: create_default_context already sets
        # hardened options (OP_CIPHER_SERVER_PREFERENCE, OP_SINGLE_DH_USE, OP_NO_TICKET,
        # ...) and a plain assignment would clear them all, leaving only compression
        # disabled. RFC 7540 Section 9.2.1: MUST disable compression.
        context.options |= OP_NO_COMPRESSION
        context.set_alpn_protocols(self.alpn_protocols)

        if self.certfile is not None and self.keyfile is not None:
            context.load_cert_chain(
                certfile=self.certfile,
                keyfile=self.keyfile,
                password=self.keyfile_password,
            )

        if self.ca_certs is not None:
            context.load_verify_locations(self.ca_certs)
        if self.verify_mode is not None:
            context.verify_mode = self.verify_mode
        if self.verify_flags is not None:
            context.verify_flags = self.verify_flags

        return context

    @property
    def ssl_enabled(self) -> bool:
        """Return True if SSL is enabled (both certfile and keyfile are set)."""
        return self.certfile is not None and self.keyfile is not None

    def create_sockets(self) -> Sockets:
        """Create and return the server sockets."""
        with contextlib.ExitStack() as cleanup:

            def create(binds: list[str], type_: int = socket.SOCK_STREAM) -> list[socket.socket]:
                sockets = self._create_sockets(binds, type_)
                for bind, sock in zip(binds, sockets, strict=True):
                    cleanup.callback(sock.detach if bind.startswith("fd://") else sock.close)
                return sockets

            if self.ssl_enabled:
                secure_sockets = create(self.bind)
                insecure_sockets = create(self.insecure_bind)
                quic_sockets = create(self.quic_bind, socket.SOCK_DGRAM)
                self._set_quic_addresses(quic_sockets)
            else:
                secure_sockets = []
                insecure_sockets = create(self.bind)
                quic_sockets = []
            result = Sockets(secure_sockets, insecure_sockets, quic_sockets)
            cleanup.pop_all()
            return result

    def _set_quic_addresses(self, sockets: list[socket.socket]) -> None:
        self._quic_addresses = []
        for sock in sockets:
            name = sock.getsockname()
            if not isinstance(name, str) and len(name) >= 2:  # noqa: PLR2004
                self._quic_addresses.append(name)
            else:
                warnings.warn(
                    f'Cannot create a alt-svc header for the QUIC socket with address "{name}"',
                    Warning,
                    stacklevel=2,
                )

    def _create_sockets(  # noqa: C901, PLR0912, PLR0915
        self, binds: list[str], type_: int = socket.SOCK_STREAM
    ) -> list[socket.socket]:
        sockets: list[socket.socket] = []
        with contextlib.ExitStack() as cleanup:
            for bind in binds:
                binding: Any = None
                if bind.startswith("unix:"):
                    sock = socket.socket(socket.AF_UNIX, type_)
                    cleanup.callback(sock.close)
                    binding = bind[5:]
                    with contextlib.suppress(FileNotFoundError):
                        if stat.S_ISSOCK(pathlib.Path(binding).stat().st_mode):
                            pathlib.Path(binding).unlink()
                elif bind.startswith("fd://"):
                    sock = socket.socket(fileno=int(bind[5:]))
                    # On failure, preserve the caller-owned descriptor.
                    cleanup.callback(sock.detach)
                    actual_type = sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE)
                    if actual_type != type_:
                        raise SocketTypeError(type_, actual_type)
                else:
                    bind = bind.replace("[", "").replace("]", "")  # noqa: PLW2901
                    try:
                        value = bind.rsplit(":", 1)
                        host, port = value[0], int(value[1])
                    except (ValueError, IndexError):
                        host, port = bind, 8000
                    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, type_)

                    cleanup.callback(sock.close)

                    if type_ == socket.SOCK_STREAM:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

                    if self.workers > 1:
                        with contextlib.suppress(AttributeError):
                            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                    binding = (host, port)

                _set_reuse_socket_option(sock)

                if bind.startswith("unix:"):
                    assert binding is not None
                    # os.umask changes process-global state, so restore it in a finally:
                    # a bind() or chown() that raises would otherwise leave the worker's
                    # umask altered for every later socket and file it creates.
                    if self.umask is not None:
                        current_umask = os.umask(self.umask)
                    try:
                        sock.bind(binding)
                        if self.user is not None and self.group is not None:
                            os.chown(binding, self.user, self.group)  # type: ignore[attr-defined]
                    finally:
                        if self.umask is not None:
                            os.umask(current_umask)
                elif bind.startswith("fd://"):
                    pass
                else:
                    assert binding is not None
                    sock.bind(binding)

                sock.setblocking(False)  # noqa: FBT003
                with contextlib.suppress(AttributeError):
                    sock.set_inheritable(True)
                sockets.append(sock)
            cleanup.pop_all()
        return sockets

    def response_headers(self, protocol: str) -> list[tuple[bytes, bytes]]:
        """Build and return the response headers for the given protocol."""
        headers: list[tuple[bytes, bytes]] = []
        if self.include_date_header:
            headers.append((b"date", format_date_time(time()).encode("ascii")))
        if self.include_server_header:
            headers.append((b"server", f"anycorn-{protocol}".encode("ascii")))

        headers.extend((b"alt-svc", h.encode()) for h in self.alt_svc_headers)
        if len(self.alt_svc_headers) == 0 and self._quic_addresses:
            from aioquic.h3.connection import (  # noqa: PLC0415
                H3_ALPN,
            )

            for version in H3_ALPN:
                for addr in self._quic_addresses:
                    port = addr[1]
                    headers.append((b"alt-svc", b'%s=":%d"; ma=3600' % (version.encode(), port)))

        return headers

    def set_statsd_logger_class(self, statsd_logger: type[Logger]) -> None:
        """Set the logger class to a statsd logger if statsd is configured."""
        if self.logger_class == Logger and self.statsd_host is not None:
            self.logger_class = statsd_logger

    @classmethod
    def from_mapping(
        cls: type[Config],
        mapping: Mapping[str, Any] | None = None,
        **kwargs: Any,  # noqa: ANN401
    ) -> Config:
        """Create a configuration from a mapping.

        This allows either a mapping to be directly passed or as
        keyword arguments, for example,

        .. code-block:: python

            config = {'keep_alive_timeout': 10}
            Config.from_mapping(config)
            Config.from_mapping(keep_alive_timeout=10)

        Arguments:
            mapping: Optionally a mapping object.
            kwargs: Optionally a collection of keyword arguments to
                form a mapping.

        """
        mappings: dict[str, Any] = {}
        if mapping is not None:
            mappings.update(mapping)
        mappings.update(kwargs)
        config = cls()
        for key, value in mappings.items():
            with contextlib.suppress(AttributeError):
                setattr(config, key, value)

        return config

    @classmethod
    def from_pyfile(cls: type[Config], filename: FilePath) -> Config:
        """Create a configuration from a Python file.

        .. code-block:: python

            Config.from_pyfile('anycorn_config.py')

        Arguments:
            filename: The filename which gives the path to the file.

        """
        file_path = os.fspath(filename)
        spec = importlib.util.spec_from_file_location("module.name", file_path)
        assert spec is not None
        assert spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return cls.from_object(module)

    @classmethod
    def from_toml(cls: type[Config], filename: FilePath) -> Config:
        """Load the configuration values from a TOML formatted file.

        This allows configuration to be loaded as so

        .. code-block:: python

            Config.from_toml('config.toml')

        Arguments:
            filename: The filename which gives the path to the file.

        """
        file_path = pathlib.Path(os.fspath(filename))
        with file_path.open("rb") as file_:
            data = tomllib.load(file_)
        return cls.from_mapping(data)

    @classmethod
    def from_object(cls: type[Config], instance: object | str) -> Config:
        """Create a configuration from a Python object.

        This can be used to reference modules or objects within
        modules for example,

        .. code-block:: python

            Config.from_object('module')
            Config.from_object('module.instance')
            from module import instance
            Config.from_object(instance)

        are valid.

        Arguments:
            instance: Either a str referencing a python object or the
                object itself.

        """
        if isinstance(instance, str):
            try:
                instance = importlib.import_module(instance)
            except ImportError:
                path, config = instance.rsplit(".", 1)
                module = importlib.import_module(path)
                instance = getattr(module, config)

        mapping = {
            key: getattr(instance, key)
            for key in dir(instance)
            if not isinstance(getattr(instance, key), types.ModuleType) and not key.startswith("__")
        }
        return cls.from_mapping(mapping)
