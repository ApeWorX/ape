import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
from random import randint
from typing import Any, TypeVar

import requests
from pydantic import BaseModel, ConfigDict, Field
from requests.models import CaseInsensitiveDict

from ape.exceptions import ProviderNotConnectedError, RateLimitRetryError
from ape.logging import logger
from ape.utils.misc import __version__, _python_version

USER_AGENT: str = f"Ape/{__version__} (Python/{_python_version})"


def allow_disconnected(fn: Callable):
    """
    A decorator that instead of raising :class:`~ape.exceptions.ProviderNotConnectedError`
    warns and returns ``None``.

    Usage example::

        from typing import Optional
        from ape.types import SnapshotID
        from ape.utils import return_none_when_disconnected


        @allow_disconnected
        def try_snapshot(self) -> "SnapshotID | None":
            return self.chain.snapshot()

    """

    def inner(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ProviderNotConnectedError:
            logger.warning("Provider is not connected.")
            return None

    return inner


def stream_response(download_url: str, progress_bar_description: str = "Downloading") -> bytes:
    """
    Download HTTP content by streaming and returning the bytes.
    Progress bar will be displayed in the CLI.

    Args:
        download_url (str): String to get files to download.
        progress_bar_description (str): Downloading word.

    Returns:
        bytes: Content in bytes to show the progress.
    """
    # Lazy import for performance
    from tqdm import tqdm  # type: ignore[import-untyped]

    response = requests.get(download_url, stream=True)
    response.raise_for_status()

    total_size = int(response.headers.get("content-length", 0))
    progress_bar = tqdm(total=total_size, unit="iB", unit_scale=True, leave=False)
    progress_bar.set_description(progress_bar_description)
    content = BytesIO()
    for data in response.iter_content(chunk_size=2**16):
        progress_bar.update(len(data))
        content.write(data)

    progress_bar.close()
    return content.getvalue()


class RPCHeaders(CaseInsensitiveDict):
    """
    A dict-like data-structure for HTTP-headers.
    It is case-insensitive and appends user-agent strings
    rather than overrides.
    """

    def __setitem__(self, key, value):
        if key.lower() != "user-agent" or not self.__contains__("user-agent"):
            return super().__setitem__(key, value)

        # Handle appending the user-agent (without replacing).
        existing_user_agent = self.__getitem__("user-agent")
        parts = [a.strip() for a in value.split(" ")]
        new_parts = []
        for part in parts:
            if part in existing_user_agent:
                # Already added.
                continue
            else:
                new_parts.append(part)

        if new_user_agent := " ".join(new_parts):
            super().__setitem__(key, f"{existing_user_agent} {new_user_agent}")


T = TypeVar("T")

DEFAULT_RETRY_STATUS_CODES: tuple[int, ...] = (429, 503)
"""
HTTP status codes that mean "try again later": ``429`` (Too Many Requests)
and ``503`` (Service Unavailable).
"""


class RetrySettings(BaseModel):
    """
    Settings for how Ape retries requests that a node or an RPC service
    rejects with a rate-limit (HTTP ``429``) or temporary-unavailable
    (HTTP ``503``) response.

    Plugins can supply their own defaults by declaring a ``retry`` field on their
    config class. Ape's providers read it automatically::

        from ape.api import PluginConfig
        from ape.utils import RetrySettings


        class MyConfig(PluginConfig):
            retry: RetrySettings = RetrySettings(max_retries=5, min_retry_delay=500)

    Users can then override individual values in their ``ape-config.yaml``::

        my_plugin:
          retry:
            max_retries: 8

    All delays are in milliseconds.
    """

    model_config = ConfigDict(frozen=True)

    min_retry_delay: int = Field(default=1_000, ge=0)
    """
    The amount of milliseconds to wait before the first retry.
    """

    retry_backoff_factor: float = Field(default=2, ge=1)
    """
    The multiplier applied to the retry delay after each failed attempt.
    """

    max_retry_delay: int = Field(default=30_000, ge=0)
    """
    The maximum length of a single retry delay, including when the server asks for a
    longer wait using the ``Retry-After`` header.
    """

    max_retries: int = Field(default=10, ge=0)
    """
    The maximum number of times to retry a request (not counting the first attempt).
    Use ``0`` to disable retrying.
    """

    retry_jitter: int = Field(default=250, ge=0)
    """
    A random number of milliseconds up to this limit is added to each retry delay.
    """

    retry_status_codes: list[int] = Field(default_factory=lambda: list(DEFAULT_RETRY_STATUS_CODES))
    """
    The HTTP status codes that trigger a retry.
    """

    respect_retry_after: bool = True
    """
    Honor the ``Retry-After`` response header (capped by ``max_retry_delay``).
    """

    def get_delay(self, attempt: int, retry_after: float | None = None) -> float:
        """
        Get the number of seconds to wait before retry number ``attempt``.

        Args:
            attempt (int): The retry number, starting at ``0``.
            retry_after (float | None): The server's requested wait, in seconds, if any.

        Returns:
            float: The delay, in seconds.
        """
        delay = min(self.max_retry_delay, self.min_retry_delay * self.retry_backoff_factor**attempt)
        if retry_after is not None and self.respect_retry_after:
            delay = min(self.max_retry_delay, max(delay, retry_after * 1_000))

        return (delay + randint(0, self.retry_jitter)) / 1000

    def is_retryable(self, err: Exception) -> bool:
        """
        True when the error is a response with one of the retryable status codes.
        """
        status_code, _ = get_error_response_info(err)
        return status_code is not None and status_code in self.retry_status_codes

    def call(
        self,
        func: Callable[[], T],
        description: str = "Request",
        is_rate_limit: Callable[[Exception], bool] | None = None,
    ) -> T:
        """
        Call ``func``, retrying with exponential backoff and jitter when it raises
        a rate-limit error.

        Args:
            func (Callable): The function to call.
            description (str): What is being requested. Used in log and error messages.
            is_rate_limit (Callable[[Exception], bool] | None): A custom handler for
              detecting rate-limits. Defaults to checking the status code of the
              response (HTTP errors and websocket handshake rejections) against
              ``retry_status_codes``.

        Raises:
            :class:`~ape.exceptions.RateLimitRetryError`: When still rate-limited
              after ``max_retries`` retries.
        """
        checker = is_rate_limit or self.is_retryable
        attempt = 0
        while True:
            try:
                return func()
            except Exception as err:
                if not checker(err):
                    # It was not a rate limit error. Raise whatever exception it is.
                    raise

                if attempt >= self.max_retries:
                    raise RateLimitRetryError(
                        f"{description} was rate-limited and still failed after "
                        f"{self.max_retries} retries: {err}"
                    ) from err

                _, headers = get_error_response_info(err)
                delay = self.get_delay(attempt, parse_retry_after(headers))
                logger.warning(
                    f"{description} was rate-limited. Backing-off {delay:.2f}s and then "
                    f"retrying (retry {attempt + 1}/{self.max_retries})..."
                )
                time.sleep(delay)
                attempt += 1


def parse_retry_after(headers: Mapping[str, Any] | None) -> float | None:
    """
    Get the wait requested by a ``Retry-After`` header, in seconds.
    The header may be either a number of seconds or an HTTP-date.

    Args:
        headers (Mapping | None): The response headers (names are case-insensitive).

    Returns:
        float | None: ``None`` when the header is missing or invalid.
    """
    if not headers:
        return None

    value = None
    for key, val in headers.items():
        if str(key).lower() == "retry-after":
            value = val
            break

    if value is None:
        return None

    value = str(value).strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass

    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None

    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)

    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def get_error_response_info(err: Exception) -> tuple[int | None, Mapping[str, Any] | None]:
    """
    Get the HTTP status code and response headers an error carries, if any.
    Understands ``requests.HTTPError``, as well as websocket handshake rejections
    from the ``websockets`` and ``websocket-client`` libraries.
    """
    # requests.HTTPError and websockets.exceptions.InvalidStatus.
    if (response := getattr(err, "response", None)) is not None:
        status = getattr(response, "status_code", None)
        headers = getattr(response, "headers", None)
        if isinstance(status, int):
            return status, headers

    # websockets.exceptions.InvalidStatusCode (legacy) and websocket-client.
    status = getattr(err, "status_code", None)
    if isinstance(status, int):
        headers = getattr(err, "headers", None) or getattr(err, "resp_headers", None)
        return status, headers

    return None, None


