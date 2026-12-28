"""Plugin launch contracts against a real local WebSocket transport; no inference."""
import argparse
import asyncio
import hashlib
import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from plugin_support import PLUGIN, launcher, parse_args
from websockets.asyncio.server import serve

legacy_bootstrap = importlib.import_module(f"{launcher.__package__}.legacy_bootstrap")


@pytest.mark.parametrize("tui,tier,automatic", [(False, "fast", False), (True, "ultrafast", False),
                                              (False, "fast", True)])
def test_create_validate_and_resume_transport(tmp_path, monkeypatch, tui, tier, automatic):
    flags = ["--model", "example-model", "--provider", "example-provider",
             "--tier", tier, "--in", str(tmp_path)]
    if automatic:
        from hermes_cli import config

        monkeypatch.setattr(config, "load_config", lambda: {
            "model": {"default": "opus", "provider": "anthropic"},
            "fallback_model": {"model": "example-model", "provider": "example-provider",
                               "base_url": "https://example.invalid/v1"},
        })
        flags = flags[4:]
    args = parse_args(flags + (["--tui"] if tui else []))
    calls = []

    async def scenario():
        async def handler(ws):
            async for raw in ws:
                request = json.loads(raw)
                method, params = request["method"], request["params"]
                calls.append((method, params))
                if method == "runtime.describe":
                    result = {"session_create": {
                        "sources": ["cli", "tui"], "parameters": [
                            "request_id", "source", "model", "provider", "cwd", "service_tier", "base_url",
                        ],
                    }}
                elif method == "session.create":
                    result = {"session_id": "session-123"}
                else:
                    result = {"key": "fast", "value": tier}
                if automatic and method == "config.set" and len([c for c in calls if c[0] == "session.create"]) == 1:
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                                              "error": {"message": "fast_unavailable"}}))
                    continue
                # Real gateways interleave notifications with RPC responses.
                await ws.send(json.dumps({"jsonrpc": "2.0", "method": "session.info", "params": {}}))
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}))

        async with serve(handler, "127.0.0.1", 0, subprotocols=["hermes-gateway-v1"]) as server:
            port = server.sockets[0].getsockname()[1]

            def attach(command, **kwargs):
                assert command == ["hermes", "gateway", "attach", "--start", "--json"]
                return subprocess.CompletedProcess(command, 0, json.dumps({
                    "url": f"ws://127.0.0.1:{port}", "protocol": "hermes-gateway-v1",
                    "protocols": ["hermes-gateway-v1"], "ticket": "never-print-this",
                }))

            monkeypatch.setattr(launcher.subprocess, "run", attach)
            return await launcher.create_session(args)

    session_id = asyncio.run(scenario())
    if automatic:
        assert [(p["model"], p["provider"]) for method, p in calls if method == "session.create"] == [
            ("opus", "anthropic"), ("example-model", "example-provider"),
        ]
        assert (args.model, args.provider) == ("example-model", "example-provider")
        assert args.base_url == "https://example.invalid/v1"
        assert dict(calls)["session.create"]["base_url"] == args.base_url
    created = dict(calls)["session.create"]
    assert created["model"] == "example-model"
    assert created["provider"] == "example-provider"
    assert created["service_tier"] == tier
    assert created["cwd"] == str(tmp_path.resolve())
    assert created["source"] == ("tui" if tui else "cli")
    assert dict(calls)["config.set"] == {"session_id": session_id, "key": "fast", "value": tier}
    assert launcher.frontend_command(args, session_id) == [
        "hermes", "--tui" if tui else "--cli", "--resume", "session-123",
    ]


