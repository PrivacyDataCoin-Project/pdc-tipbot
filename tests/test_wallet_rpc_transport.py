import pytest

from tipbot.config import Settings
from tipbot.wallet import WalletClient, WalletError


@pytest.mark.parametrize("url", [
    "", "http://localhost:19225/json_rpc", "http://127.0.0.1:19225/json_rpc",
    "http://[::1]:19225/json_rpc", "https://wallet.example/json_rpc",
])
def test_wallet_rpc_accepts_safe_endpoints(url):
    WalletClient(Settings(wallet_rpc_url=url))


@pytest.mark.parametrize("url", [
    "http://wallet.example/json_rpc", "http://192.168.1.1/",
    "http://localhost.evil/", "ftp://localhost/", "https://user:pass@wallet.example/",
    "https://wallet.example:bad/", "https://",
])
def test_wallet_rpc_rejects_unsafe_endpoints(url):
    with pytest.raises(WalletError):
        WalletClient(Settings(wallet_rpc_url=url))


def test_wallet_rpc_does_not_follow_redirects(monkeypatch):
    client = WalletClient(Settings(wallet_rpc_url="https://wallet.example/json_rpc"))

    def post(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        return type("Response", (), {"status_code": 302})()

    monkeypatch.setattr(client._session, "post", post)
    with pytest.raises(WalletError, match="redirect"):
        client.get_address()
