"""PDC daemon RPC over ZMQ (preferred) or HTTP."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Optional

import requests

from tipbot.config import Settings

logger = logging.getLogger("pdc-tipbot.daemon")


class DaemonRpcError(RuntimeError):
    pass


class DaemonRpcClient:
    """JSON-RPC client for pdcd. Default transport is ZMQ REQ → daemon REP."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http = requests.Session()
        self._zmq_lock = threading.Lock()
        self._zmq_ctx: Any = None
        self._zmq_sock: Any = None

    @property
    def enabled(self) -> bool:
        if self.settings.daemon_transport == "zmq":
            return bool(self.settings.daemon_zmq_rpc)
        return bool(self.settings.daemon_rpc_url)

    def close(self) -> None:
        with self._zmq_lock:
            self._close_zmq_unlocked()

    def json_rpc(self, method: str, params: Optional[dict[str, Any]] = None) -> Any:
        if not self.enabled:
            raise DaemonRpcError("daemon RPC disabled")
        payload = {
            "jsonrpc": "2.0",
            "id": "0",
            "method": method,
            "params": params or {},
        }
        if self.settings.daemon_transport == "zmq":
            data = self._zmq_call(payload)
        else:
            data = self._http_json_rpc(payload)
        if data.get("error"):
            err = data["error"]
            raise DaemonRpcError(f"{err.get('code')}: {err.get('message')}")
        return data.get("result")

    def getinfo(self) -> dict[str, Any]:
        """Return daemon getinfo object (height, etc.)."""
        if not self.enabled:
            return {}
        if self.settings.daemon_transport == "zmq":
            result = self.json_rpc("getinfo")
            return result if isinstance(result, dict) else {}
        # Legacy HTTP REST endpoint used by tipbot historically.
        url = f"{self.settings.daemon_rpc_url.rstrip('/')}/getinfo"
        try:
            resp = self._http.get(url, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except (requests.RequestException, ValueError, TypeError) as exc:
            raise DaemonRpcError(f"getinfo failed: {exc}") from exc

    def get_height(self) -> int:
        try:
            info = self.getinfo()
            return int(info.get("height") or 0)
        except (DaemonRpcError, ValueError, TypeError) as exc:
            logger.warning("daemon getinfo height failed: %s", exc)
            return 0

    def get_alias_address(self, alias: str) -> str:
        alias = (alias or "").strip().lower()
        if not alias:
            raise DaemonRpcError("empty alias")
        try:
            result = self.json_rpc("get_alias_details", {"alias": alias})
        except DaemonRpcError as exc:
            raise DaemonRpcError(f"alias @{alias} not found") from exc
        details = (result or {}).get("alias_details") or {}
        address = str(details.get("address") or "")
        if not address:
            raise DaemonRpcError(f"alias @{alias} has no address")
        return address

    def _http_json_rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.settings.daemon_rpc_url.rstrip('/')}/json_rpc"
        try:
            resp = self._http.post(url, json=payload, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            raise DaemonRpcError(f"daemon HTTP transport error: {exc}") from exc
        if not isinstance(data, dict):
            raise DaemonRpcError("daemon HTTP returned non-object JSON")
        return data

    def _zmq_call(self, payload: dict[str, Any]) -> dict[str, Any]:
        request = json.dumps(payload, separators=(",", ":"))
        with self._zmq_lock:
            try:
                sock = self._ensure_zmq_unlocked()
                sock.send_string(request)
                raw = sock.recv()
            except Exception as exc:
                # REQ sockets must be recreated after a failed round-trip.
                self._close_zmq_unlocked()
                raise DaemonRpcError(f"daemon ZMQ transport error: {exc}") from exc
        try:
            text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            data = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DaemonRpcError(f"daemon ZMQ bad JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise DaemonRpcError("daemon ZMQ returned non-object JSON")
        return data

    def _ensure_zmq_unlocked(self) -> Any:
        try:
            import zmq
        except ImportError as exc:
            raise DaemonRpcError("pyzmq is required for DAEMON_TRANSPORT=zmq") from exc
        if self._zmq_ctx is None:
            self._zmq_ctx = zmq.Context.instance()
        if self._zmq_sock is None:
            sock = self._zmq_ctx.socket(zmq.REQ)
            sock.setsockopt(zmq.LINGER, 0)
            sock.setsockopt(zmq.RCVTIMEO, 30_000)
            sock.setsockopt(zmq.SNDTIMEO, 30_000)
            sock.connect(self.settings.daemon_zmq_rpc)
            self._zmq_sock = sock
            logger.info("daemon ZMQ connected to %s", self.settings.daemon_zmq_rpc)
        return self._zmq_sock

    def _close_zmq_unlocked(self) -> None:
        sock = self._zmq_sock
        self._zmq_sock = None
        if sock is not None:
            try:
                sock.close(0)
            except Exception:
                pass
