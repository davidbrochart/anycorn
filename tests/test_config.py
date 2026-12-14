"""Tests for anycorn configuration loading and socket creation."""

from __future__ import annotations

import os
import socket
import ssl
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, NonCallableMock

import pytest

import anycorn.config
from anycorn.config import Config, _set_reuse_socket_option

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch

access_log_format = "bob"
h11_max_incomplete_size = 4
max_rss = 128

# The reuse option _create_sockets sets is platform-specific: SO_EXCLUSIVEADDRUSE on
# Windows (so a second server on a busy port fails), SO_REUSEADDR elsewhere. getattr
# keeps the win32-only constant off the import path on other OSes.
# https://github.com/pgjones/hypercorn/issues/171
_EXPECTED_REUSE_OPTION = (
    getattr(socket, "SO_EXCLUSIVEADDRUSE")  # noqa: B009
    if sys.platform == "win32"
    else socket.SO_REUSEADDR
)


def _check_standard_config(config: Config) -> None:
    assert config.access_log_format == access_log_format
    assert config.h11_max_incomplete_size == h11_max_incomplete_size
    assert config.bind == ["127.0.0.1:5555"]


def test_config_from_pyfile() -> None:
    path = str(Path(__file__).parent / "assets/config.py")
    config = Config.from_pyfile(path)
    _check_standard_config(config)


def test_config_from_object() -> None:
    sys.path.append(str(Path(__file__).parent))

    config = Config.from_object("assets.config")
    _check_standard_config(config)


def test_ssl_config_from_pyfile() -> None:
    path = str(Path(__file__).parent / "assets/config_ssl.py")
    config = Config.from_pyfile(path)
    _check_standard_config(config)
    assert config.ssl_enabled


def test_config_from_toml() -> None:
    path = str(Path(__file__).parent / "assets/config.toml")
    config = Config.from_toml(path)
    _check_standard_config(config)


def test_config_from_toml_sets_max_rss(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"max_rss = {max_rss}\n")
    config = Config.from_toml(path)
    assert config.max_rss == max_rss


def test_config_from_mapping_sets_max_rss() -> None:
    config = Config.from_mapping(max_rss=max_rss)
    assert config.max_rss == max_rss


def test_create_ssl_context() -> None:
    path = str(Path(__file__).parent / "assets/config_ssl.py")
    config = Config.from_pyfile(path)
    context = config.create_ssl_context()

    assert context is not None
    # The hardened options create_default_context() enables, plus OP_NO_COMPRESSION
    # (RFC 7540 9.2.1). Asserting the exact set catches the earlier bug where assigning
    # OP_NO_COMPRESSION cleared everything else, and any future regression that drops one.
    assert context.options == (
        ssl.OP_ALL
        | ssl.OP_CIPHER_SERVER_PREFERENCE
        | ssl.OP_ENABLE_MIDDLEBOX_COMPAT
        | ssl.OP_NO_COMPRESSION
        | ssl.OP_NO_SSLv3
    )


@pytest.mark.parametrize(
    ("bind", "expected_family", "expected_binding"),
    [
        ("127.0.0.1:5000", socket.AF_INET, ("127.0.0.1", 5000)),
        ("127.0.0.1", socket.AF_INET, ("127.0.0.1", 8000)),
        ("[::]:5000", socket.AF_INET6, ("::", 5000)),
        ("[::]", socket.AF_INET6, ("::", 8000)),
    ],
)
def test_create_sockets_ip(
    bind: str,
    expected_family: socket.AddressFamily,
    expected_binding: tuple[str, int],
    monkeypatch: MonkeyPatch,
) -> None:
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    config = Config()
    config.bind = [bind]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_socket.assert_called_with(expected_family, socket.SOCK_STREAM)
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, _EXPECTED_REUSE_OPTION, 1)  # type: ignore[attr-defined]
    sock.bind.assert_called_with(expected_binding)  # type: ignore[attr-defined]
    sock.setblocking.assert_called_with(False)  # type: ignore[attr-defined]  # noqa: FBT003
    sock.set_inheritable.assert_called_with(True)  # type: ignore[attr-defined]  # noqa: FBT003


