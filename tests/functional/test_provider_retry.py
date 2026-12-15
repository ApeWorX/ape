import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
import requests
from pydantic import Field
from pydantic_settings import SettingsConfigDict
from web3 import HTTPProvider, Web3
from web3.types import RPCEndpoint

from ape.api import PluginConfig
from ape.exceptions import ConfigError, ProviderError, RateLimitRetryError
from ape.utils.rpc import RetrySettings
from ape_ethereum.provider import EthereumNodeProvider, _create_web3
from ape_ethereum.retry import RetryingHTTPProvider, raw_transaction_hash

FAST = RetrySettings(min_retry_delay=1, max_retry_delay=5, retry_jitter=0, max_retries=3)


class _FlakyServer:
    def __init__(self, failures: int, status: int = 429, headers: dict | None = None):
        self.failures = failures
        self.status = status
        self.headers = headers or {}
        self.error: str | None = None
        self.requests: list = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                if len(outer.requests) <= outer.failures:
                    self.send_response(outer.status)
                    for key, value in outer.headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                result: Any
                if outer.error is not None:
                    if isinstance(body, list):
                        result = [
                            {
                                "jsonrpc": "2.0",
                                "id": r["id"],
                                "error": {"code": -32000, "message": outer.error},
                            }
                            for r in body
                        ]
                    else:
                        result = {
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "error": {"code": -32000, "message": outer.error},
                        }
                elif isinstance(body, list):
                    result = [{"jsonrpc": "2.0", "id": r["id"], "result": "0x7a69"} for r in body]
                else:
                    result = {"jsonrpc": "2.0", "id": body["id"], "result": "0x7a69"}

                data = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args, **kwargs):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()


class TestRetryingHTTPProvider:
    @pytest.mark.parametrize("status", (429, 503))
    def test_direct_web3_calls_are_retried(self, status):
        # NOTE: Calls that do not go through `Web3Provider.make_request`.
        with _FlakyServer(2, status) as server:
            web3 = Web3(RetryingHTTPProvider(server.url, retry_settings=FAST))
            assert web3.eth.chain_id == 0x7A69

        assert len(server.requests) == 3

    def test_send_raw_transaction_is_retried(self):
        # Direct web3 call, bypassing Web3Provider.make_request.
        with _FlakyServer(1) as server:
            web3 = Web3(RetryingHTTPProvider(server.url, retry_settings=FAST))
            web3.provider.make_request(RPCEndpoint("eth_sendRawTransaction"), ["0x00"])

        assert [r["method"] for r in server.requests] == ["eth_sendRawTransaction"] * 2

    def test_batch_requests_are_retried(self):
        with _FlakyServer(2, 503) as server:
            provider = RetryingHTTPProvider(server.url, retry_settings=FAST)
            responses = provider.make_batch_request([("eth_chainId", []), ("eth_blockNumber", [])])

        assert len(responses) == 2
        assert len(server.requests) == 3

    def test_honors_retry_after(self, mocker):
        sleep = mocker.patch("ape.utils.rpc.time.sleep")
        settings = RetrySettings(min_retry_delay=1, retry_jitter=0, max_retries=2)
        with _FlakyServer(1, 429, {"Retry-After": "3"}) as server:
            web3 = Web3(RetryingHTTPProvider(server.url, retry_settings=settings))
            assert web3.eth.chain_id == 0x7A69

        sleep.assert_called_once_with(3.0)

    def test_exhaustion(self):
        with _FlakyServer(100, 503) as server:
            web3 = Web3(RetryingHTTPProvider(server.url, retry_settings=FAST))
            with pytest.raises(RateLimitRetryError):
                _ = web3.eth.chain_id

        assert len(server.requests) == FAST.max_retries + 1

    def test_other_http_errors_are_not_retried(self):
        with _FlakyServer(100, 500) as server:
            web3 = Web3(RetryingHTTPProvider(server.url, retry_settings=FAST))
            with pytest.raises(requests.HTTPError):
                _ = web3.eth.chain_id

        assert len(server.requests) == 1


