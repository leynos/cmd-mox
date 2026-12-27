"""Transport selection and explicit environment export boundaries."""

from __future__ import annotations

import typing as typ
from unittest import mock

import pytest

from cmd_mox import _path_utils
from cmd_mox.ipc import (
    CallbackIPCServer,
    CallbackNamedPipeServer,
    Response,
    client,
    send_request_for,
    server_class_for,
    transport_for_host,
)
from tests.helpers.ipc_windows import install_backend

if typ.TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("is_windows", "transport", "server_type", "sender_name"),
    [
        (False, "unix", CallbackIPCServer, "_send_unix_request"),
        (True, "named_pipe", CallbackNamedPipeServer, "_send_pipe_request"),
    ],
)
def test_transport_factories_select_both_local_backends(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    is_windows: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - parametrized host flag
    transport: str,
    server_type: type[CallbackIPCServer] | type[CallbackNamedPipeServer],
    sender_name: str,
) -> None:
    """A fake Win32 backend allows selection of either local transport."""
    monkeypatch.setattr(_path_utils, "IS_WINDOWS", is_windows)
    if is_windows:
        install_backend(monkeypatch)
    assert transport_for_host() == transport, "Host policy selected the wrong IPC"
    assert server_class_for(transport) is server_type, "Wrong server class"
    server = server_type(
        tmp_path / "endpoint",
        lambda _invocation: Response(),
        lambda _result: Response(),
    )
    assert server.socket_path == tmp_path / "endpoint", "Factory lost endpoint"
    assert send_request_for(transport) is getattr(client, sender_name), (
        "Wrong client request function"
    )


def test_explicit_exporter_owns_server_start(
    tmp_path: Path,
) -> None:
    """A controller supplied exporter keeps server startup off global state."""
    exports = mock.Mock()
    server = CallbackIPCServer(
        tmp_path / "ipc.sock",
        lambda _invocation: Response(),
        lambda _result: Response(),
        timeout=2.5,
        environment_exporter=exports,
    )
    with (
        mock.patch.object(server, "_prepare_backend_start"),
        mock.patch.object(
            server, "_create_backend", return_value=(mock.Mock(), mock.Mock())
        ),
        mock.patch.object(server, "_wait_until_ready"),
        mock.patch(
            "cmd_mox.ipc._lifecycle.EnvironmentManager.get_active_manager"
        ) as active,
    ):
        server.start()
    exports.assert_called_once_with(timeout=2.5)
    active.assert_not_called()


def test_controller_uses_prepared_environment_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The prepared environment chooses its local controller transport."""
    from cmd_mox import controller
    from cmd_mox.environment import EnvironmentManager

    environment = EnvironmentManager()
    environment.ipc_transport = "unix"
    chosen_server = mock.Mock()
    server_factory = mock.Mock(return_value=chosen_server)
    class_for = mock.Mock(return_value=server_factory)
    monkeypatch.setattr(controller, "server_class_for", class_for, raising=False)
    monkeypatch.setattr(controller, "create_shims", lambda *_args: None)
    monkeypatch.setattr(controller._path_utils, "IS_WINDOWS", True)

    mox = controller.CmdMox(environment=environment, verify_on_exit=False)
    with mox:
        mox.replay()
        class_for.assert_called_once_with("unix")
        assert server_factory.call_args.args == (
            environment.socket_path,
            mox._handle_invocation,
            mox._handle_passthrough_result,
        ), "Controller changed the callback server's positional contract"
        assert server_factory.call_args.kwargs["environment_exporter"] == (
            environment.export_ipc_environment
        ), "Controller did not inject its prepared environment"


def test_client_dispatch_uses_shared_transport_factory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The client sends through the chosen local transport function."""
    path = tmp_path / "endpoint"
    sent: list[tuple[Path, bytes]] = []

    def fake_sender(endpoint: Path, payload: bytes, _context: object) -> bytes:
        """Record the selected sender's arguments."""
        sent.append((endpoint, payload))
        return b"reply"

    monkeypatch.setattr(client, "transport_for_host", lambda: "unix", raising=False)
    monkeypatch.setattr(
        client, "send_request_for", lambda _name: fake_sender, raising=False
    )
    monkeypatch.setattr(client, "_get_validated_socket_path", lambda: path)
    context = client._ConnectionContext(1.0, client.RetryConfig())

    assert client._dispatch_request(b"request", context) == b"reply"
    assert sent == [(path, b"request")]
