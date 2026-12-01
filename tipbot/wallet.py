"""PDC/Zano-compatible wallet JSON-RPC client."""

from __future__ import annotations

import logging
import ipaddress
import secrets
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

import requests

from tipbot.config import Settings

logger = logging.getLogger("pdc-tipbot.wallet")


class WalletError(RuntimeError):
    pass


def _validate_wallet_rpc_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
        if (not host or parsed.username is not None or parsed.password is not None
                or any(c.isspace() or ord(c) < 32 for c in url)
                or (port is not None and not 1 <= port <= 65535)):
            raise ValueError
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host.lower() == "localhost"
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError
    except ValueError:
        raise WalletError("wallet RPC requires HTTPS except on loopback") from None


@dataclass
class Payment:
    payment_id: str
    tx_hash: str
    amount: int
    block_height: int
    unlock_time: int = 0


class WalletClient:
    """Talks to simplewallet RPC. Dry-run when URL is empty."""

    def __init__(self, settings: Settings) -> None:
        if settings.wallet_rpc_url:
            _validate_wallet_rpc_url(settings.wallet_rpc_url)
        self.settings = settings
        self._session = requests.Session()
        self._dry_address = "pdcDRYRUNADDRESSPLACEHOLDER000000000000000000000000000000000000000000000000000000000"

    @property
    def enabled(self) -> bool:
        return self.settings.wallet_enabled

    def _call(self, method: str, params: Optional[dict[str, Any]] = None) -> Any:
        if not self.enabled:
            raise WalletError("wallet RPC disabled (dry-run)")
        payload = {"jsonrpc": "2.0", "id": 0, "method": method, "params": params or {}}
        auth = None
        if self.settings.wallet_rpc_user:
            auth = (self.settings.wallet_rpc_user, self.settings.wallet_rpc_password)
        try:
            resp = self._session.post(
                self.settings.wallet_rpc_url,
                json=payload,
                auth=auth,
                timeout=60,
                allow_redirects=False,
            )
            if 300 <= resp.status_code < 400:
                raise WalletError("wallet RPC redirects are not allowed")
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            raise WalletError(f"wallet RPC transport error: {exc}") from exc
        if "error" in data and data["error"]:
            err = data["error"]
            raise WalletError(f"{err.get('code')}: {err.get('message')}")
        return data.get("result")

    def get_address(self) -> str:
        if not self.enabled:
            return self._dry_address
        result = self._call("getaddress")
        return str(result["address"])

    def get_balance_native(self) -> int:
        if not self.enabled:
            return 0
        result = self._call("getbalance")
        # Zano/PDC variants: balance | balance_or | unlocked_balance
        for key in ("balance", "unlocked_balance", "balance_or"):
            if key in result:
                return int(result[key])
        if "balances" in result:
            for item in result["balances"]:
                asset = str(item.get("asset_info", {}).get("asset_id", "") or item.get("asset_id", ""))
                if not asset or asset == self.settings.pdc_asset_id:
                    return int(item.get("total", item.get("unlocked", 0)))
        return 0

    def make_integrated_address(self, payment_id: Optional[str] = None) -> tuple[str, str]:
        pid = (payment_id or secrets.token_hex(8)).lower()
        if len(pid) != 16:
            raise ValueError("payment_id must be 8 bytes hex (16 chars)")
        if not self.enabled:
            return f"i{self._dry_address}{pid}", pid
        result = self._call("make_integrated_address", {"payment_id": pid})
        return str(result["integrated_address"]), str(result["payment_id"]).lower()

    def resolve_destination(self, address_or_alias: str) -> str:
        """Resolve @alias via daemon; pass through standard/integrated addresses."""
        raw = (address_or_alias or "").strip()
        if not raw:
            raise ValueError("empty destination")
        if not raw.startswith("@"):
            return raw
        alias = raw[1:].strip().lower()
        if not alias:
            raise ValueError("empty alias")
        url = f"{self.settings.daemon_rpc_url.rstrip('/')}/json_rpc"
        payload = {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "get_alias_details",
            "params": {"alias": alias},
        }
        try:
            resp = self._session.post(url, json=payload, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            raise WalletError(f"alias resolve failed: {exc}") from exc
        if data.get("error"):
            raise WalletError(f"alias @{alias} not found")
        details = (data.get("result") or {}).get("alias_details") or {}
        address = str(details.get("address") or "")
        if not address:
            raise WalletError(f"alias @{alias} has no address")
        return address

    def transfer(self, address: str, amount_atomic: int, comment: str = "") -> str:
        if amount_atomic <= 0:
            raise ValueError("transfer amount must be positive")
        if not self.enabled:
            return f"dryrun_{secrets.token_hex(16)}"
        dest = self.resolve_destination(address)
        params: dict[str, Any] = {
            "destinations": [
                {
                    "address": dest,
                    "amount": amount_atomic,
                    "asset_id": self.settings.pdc_asset_id,
                }
            ],
            "fee": self.settings.transfer_fee_atomic,
            "mixin": 15,
            "push_payer": False,
            "hide_receiver": True,
        }
        if comment:
            params["comment"] = comment
        result = self._call("transfer", params)
        return str(result["tx_hash"])

    def get_bulk_payments(
        self,
        payment_ids: list[str],
        min_block_height: int = 0,
        *,
        allow_locked: bool = False,
    ) -> list[Payment]:
        if not payment_ids:
            return []
        if not self.enabled:
            return []
        result = self._call(
            "get_bulk_payments",
            {
                "payment_ids": [p.lower() for p in payment_ids],
                "min_block_height": min_block_height,
                "allow_locked_transactions": bool(allow_locked),
            },
        )
        # Wallet may return the same payment twice (once with block_height=0).
        # Keep the richest entry per (tx_hash, payment_id).
        best: dict[tuple[str, str], Payment] = {}
        for item in result.get("payments", []) or []:
            amount = int(item.get("amount", 0))
            pay = Payment(
                payment_id=str(item["payment_id"]).lower(),
                tx_hash=str(item["tx_hash"]),
                amount=amount,
                block_height=int(item.get("block_height", 0) or 0),
                unlock_time=int(item.get("unlock_time", 0) or 0),
            )
            key = (pay.tx_hash, pay.payment_id)
            prev = best.get(key)
            if prev is None or pay.block_height > prev.block_height:
                best[key] = pay
            elif prev is not None and pay.block_height == prev.block_height:
                # Prefer unlocked / higher amount if tied
                if pay.unlock_time == 0 and prev.unlock_time != 0:
                    best[key] = pay
                elif pay.amount > prev.amount:
                    best[key] = pay
        return list(best.values())

    def get_height(self) -> int:
        """Chain height from local daemon (wallet RPC has no reliable getheight)."""
        if not self.enabled and not self.settings.daemon_rpc_url:
            return 0
        url = f"{self.settings.daemon_rpc_url.rstrip('/')}/getinfo"
        try:
            resp = self._session.get(url, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            return int(data.get("height") or 0)
        except (requests.RequestException, ValueError, TypeError) as exc:
            logger.warning("daemon getinfo height failed: %s", exc)
            return 0

    def get_unlocked_native(self) -> int:
        if not self.enabled:
            return 0
        result = self._call("getbalance")
        if "unlocked_balance" in result:
            return int(result["unlocked_balance"])
        if "balances" in result:
            for item in result["balances"]:
                asset = str(
                    item.get("asset_info", {}).get("asset_id", "")
                    or item.get("asset_id", "")
                )
                if not asset or asset == self.settings.pdc_asset_id:
                    return int(item.get("unlocked", item.get("total", 0)))
        return int(result.get("balance", 0))