class TestProviderRetrySettings:
    @pytest.fixture
    def provider(self, ethereum):
        return EthereumNodeProvider(network=ethereum.local)

    def test_defaults(self, provider):
        assert provider.retry_settings == RetrySettings()

    def test_from_provider_settings(self, ethereum):
        provider = EthereumNodeProvider(
            network=ethereum.local,
            provider_settings={"retry": {"max_retries": 2, "min_retry_delay": 50}},
        )
        assert provider.retry_settings.max_retries == 2
        assert provider.retry_settings.min_retry_delay == 50
        # Unspecified values keep their defaults.
        assert provider.retry_settings.max_retry_delay == 30_000

    def test_invalid_settings(self, ethereum):
        provider = EthereumNodeProvider(
            network=ethereum.local, provider_settings={"retry": {"max_retries": -1}}
        )
        with pytest.raises(ConfigError, match="Invalid 'retry' settings"):
            _ = provider.retry_settings

    def test_plugin_config_supplies_defaults(self, ethereum):

        class MyConfig(PluginConfig):
            retry: RetrySettings = Field(
                default_factory=lambda: RetrySettings(max_retries=5, min_retry_delay=500)
            )

        class MyProvider(EthereumNodeProvider):
            @property
            def config(self):
                return MyConfig()

        provider = MyProvider(network=ethereum.local)
        assert provider.retry_settings.max_retries == 5
        assert provider.retry_settings.min_retry_delay == 500

        # Users can override a single value.
        provider = MyProvider(
            network=ethereum.local, provider_settings={"retry": {"max_retries": 1}}
        )
        assert provider.retry_settings.max_retries == 1
        # The plugin's other defaults are kept.
        assert provider.retry_settings.min_retry_delay == 500

    def test_nested_env_override_keeps_plugin_defaults(self, monkeypatch, ethereum):
        class MyConfig(PluginConfig):
            retry: RetrySettings = RetrySettings(max_retries=5, min_retry_delay=500)
            model_config = SettingsConfigDict(
                extra="allow", env_prefix="APE_MYPLUGIN_", env_nested_delimiter="__"
            )

        monkeypatch.setenv("APE_MYPLUGIN_RETRY__MAX_RETRIES", "9")
        retry = MyConfig().retry
        assert retry.max_retries == 9
        assert retry.min_retry_delay == 500

    def test_plugin_config_can_compute_settings(self, ethereum):

        class MyConfig(PluginConfig):
            plan: str = "big"

            def get_retry_settings(self):
                return RetrySettings(max_retries=3 if self.plan == "big" else 7)

        class MyProvider(EthereumNodeProvider):
            @property
            def config(self):
                return MyConfig()

        provider = MyProvider(network=ethereum.local)
        assert provider.retry_settings.max_retries == 3

    def test_make_request_uses_settings_and_retries_503(self, mocker, ethereum, mock_web3):
        mocker.patch("ape.utils.rpc.time.sleep")
        provider = EthereumNodeProvider(
            network=ethereum.local, provider_settings={"retry": {"max_retries": 2}}
        )
        provider._web3 = mock_web3

        def fail(*args, **kwargs):
            response = mocker.MagicMock()
            response.status_code = 503
            response.headers = {}
            raise requests.HTTPError(response=response)

        mock_web3.provider.make_request.side_effect = fail
        with pytest.raises(RateLimitRetryError):
            provider.make_request("eth_chainId")

        assert mock_web3.provider.make_request.call_count == 3

    def test_requests_are_not_retried_twice(self, ethereum):
        provider = EthereumNodeProvider(network=ethereum.local)
        with _FlakyServer(1_000, 429) as server:
            provider._web3 = _create_web3(http_uri=server.url, retry_settings=FAST)
            with pytest.raises(RateLimitRetryError):
                provider.make_request("eth_chainId")

        assert len(server.requests) == FAST.max_retries + 1

    def test_make_request_retries_through_web3_layer(self, ethereum):
        provider = EthereumNodeProvider(network=ethereum.local)
        with _FlakyServer(2, 503, {"Retry-After": "0"}) as server:
            provider._web3 = _create_web3(http_uri=server.url, retry_settings=FAST)
            assert provider.make_request("eth_chainId") == "0x7a69"
            # Direct web3 access is covered as well.
            assert provider.web3.eth.chain_id == 0x7A69

        # NOTE: Includes the `web3_clientVersion` probe made when web3 connects.
        methods = [r["method"] for r in server.requests]
        assert methods.count("eth_chainId") == 2
        assert len(methods) == 5


RAW_TX = "0x02f86c0184"
RAW_TX_HASH = raw_transaction_hash(RAW_TX)


