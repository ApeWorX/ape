import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

import requests
from eth_typing import URI
from eth_utils import keccak, to_bytes, to_hex
from web3 import HTTPProvider
from web3._utils.batching import sort_batch_response_by_response_ids

from ape.utils.rpc import RetrySettings

try:
    from web3.providers.rpc.utils import ExceptionRetryConfiguration
except ImportError:  # pragma: no cover
    ExceptionRetryConfiguration = None  # type: ignore[assignment,misc]

RAW_TRANSACTION_METHOD = "eth_sendRawTransaction"

# Substrings (lowercase) of the errors clients return when re-sending a known transaction.
ALREADY_KNOWN_ERRORS = ("already known", "known transaction", "alreadyknown")


def _error_message(response: Any) -> str | None:
    error = response.get("error") if isinstance(response, dict) else None
    if error is None:
        return None

    return str(error.get("message", "") if isinstance(error, dict) else error)


def is_already_known_error(message: Any) -> bool:
    lowered = str(message).lower()
    return any(known in lowered for known in ALREADY_KNOWN_ERRORS)


def raw_transaction_hash(raw_transaction: Any) -> str:
    return to_hex(keccak(to_bytes(hexstr=raw_transaction)))


def _as_success(response: dict, raw_transaction: Any) -> dict:
    result = {k: v for k, v in response.items() if k != "error"}
    result["result"] = raw_transaction_hash(raw_transaction)
    return result


def already_known_as_success(request_data: bytes, raw_response: bytes) -> bytes:
    """
    Turn "already known" errors for ``eth_sendRawTransaction`` into a success holding
    the transaction hash. Only call this for a response to a retried request.
    Handles single and batch requests; anything else is returned unchanged.
    """
    try:
        request = json.loads(request_data)
        response = json.loads(raw_response)
    except ValueError:
        return raw_response

    if isinstance(request, dict):
        requests_by_id = {request.get("id"): request}
    elif isinstance(request, list):
        requests_by_id = {r.get("id"): r for r in request if isinstance(r, dict)}
    else:
        return raw_response

    changed = False

    def fix(item: Any) -> Any:
        nonlocal changed
        message = _error_message(item)
        if message is None or not is_already_known_error(message):
            return item

        sent = requests_by_id.get(item.get("id"))
        if sent is None and len(requests_by_id) == 1 and not isinstance(request, list):
            sent = request
        if sent is None or sent.get("method") != RAW_TRANSACTION_METHOD:
            return item

        params = sent.get("params") or []
        if not params:
            return item

        changed = True
        return _as_success(item, params[0])

    if isinstance(response, list):
        fixed: Any = [fix(item) for item in response]
    else:
        fixed = fix(response)

    return json.dumps(fixed).encode() if changed else raw_response


# TODO: In v0.9, look into upstreaming this into web3.py (extend HTTPProvider's
#   ExceptionRetryConfiguration with retry status codes, Retry-After, jitter and
#   max delay) and use web3's built-in retry instead.
class RetryingHTTPProvider(HTTPProvider):
    """
    A web3.py HTTP provider that retries HTTP 429/503 responses using
    :class:`~ape.utils.rpc.RetrySettings`, including direct ``web3.eth.*`` calls
    and batch requests. Raises :class:`~ape.exceptions.RateLimitRetryError` when
    retries run out, which ``make_request`` does not retry again.

    web3.py's built-in retry is limited to connection errors and timeouts here
    so the two retries don't multiply.
    """

    def __init__(
        self, *args: Any, retry_settings: RetrySettings | None = None, **kwargs: Any
    ) -> None:
        if (
            "exception_retry_configuration" not in kwargs
            and ExceptionRetryConfiguration is not None
        ):
            kwargs["exception_retry_configuration"] = ExceptionRetryConfiguration(
                errors=(ConnectionError, requests.Timeout)
            )

        super().__init__(*args, **kwargs)
        self.retry_settings = retry_settings or RetrySettings()
        self._send_counts = threading.local()
        self._request_session_manager = cast(
            Any, _CountingSessionManager(self._request_session_manager, self._count_send)
        )

    def _count_send(self) -> None:
        if getattr(self._send_counts, "value", None) is not None:
            self._send_counts.value += 1

    def _send_with_retry(self, method: Any, request_data: bytes, description: str) -> bytes:
        # An earlier attempt may have reached the node, so a retried raw send that
        # fails with "already known" counts as success.
        counts = self._send_counts
        counts.value = 0

        def send() -> bytes:
            if method is None:
                # Batch requests bypass web3.py's per-method retry, as in `HTTPProvider`.
                return self._request_session_manager.make_post_request(
                    cast(URI, self.endpoint_uri), request_data, **self.get_request_kwargs()
                )

            return HTTPProvider._make_request(self, method, request_data)

        try:
            raw_response = self.retry_settings.call(send, description=description)
            # The count includes re-sends made by web3.py's own connection-error retry.
            retried = counts.value > 1
        finally:
            counts.value = None

        if retried:
            raw_response = already_known_as_success(request_data, raw_response)

        return raw_response

    def _make_request(self, method, request_data: bytes) -> bytes:
        return self._send_with_retry(method, request_data, f"RPC request '{method}'")

    def make_batch_request(self, batch_requests):
        request_data = self.encode_batch_rpc_request(batch_requests)
        raw_response = self._send_with_retry(None, request_data, "RPC batch request")
        response = self.decode_rpc_response(raw_response)
        if not isinstance(response, list):
            # RPC errors return only one response with the error object.
            return response

        return sort_batch_response_by_response_ids(response)


class _CountingSessionManager:
    """Delegates to web3.py's session manager, counting posts per thread while enabled."""

    def __init__(self, manager: Any, on_send: Any) -> None:
        self._manager = manager
        self._on_send = on_send

    def __getattr__(self, name: str) -> Any:
        return getattr(self._manager, name)

    def make_post_request(self, *args: Any, **kwargs: Any) -> bytes:
        self._on_send()
        return self._manager.make_post_request(*args, **kwargs)


def _http_session_manager(provider: Any) -> Any:
    manager = getattr(provider, "_request_session_manager", None)
    if manager is None:  # ``AutoProvider``
        manager = getattr(
            getattr(provider, "_active_provider", None), "_request_session_manager", None
        )
    return manager if hasattr(manager, "make_post_request") else None


class HTTPSendCount:
    """Number of HTTP posts made while counting."""

    count = 0


@contextmanager
def count_http_sends(provider: Any) -> Iterator[HTTPSendCount]:
    """
    Count the HTTP posts a web3 provider makes, including re-sends by web3.py's
    own retry. The count stays 0 for providers that are not HTTP.
    """
    counter = HTTPSendCount()
    manager = _http_session_manager(provider)
    if manager is None:
        yield counter
        return

    owner = provider if getattr(provider, "_request_session_manager", None) is manager else None
    if owner is None:
        owner = provider._active_provider

    def on_send() -> None:
        counter.count += 1

    owner._request_session_manager = _CountingSessionManager(manager, on_send)
    try:
        yield counter
    finally:
        owner._request_session_manager = manager