@pytest.mark.skipif(sys.platform == "win32", reason="Windows is not Unix.")
def test_create_sockets_unix(monkeypatch: MonkeyPatch) -> None:
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    monkeypatch.setattr(os, "chown", Mock())
    config = Config()
    config.bind = ["unix:/tmp/anycorn.sock"]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_socket.assert_called_with(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, _EXPECTED_REUSE_OPTION, 1)  # type: ignore[attr-defined]
    sock.bind.assert_called_with("/tmp/anycorn.sock")  # type: ignore[attr-defined] # noqa: S108
    sock.setblocking.assert_called_with(False)  # type: ignore[attr-defined]  # noqa: FBT003
    sock.set_inheritable.assert_called_with(True)  # type: ignore[attr-defined]  # noqa: FBT003


@pytest.mark.skipif(sys.platform == "win32", reason="Windows is not Unix.")
def test_create_sockets_unix_restores_umask_on_bind_failure(monkeypatch: MonkeyPatch) -> None:
    """A failed bind must not leak the configured umask into the rest of the process."""
    mock_socket = Mock()
    mock_socket.return_value.bind.side_effect = OSError("bind failed")
    monkeypatch.setattr(socket, "socket", mock_socket)

    umask_calls: list[int] = []

    def fake_umask(mask: int) -> int:
        umask_calls.append(mask)
        return 0o22

    monkeypatch.setattr(os, "umask", fake_umask)

    config = Config()
    config.umask = 0o077
    config.bind = ["unix:/tmp/anycorn.sock"]

    with pytest.raises(OSError, match="bind failed"):
        config.create_sockets()

    # The configured umask is applied, then restored to what os.umask returned even
    # though bind() raised in between.
    assert umask_calls == [0o077, 0o22]


def test_create_sockets_fd(monkeypatch: MonkeyPatch) -> None:
    mock_sock_class = Mock(
        return_value=NonCallableMock(**{"getsockopt.return_value": socket.SOCK_STREAM})  # type: ignore[arg-type]
    )
    monkeypatch.setattr(socket, "socket", mock_sock_class)
    config = Config()
    config.bind = ["fd://2"]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_sock_class.assert_called_with(fileno=2)
    sock.getsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_TYPE)  # type: ignore[attr-defined]
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, _EXPECTED_REUSE_OPTION, 1)  # type: ignore[attr-defined]
    sock.setblocking.assert_called_with(False)  # type: ignore[attr-defined]  # noqa: FBT003
    sock.set_inheritable.assert_called_with(True)  # type: ignore[attr-defined]  # noqa: FBT003


@pytest.mark.skipif(sys.platform == "win32", reason="Windows is not Unix.")
def test_create_sockets_multiple(monkeypatch: MonkeyPatch) -> None:
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    monkeypatch.setattr(os, "chown", Mock())
    config = Config()
    config.bind = ["127.0.0.1", "unix:/tmp/anycorn.sock"]
    sockets = config.create_sockets()
    assert len(sockets.insecure_sockets) == 2  # noqa: PLR2004


@pytest.mark.skipif(sys.platform == "win32", reason="SO_REUSEADDR is the Unix path.")
def test_set_reuse_socket_option_posix_sets_reuseaddr() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _set_reuse_socket_option(sock)
        # getsockopt only guarantees a nonzero value for an enabled boolean option;
        # macOS/BSD returns something other than 1, so assert truthiness, not == 1.
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) != 0
    finally:
        sock.close()


def test_set_reuse_socket_option_windows_uses_exclusive_addr_use(
    monkeypatch: MonkeyPatch,
) -> None:
    """On Windows the port is claimed exclusively, never with SO_REUSEADDR.

    SO_EXCLUSIVEADDRUSE only exists on Windows, so it is patched in here to exercise
    the branch on any platform; the point is that SO_REUSEADDR - which lets a second
    server hijack the port on Windows - is not the option that gets set.

    https://github.com/pgjones/hypercorn/issues/171
    """
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", -5, raising=False)
    sock = Mock()

    _set_reuse_socket_option(sock)

    exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE")  # noqa: B009  # win32-only constant
    sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, exclusive, 1)


