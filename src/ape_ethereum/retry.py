from typing import Any

import requests
from web3 import HTTPProvider

from ape.utils.rpc import RetrySettings

try:
    from web3.providers.rpc.utils import ExceptionRetryConfiguration
except ImportError:  # pragma: no cover
    ExceptionRetryConfiguration = None  # type: ignore[assignment,misc]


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

    def _make_request(self, method, request_data: bytes) -> bytes:
        return self.retry_settings.call(
            lambda: super(RetryingHTTPProvider, self)._make_request(method, request_data),
            description=f"RPC request '{method}'",
        )

    def make_batch_request(self, batch_requests):
        return self.retry_settings.call(
            lambda: super(RetryingHTTPProvider, self).make_batch_request(batch_requests),
            description="RPC batch request",
        )