def test_unavailable_tier_never_opens_frontend(tmp_path, monkeypatch, capsys):
    args = parse_args(["--model", "unsupported", "--cli", "--in", str(tmp_path)])

    async def create(args):
        class Socket:
            async def send(self, raw):
                self.request = json.loads(raw)

            async def recv(self):
                request = self.request
                if request["method"] == "runtime.describe":
                    return json.dumps({"id": request["id"], "result": {"session_create": {
                        "sources": ["cli"], "parameters": [
                            "request_id", "source", "model", "cwd", "service_tier",
                        ],
                    }}})
                if request["method"] == "session.create":
                    return json.dumps({"id": request["id"], "result": {"session_id": "empty-session"}})
                return json.dumps({"id": request["id"], "error": {"message": "fast_unavailable"}})

        return await launcher.prepare_session(Socket(), args)

    monkeypatch.setattr(launcher, "create_session", create)

    def forbidden(*args, **kwargs):
        pytest.fail("Frontend must not open after Fast is refused")

    monkeypatch.setattr(launcher.subprocess, "call", forbidden)
    with pytest.raises(SystemExit) as exc:
        launcher.launch(args)
    assert exc.value.code == 1
    assert "fast_unavailable" in capsys.readouterr().err
    assert not (tmp_path / "config.yaml").exists()


def test_real_plugin_discovery_registers_cli(tmp_path, monkeypatch):
    from hermes_cli.plugins import PluginManager

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    destination = home / "plugins" / "fast-chat"
    destination.mkdir(parents=True)
    for name in ("plugin.yaml", "__init__.py", "launcher.py", "legacy_bootstrap.py"):
        shutil.copy2(PLUGIN / name, destination / name)
    (home / "config.yaml").write_text("plugins:\n  enabled: [fast-chat]\n", encoding="utf-8")
    manager = PluginManager(scope_key=str(home))
    manager.discover_and_load()
    command = manager._cli_commands["fast-chat"]
    parser = argparse.ArgumentParser()
    command["setup_fn"](parser)
    args = parser.parse_args(["--model", "my-model", "--tui"])
    assert args.model == "my-model"
    assert args.tui is True
    assert command["handler_fn"] is not None


@pytest.mark.parametrize("interface,flags,expected", [
    ("tui", [], True),
    ("cli", [], False),
    (None, [], False),
    ("tui", ["--cli"], False),
    ("cli", ["--tui"], True),
])
def test_launch_resolves_interface_before_creating_session(monkeypatch, interface, flags, expected):
    from hermes_cli import config

    monkeypatch.setattr(config, "load_config", lambda: {"display": {"interface": interface}})
    args = parse_args(["--model", "example-model", *flags])
    created = []
    opened = []

    async def create(args):
        created.append(args.tui)
        return "session-interface"

    monkeypatch.setattr(launcher, "create_session", create)
    monkeypatch.setattr(launcher, "run_classic", lambda *args: opened.append("cli"))
    monkeypatch.setattr(launcher.subprocess, "call", lambda command: opened.append(command) or 0)
    if expected:
        with pytest.raises(SystemExit) as exc:
            launcher.launch(args)
        assert exc.value.code == 0
    else:
        launcher.launch(args)
    assert created == [expected]
    assert opened == ([["hermes", "--tui", "--resume", "session-interface"]] if expected else ["cli"])


def test_classic_receives_route_and_fast_before_opening(tmp_path, monkeypatch):
    args = parse_args(["--model", "selected-model", "--provider", "selected-provider",
                       "--in", str(tmp_path)])
    opened = []

    class Client:
        def __init__(self, **kwargs):
            self.route = kwargs

        def run(self):
            opened.append((self.route, self.service_tier, Path.cwd()))

    monkeypatch.setitem(sys.modules, "cli", SimpleNamespace(HermesCLI=Client))
    original_cwd = Path.cwd()
    launcher.run_classic(args, "empty-session")
    assert opened == [({"model": "selected-model", "provider": "selected-provider", "reasoning": None,
                       "resume": "empty-session"}, "priority", tmp_path.resolve())]
    assert Path.cwd() == original_cwd