def test_second_server_on_the_same_port_is_refused(free_tcp_port: int) -> None:
    """A second server must not be able to hijack a port already being served.

    Binds a real server socket and starts it listening, then a second socket claims the
    same address exactly as _create_sockets does (via _set_reuse_socket_option) and must
    fail to bind. On Unix SO_REUSEADDR already refuses this, so it passes regardless; the
    fix is what makes Windows behave the same way with SO_EXCLUSIVEADDRUSE rather than
    letting the second bind steal the port - so without the fix this fails on Windows.

    https://github.com/pgjones/hypercorn/issues/171
    """
    first = Config()
    first.bind = [f"127.0.0.1:{free_tcp_port}"]
    sockets = first.create_sockets()
    try:
        for listening in sockets.insecure_sockets:
            listening.listen(first.backlog)

        second = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            _set_reuse_socket_option(second)
            with pytest.raises(OSError):  # noqa: PT011  # EADDRINUSE / WSAEADDRINUSE
                second.bind(("127.0.0.1", free_tcp_port))
        finally:
            second.close()
    finally:
        for sock in sockets.insecure_sockets:
            sock.close()


def test_daemon_defaults_true() -> None:
    assert Config().daemon is True


def test_response_headers(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(anycorn.config, "time", lambda: 1_512_229_395)
    config = Config()
    assert config.response_headers("test") == [
        (b"date", b"Sat, 02 Dec 2017 15:43:15 GMT"),
        (b"server", b"anycorn-test"),
    ]
    config.include_server_header = False
    assert config.response_headers("test") == [(b"date", b"Sat, 02 Dec 2017 15:43:15 GMT")]


@pytest.mark.parametrize("operation", ["setsockopt", "bind", "setblocking", "set_inheritable"])
@pytest.mark.parametrize("error_type", [OSError, KeyboardInterrupt])
def test_create_sockets_closes_all_on_failure(
    monkeypatch: MonkeyPatch, operation: str, error_type: type[BaseException]
) -> None:
    first, failing = Mock(), Mock()
    error = error_type("setup failed")
    getattr(failing, operation).side_effect = error
    monkeypatch.setattr(socket, "socket", Mock(side_effect=[first, failing]))
    config = Config()
    config.bind = ["127.0.0.1:0", "127.0.0.1:0"]

    with pytest.raises(error_type, match="setup failed") as caught:
        config.create_sockets()

    assert caught.value is error
    first.close.assert_called_once_with()
    failing.close.assert_called_once_with()


@pytest.mark.parametrize("failing_group", ["insecure_bind", "quic_bind", "addresses"])
def test_create_sockets_closes_previous_groups(
    monkeypatch: MonkeyPatch, failing_group: str
) -> None:
    created: list[Mock] = []

    def make_socket(*_args: object) -> Mock:
        sock = Mock()
        created.append(sock)
        return sock

    monkeypatch.setattr(socket, "socket", make_socket)
    config = Config()
    config.certfile = config.keyfile = "unused"
    config.bind = config.insecure_bind = config.quic_bind = ["127.0.0.1:0"]
    error = OSError("setup failed")
    if failing_group == "addresses":
        monkeypatch.setattr(config, "_set_quic_addresses", Mock(side_effect=error))
    else:
        original = config._create_sockets

        def create(binds: list[str], type_: int) -> list[socket.socket]:
            if len(created) == (1 if failing_group == "insecure_bind" else 2):
                raise error
            return original(binds, type_)

        monkeypatch.setattr(config, "_create_sockets", create)

    with pytest.raises(OSError, match="setup failed"):
        config.create_sockets()

    assert created
    for sock in created:
        sock.close.assert_called_once_with()


@pytest.mark.parametrize("failure", ["type", "setup", "later_bind", "later_group"])
def test_create_sockets_preserves_fd_on_failure(monkeypatch: MonkeyPatch, failure: str) -> None:
    inherited, failing = Mock(), Mock()
    inherited.getsockopt.return_value = (
        socket.SOCK_DGRAM if failure == "type" else socket.SOCK_STREAM
    )
    if failure == "setup":
        inherited.setblocking.side_effect = OSError("setup failed")
    failing.bind.side_effect = OSError("setup failed")
    monkeypatch.setattr(socket, "socket", Mock(side_effect=[inherited, failing]))
    config = Config()
    config.bind = ["fd://2"]
    if failure == "later_bind":
        config.bind.append("127.0.0.1:0")
    elif failure == "later_group":
        config.certfile = config.keyfile = "unused"
        config.insecure_bind = ["127.0.0.1:0"]

    with pytest.raises(anycorn.config.SocketTypeError if failure == "type" else OSError):
        config.create_sockets()

    inherited.detach.assert_called_once_with()
    inherited.close.assert_not_called()
    if failure in {"later_bind", "later_group"}:
        failing.close.assert_called_once_with()