def request_with_retry(
    func: Callable[[], T],
    min_retry_delay: int = 1_000,
    retry_backoff_factor: float = 2,
    max_retry_delay: int = 30_000,
    max_retries: int = 10,
    retry_jitter: int = 250,
    is_rate_limit: Callable[[Exception], bool] | None = None,
    retry_status_codes: Iterable[int] | None = None,
    respect_retry_after: bool = True,
    settings: RetrySettings | None = None,
) -> T:
    """
    Make a request with 429/503 rate-limit retry logic: exponential backoff
    with jitter, honoring the ``Retry-After`` response header.

    Args:
        func (Callable): The function to run with rate-limit handling logic.
        min_retry_delay (int): The amount of milliseconds to wait before
          retrying the request. Defaults to ``1_000`` (one second).
        retry_backoff_factor (float): The multiplier applied to the retry delay
          after each failed attempt. Defaults to ``2``.
        max_retry_delay (int): The maximum length of the retry delay.
          Defaults to ``30_000`` (30 seconds).
        max_retries (int): The maximum number of retries.
          Defaults to ``10``.
        retry_jitter (int): A random number of milliseconds up to this limit
          is added to each retry delay. Defaults to ``250`` milliseconds.
        is_rate_limit (Callable[[Exception], bool] | None): A custom handler
          for detecting rate-limits. Defaults to checking the response status
          code against ``retry_status_codes``.
        retry_status_codes (Iterable[int] | None): The HTTP status codes to
          retry. Defaults to ``429`` and ``503``.
        respect_retry_after (bool): Honor the ``Retry-After`` header, capped
          by ``max_retry_delay``. Defaults to ``True``.
        settings (:class:`~ape.utils.rpc.RetrySettings` | None): Provide all of the
          retry settings in one object. When given, it replaces the individual
          settings above.

    Raises:
        :class:`~ape.exceptions.RateLimitRetryError`: When still rate-limited
          after ``max_retries`` retries.
    """
    if settings is None:
        settings = RetrySettings(
            min_retry_delay=min_retry_delay,
            retry_backoff_factor=retry_backoff_factor,
            max_retry_delay=max_retry_delay,
            max_retries=max_retries,
            retry_jitter=retry_jitter,
            retry_status_codes=(
                list(retry_status_codes)
                if retry_status_codes is not None
                else list(DEFAULT_RETRY_STATUS_CODES)
            ),
            respect_retry_after=respect_retry_after,
        )

    return settings.call(func, is_rate_limit=is_rate_limit)