class TestAlreadyKnownAfterRetry:
    @pytest.mark.parametrize(
        "message", ("already known", "KNOWN TRANSACTION: 0x1234", "AlreadyKnown")
    )
    def test_retry_then_already_known_returns_hash(self, message):
        with _FlakyServer(1) as server:
            server.error = message
            web3 = Web3(RetryingHTTPProvider(server.url, retry_settings=FAST))
            response = web3.provider.make_request(RPCEndpoint("eth_sendRawTransaction"), [RAW_TX])

        assert response["result"] == RAW_TX_HASH
        assert len(server.requests) == 2

    def test_already_known_on_first_attempt_is_an_error(self):
        with _FlakyServer(0) as server:
            server.error = "already known"
            web3 = Web3(RetryingHTTPProvider(server.url, retry_settings=FAST))
            response = web3.provider.make_request(RPCEndpoint("eth_sendRawTransaction"), [RAW_TX])

        assert "error" in response
        assert len(server.requests) == 1

    def test_nonce_too_low_after_retry_is_an_error(self):
        with _FlakyServer(1) as server:
            server.error = "nonce too low"
            web3 = Web3(RetryingHTTPProvider(server.url, retry_settings=FAST))
            response = web3.provider.make_request(RPCEndpoint("eth_sendRawTransaction"), [RAW_TX])

        assert "error" in response

    def test_batch_retry_then_already_known_returns_hash(self):
        with _FlakyServer(1, 503) as server:
            server.error = "already known"
            provider = RetryingHTTPProvider(server.url, retry_settings=FAST)
            responses = provider.make_batch_request(
                [("eth_chainId", []), ("eth_sendRawTransaction", [RAW_TX])]
            )

        results = {r["id"]: r for r in responses}
        sent = {r["method"]: r["id"] for r in server.requests[-1]}
        assert results[sent["eth_sendRawTransaction"]]["result"] == RAW_TX_HASH
        # Other methods keep their error.
        assert "error" in results[sent["eth_chainId"]]
        assert len(server.requests) == 2

    def test_batch_already_known_on_first_attempt_is_an_error(self):
        with _FlakyServer(0) as server:
            server.error = "already known"
            provider = RetryingHTTPProvider(server.url, retry_settings=FAST)
            responses = provider.make_batch_request([("eth_sendRawTransaction", [RAW_TX])])

        assert "error" in responses[0]

    def test_make_request_retry_then_already_known_returns_hash(self, ethereum):
        # A plain HTTP provider, so the retry happens in `make_request` itself.
        provider = EthereumNodeProvider(network=ethereum.local)
        with _FlakyServer(1, 429, {"Retry-After": "0"}) as server:
            server.error = "already known"
            provider._web3 = Web3(HTTPProvider(server.url))
            server.requests.clear()
            assert provider.make_request("eth_sendRawTransaction", [RAW_TX]) == RAW_TX_HASH

        assert len(server.requests) == 2

    def test_make_request_already_known_on_first_attempt_raises(self, ethereum):
        provider = EthereumNodeProvider(network=ethereum.local)
        with _FlakyServer(0) as server:
            server.error = "already known"
            provider._web3 = Web3(HTTPProvider(server.url))
            with pytest.raises(ProviderError, match="already known"):
                provider.make_request("eth_sendRawTransaction", [RAW_TX])

        assert len(server.requests) == 1

    def test_make_request_through_retrying_provider(self, ethereum):
        provider = EthereumNodeProvider(network=ethereum.local)
        with _FlakyServer(1, 503, {"Retry-After": "0"}) as server:
            provider._web3 = _create_web3(http_uri=server.url, retry_settings=FAST)
            provider.make_request("eth_chainId")  # Connects the AutoProvider.
            server.requests.clear()
            server.error = "already known"
            assert provider.make_request("eth_sendRawTransaction", [RAW_TX]) == RAW_TX_HASH

        assert len(server.requests) == 2

    def test_make_request_through_retrying_provider_first_attempt_raises(self, ethereum):
        provider = EthereumNodeProvider(network=ethereum.local)
        with _FlakyServer(0) as server:
            provider._web3 = _create_web3(http_uri=server.url, retry_settings=FAST)
            provider.make_request("eth_chainId")  # Connects the AutoProvider.
            server.requests.clear()
            server.error = "already known"
            with pytest.raises(ProviderError, match="already known"):
                provider.make_request("eth_sendRawTransaction", [RAW_TX])