@pytest.mark.platforms("posix")
def test_older_hermes_bootstraps_with_same_user_socket(tmp_path, monkeypatch, capsys):
    # A short path also exercises macOS's 104-byte sockaddr_un bound.
    import tempfile

    with tempfile.TemporaryDirectory(prefix="fc-", dir="/tmp") as directory:
        home = Path(directory)
        endpoint = {"profile_id": str(home), "instance_id": "owner-123", "runtime_protocol": 1,
                    "api_origin": "http://127.0.0.1:12345", "control_home": None}
        commands = []

        def run(command, **kwargs):
            commands.append(command)
            if "attach" in command:
                return subprocess.CompletedProcess(command, 2, "", "hermes gateway: 'attach' is not a `hermes gateway` command.")
            return subprocess.CompletedProcess(command, 0, json.dumps({"state": "ready", "endpoint": endpoint}))

        monkeypatch.setattr(launcher.subprocess, "run", run)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            path = home / "gateway.sock"
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            listener.settimeout(5)

            def owner():
                with listener.accept()[0] as peer:
                    peer.settimeout(5)
                    with peer.makefile("rb") as stream:
                        request = json.loads(stream.readline(65536))
                    assert request["verb"] == "session-ticket"
                    assert request["params"]["profile_id"] == str(home)
                    peer.sendall(json.dumps({"ok": True, "protocol": 1, "id": 1, "result": {
                        "profile_id": str(home), "instance_id": "owner-123", "runtime_protocol": 1,
                        "ticket": "secret-ticket",
                    }}).encode() + b"\n")

            with ThreadPoolExecutor(max_workers=1) as pool:
                served = pool.submit(owner)
                grant = launcher.bootstrap("hermes")
                served.result(timeout=5)
        assert commands[-1] == ["hermes", "gateway", "ensure", "--json"]
        assert grant["protocols"][-1] == "hermes-gateway-ticket.secret-ticket"
        assert "secret-ticket" not in capsys.readouterr().out


def _rpc_socket(payload):
    class Socket:
        async def send(self, raw):
            self.request = json.loads(raw)

        async def recv(self):
            return json.dumps(payload(self.request["id"]))

    return Socket()


def test_launch_reports_bootstrap_timeout_without_traceback(tmp_path, monkeypatch, capsys):
    args = parse_args(["--model", "example-model", "--cli", "--in", str(tmp_path)])

    def timed_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 90)

    monkeypatch.setattr(launcher.subprocess, "run", timed_out)
    with pytest.raises(SystemExit) as exc:
        launcher.launch(args)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "timed out" in err
    assert "Traceback" not in err


@pytest.mark.platforms("posix")
def test_attach_legacy_reports_timeout(monkeypatch):
    def timed_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 90)

    monkeypatch.setattr(legacy_bootstrap.subprocess, "run", timed_out)
    with pytest.raises(ValueError, match="timed out"):
        legacy_bootstrap.attach_legacy("hermes")


def test_rpc_rejects_non_dict_error():
    ws = _rpc_socket(lambda request_id: {"id": request_id, "error": "boom"})
    with pytest.raises(launcher.LaunchError):
        asyncio.run(launcher.rpc(ws, "example.method", {}))


def test_rpc_rejects_non_dict_result():
    ws = _rpc_socket(lambda request_id: {"id": request_id, "result": ["not", "a", "dict"]})
    with pytest.raises(launcher.LaunchError):
        asyncio.run(launcher.rpc(ws, "example.method", {}))


def test_rpc_rejects_non_dict_frame():
    ws = _rpc_socket(lambda request_id: "not-a-dict")
    with pytest.raises(launcher.LaunchError):
        asyncio.run(launcher.rpc(ws, "example.method", {}))


def test_launch_names_missing_cli_import_not_websockets(tmp_path, monkeypatch, capsys):
    async def create(args):
        return "session-123"

    # A real empty cli.py, so the import error matches production. A namespace
    # mock has no __name__ and gives exc.name None, which masked this bug.
    (tmp_path / "cli.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "cli", raising=False)
    monkeypatch.setattr(launcher, "create_session", create)
    args = parse_args(["--model", "example-model", "--cli"])
    with pytest.raises(SystemExit) as exc:
        launcher.launch(args)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "websockets" not in err
    assert "HermesCLI" in err


@pytest.mark.platforms("posix")
def test_attach_legacy_rejects_non_dict_receipt(monkeypatch):
    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, "[]", "")

    monkeypatch.setattr(legacy_bootstrap.subprocess, "run", run)
    with pytest.raises(ValueError):
        legacy_bootstrap.attach_legacy("hermes")


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("field,value", [("api_origin", 123), ("control_home", 123)])
def test_attach_legacy_rejects_non_string_endpoint_field(monkeypatch, field, value):
    def run(command, **kwargs):
        endpoint = {"profile_id": "/tmp/home", "instance_id": "owner-123", "runtime_protocol": 1,
                    "api_origin": "http://127.0.0.1:12345", "control_home": "/tmp/home"}
        endpoint[field] = value
        return subprocess.CompletedProcess(command, 0, json.dumps({"state": "ready", "endpoint": endpoint}), "")

    monkeypatch.setattr(legacy_bootstrap.subprocess, "run", run)
    with pytest.raises(ValueError):
        legacy_bootstrap.attach_legacy("hermes")


