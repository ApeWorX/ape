from typing import Any

import requests
from web3 import HTTPProvider

from ape.utils.rpc import RetrySettings

try:
    from web3.providers.rpc.utils import ExceptionRetryConfiguration
except ImportError:  # pragma: no cover
    ExceptionRetryConfiguration = None  # type: ignore[assignment,misc]


class RetryingHTTPProvider(HTTPProvider):
    """
    A web3.py HTTP provider that retries rate-limited (HTTP ``429``) and temporarily
    unavailable (HTTP ``503``) responses, using Ape's
    :class:`~ape.utils.rpc.RetrySettings`. Because it sits below ``web3``, it
    covers direct ``provider.web3.eth.*`` calls (such as sending raw transactions)
    and batch requests in addition to the requests made via
    :meth:`~ape_ethereum.provider.Web3Provider.make_request`.

    When the retries run out, it raises :class:`~ape.exceptions.RateLimitRetryError`,
    which Ape does not retry again.

    Use this in your plugin when you build your own web3 instance::

        from ape_ethereum.retry import RetryingHTTPProvider

        provider = RetryingHTTPProvider(uri, retry_settings=self.retry_settings)

    NOTE: web3.py's own built-in retry (which also retries any ``HTTPError``
    without backoff jitter or ``Retry-After`` support) is limited to
    connection errors and timeouts here so retries are never multiplied.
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
