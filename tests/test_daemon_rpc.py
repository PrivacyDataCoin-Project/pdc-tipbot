from __future__ import annotations

import json
from typing import Any

import pytest

from tipbot.config import Settings
from tipbot.daemon_rpc import DaemonRpcClient, DaemonRpcError
from tipbot.wallet import WalletClient, WalletError


class _FakeZmqSock:
    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.sent: list[str] = []
        self.closed = False

    def send_string(self, payload: str) -> None:
        self.sent.append(payload)

    def recv(self) -> bytes:
        if not self.replies:
            raise RuntimeError("no reply queued")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, (bytes, bytearray)):
            return bytes(reply)
        return json.dumps(reply).encode("utf-8")

    def close(self, _linger: int = 0) -> None:
        self.closed = True


def _settings(**kwargs: Any) -> Settings:
    base = dict(
        telegram_token="",
        matrix_access_token="",
        matrix_password="",
        wallet_rpc_url="",
        daemon_transport="zmq",
        daemon_zmq_rpc="tcp://127.0.0.1:19112",
        daemon_rpc_url="http://127.0.0.1:19211",
    )
    base.update(kwargs)
    return Settings(**base)


def test_zmq_getinfo_and_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    sock = _FakeZmqSock(
        [
            {"jsonrpc": "2.0", "id": "0", "result": {"height": 42}},
            {
                "jsonrpc": "2.0",
                "id": "0",
                "result": {"alias_details": {"address": "PxALIAS"}},
            },
        ]
    )
    client = DaemonRpcClient(_settings())
    monkeypatch.setattr(client, "_ensure_zmq_unlocked", lambda: sock)

    assert client.get_height() == 42
    assert client.get_alias_address("PdCTipBot") == "PxALIAS"
    assert '"method":"getinfo"' in sock.sent[0]
    assert '"method":"get_alias_details"' in sock.sent[1]
    assert '"alias":"pdctipbot"' in sock.sent[1]


def test_zmq_error_recreates_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    sock = _FakeZmqSock([TimeoutError("boom")])
    client = DaemonRpcClient(_settings())
    monkeypatch.setattr(client, "_ensure_zmq_unlocked", lambda: sock)
    closed = {"n": 0}

    def _close() -> None:
        closed["n"] += 1
        sock.close(0)

    monkeypatch.setattr(client, "_close_zmq_unlocked", _close)
    with pytest.raises(DaemonRpcError, match="ZMQ"):
        client.json_rpc("getinfo")
    assert closed["n"] == 1
    assert sock.closed


def test_wallet_resolve_uses_daemon() -> None:
    settings = _settings()
    daemon = DaemonRpcClient(settings)

    class StubDaemon(DaemonRpcClient):
        def get_alias_address(self, alias: str) -> str:  # type: ignore[override]
            assert alias == "alice"
            return "PxALICE"

    wallet = WalletClient(settings, daemon=StubDaemon(settings))
    assert wallet.resolve_destination("@Alice") == "PxALICE"
    assert wallet.resolve_destination("PxPLAIN") == "PxPLAIN"


def test_wallet_alias_maps_daemon_error() -> None:
    settings = _settings()

    class Boom(DaemonRpcClient):
        def get_alias_address(self, alias: str) -> str:  # type: ignore[override]
            raise DaemonRpcError(f"alias @{alias} not found")

    wallet = WalletClient(settings, daemon=Boom(settings))
    with pytest.raises(WalletError, match="not found"):
        wallet.resolve_destination("@missing")