def _setup_pointer(home):
    digest = hashlib.sha256(os.path.normcase(str(home.resolve())).encode()).hexdigest()[:16]
    target_dir = home / f"hermes-gw-{digest}"
    target_dir.mkdir()
    target_dir.chmod(0o700)
    path = target_dir / "control.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    path.chmod(0o600)
    listener.listen(1)
    listener.settimeout(5)
    pointer = home / "gateway.sock.path"
    pointer.write_text(str(path), encoding="utf-8")
    pointer.chmod(0o600)
    return listener


def _pointer_owner(listener, home, ticket):
    def owner():
        with listener.accept()[0] as peer:
            peer.settimeout(5)
            with peer.makefile("rb") as stream:
                request = json.loads(stream.readline(65536))
            assert request["verb"] == "session-ticket"
            assert request["params"]["profile_id"] == str(home)
            peer.sendall(json.dumps({"ok": True, "protocol": 1, "id": 1, "result": {
                "profile_id": str(home), "instance_id": "owner-123", "runtime_protocol": 1,
                "ticket": ticket,
            }}).encode() + b"\n")

    return owner


def _legacy_run(home, commands):
    endpoint = {"profile_id": str(home), "instance_id": "owner-123", "runtime_protocol": 1,
                "api_origin": "http://127.0.0.1:12345", "control_home": str(home)}

    def run(command, **kwargs):
        commands.append(command)
        if "attach" in command:
            return subprocess.CompletedProcess(command, 2, "", "hermes gateway: 'attach' is not a `hermes gateway` command.")
        return subprocess.CompletedProcess(command, 0, json.dumps({"state": "ready", "endpoint": endpoint}))

    return run


@pytest.mark.platforms("posix")
def test_legacy_pointer_socket_is_used_when_no_direct_socket(monkeypatch, capsys):
    import tempfile

    with tempfile.TemporaryDirectory(prefix="fc-", dir="/tmp") as directory:
        home = Path(directory)
        listener = _setup_pointer(home)
        commands = []
        monkeypatch.setattr(launcher.subprocess, "run", _legacy_run(home, commands))
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                served = pool.submit(_pointer_owner(listener, home, "pointer-ticket"))
                grant = launcher.bootstrap("hermes")
                served.result(timeout=5)
        finally:
            listener.close()
        assert commands[-1] == ["hermes", "gateway", "ensure", "--json"]
        assert grant["protocols"][-1] == "hermes-gateway-ticket.pointer-ticket"
        assert "pointer-ticket" not in capsys.readouterr().out


@pytest.mark.platforms("posix")
def test_legacy_pointer_socket_is_used_when_direct_socket_is_world_accessible(monkeypatch):
    import tempfile

    with tempfile.TemporaryDirectory(prefix="fc-", dir="/tmp") as directory:
        home = Path(directory)
        listener = _setup_pointer(home)
        direct = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        direct.bind(str(home / "gateway.sock"))
        (home / "gateway.sock").chmod(0o777)
        commands = []
        monkeypatch.setattr(launcher.subprocess, "run", _legacy_run(home, commands))
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                served = pool.submit(_pointer_owner(listener, home, "fallback-ticket"))
                grant = launcher.bootstrap("hermes")
                served.result(timeout=5)
        finally:
            listener.close()
            direct.close()
        assert grant["protocols"][-1] == "hermes-gateway-ticket.fallback-ticket"


@pytest.mark.platforms("posix")
def test_control_path_rejects_pointer_with_wrong_parent_name(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o700)
    pointer = home / "gateway.sock.path"
    pointer.write_text(str(tmp_path / "hermes-gw-0000000000000000" / "control.sock"), encoding="utf-8")
    pointer.chmod(0o600)
    with pytest.raises(ValueError):
        legacy_bootstrap.control_path(home)
