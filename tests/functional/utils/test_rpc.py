from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import ClassVar

import pytest
import requests
from pydantic import ValidationError

from ape.exceptions import ProviderError, RateLimitRetryError
from ape.utils import RetrySettings as ExportedRetrySettings
from ape.utils.rpc import (
    RetrySettings,
    RPCHeaders,
    get_error_response_info,
    parse_retry_after,
    request_with_retry,
    stream_response,
)


def test_stream_response(mocker):
    expected = b"".join(bytes([i]) * 128 for i in range(256))
    response = mocker.MagicMock()
    response.headers = {"content-length": str(len(expected))}
    response.iter_content.return_value = [expected[:1024], expected[1024:]]

    get = mocker.patch("ape.utils.rpc.requests.get", return_value=response)

    actual = stream_response("https://example.com/package.zip")

    get.assert_called_once_with("https://example.com/package.zip", stream=True)
    response.raise_for_status.assert_called_once_with()
    response.iter_content.assert_called_once_with(chunk_size=2**16)
    assert actual == expected


class TestRPCHeaders:
    @pytest.fixture
    def headers(self):
        return RPCHeaders()

    @pytest.mark.parametrize("key", ("Content-Type", "CONTENT-TYPE"))
    def test_setitem_key_case_insensitive(self, key, headers):
        headers[key] = "application/javascript"
        headers[key.lower()] = "application/json"
        assert headers[key] == "application/json"
        assert headers[key.lower()] == "application/json"

    def test_setitem_user_agent_does_not_add_twice(self, headers):
        expected = "test-user-agent/1.0"
        headers["User-Agent"] = expected
        # Add again. It should not add twice.
        headers["User-Agent"] = expected
        assert headers["User-Agent"] == expected

    def test_setitem_user_agent_appends(self, headers):
        headers["User-Agent"] = "test0/1.0"
        headers["User-Agent"] = "test1/2.0"
        assert headers["User-Agent"] == "test0/1.0 test1/2.0"

    def test_setitem_user_agent_parts_exist(self, headers):
        """
        Tests the case when user-agents share a sub-set
        of each other, that it does not duplicate.
        """
        headers["User-Agent"] = "test0/1.0"
        # The beginning of the user-agent is already present.
        # It shouldn't add the full thing.
        headers["User-Agent"] = "test0/1.0 test1/2.0"
        assert headers["User-Agent"] == "test0/1.0 test1/2.0"
        # unexpected = "test0/1.0 test0/1.0 test1/2.0"

    @pytest.mark.parametrize("key", ("user-agent", "User-Agent", "USER-AGENT"))
    def test_contains_user_agent(self, key, headers):
        headers["User-Agent"] = "test0/1.0"
        assert key in headers


def _http_error(status_code: int, headers: dict | None = None) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    return requests.HTTPError(f"{status_code} error", response=response)


class _Flaky:
    """Raises the given errors in order and then returns 'ok'."""

    def __init__(self, *errors: Exception):
        self.errors = list(errors)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)

        return "ok"


@pytest.fixture
def sleeps(mocker):
    return mocker.patch("ape.utils.rpc.time.sleep")


def _delays(sleeps) -> list[float]:
    return [c.args[0] for c in sleeps.call_args_list]


class TestRetrySettings:
    def test_exported_from_utils(self):
        assert ExportedRetrySettings is RetrySettings

    def test_defaults(self):
        settings = RetrySettings()
        assert settings.min_retry_delay == 1_000
        assert settings.max_retries == 10
        assert settings.retry_status_codes == [429, 503]
        assert settings.respect_retry_after is True

    def test_from_config_dict(self):
        settings = RetrySettings.model_validate({"max_retries": 2, "retry_status_codes": [429]})
        assert settings.max_retries == 2
        assert settings.retry_status_codes == [429]
        # Round-trips, so it survives being part of a PluginConfig.
        assert RetrySettings.model_validate(settings.model_dump()) == settings

    @pytest.mark.parametrize("field", ("max_retries", "min_retry_delay", "retry_jitter"))
    def test_negative_values_rejected(self, field):
        with pytest.raises(ValidationError):
            RetrySettings(**{field: -1})

    def test_exponential_backoff_is_capped(self):
        settings = RetrySettings(
            min_retry_delay=500, retry_backoff_factor=2, max_retry_delay=3_000, retry_jitter=0
        )
        assert [settings.get_delay(i) for i in range(5)] == [0.5, 1.0, 2.0, 3.0, 3.0]

    def test_jitter_is_added(self):
        settings = RetrySettings(min_retry_delay=1_000, retry_jitter=500)
        delays = {settings.get_delay(0) for _ in range(50)}
        assert all(1.0 <= d <= 1.5 for d in delays)
        assert len(delays) > 1

    def test_retry_after_raises_delay_but_is_capped(self):
        settings = RetrySettings(min_retry_delay=100, max_retry_delay=5_000, retry_jitter=0)
        assert settings.get_delay(0, retry_after=2) == 2.0
        assert settings.get_delay(0, retry_after=60) == 5.0
        # Never shorter than the backoff.
        assert settings.get_delay(3, retry_after=0.1) == 0.8

    def test_retry_after_can_be_disabled(self):
        settings = RetrySettings(min_retry_delay=100, retry_jitter=0, respect_retry_after=False)
        assert settings.get_delay(0, retry_after=2) == 0.1

    @pytest.mark.parametrize("status_code", (429, 503))
    def test_retries_default_status_codes(self, sleeps, status_code):
        func = _Flaky(_http_error(status_code), _http_error(status_code))
        assert RetrySettings(retry_jitter=0).call(func) == "ok"
        assert func.calls == 3
        assert _delays(sleeps) == [1.0, 2.0]

    @pytest.mark.parametrize("status_code", (400, 404, 500))
    def test_does_not_retry_other_status_codes(self, sleeps, status_code):
        func = _Flaky(_http_error(status_code))
        with pytest.raises(requests.HTTPError):
            RetrySettings().call(func)

        assert func.calls == 1
        sleeps.assert_not_called()

    def test_does_not_retry_other_errors(self, sleeps):
        func = _Flaky(ValueError("boom"))
        with pytest.raises(ValueError, match="boom"):
            RetrySettings().call(func)

        assert func.calls == 1

    def test_custom_status_codes(self, sleeps):
        func = _Flaky(_http_error(502))
        settings = RetrySettings(retry_status_codes=[502], retry_jitter=0)
        assert settings.call(func) == "ok"
        assert func.calls == 2

    def test_honors_retry_after_header(self, sleeps):
        func = _Flaky(_http_error(429, {"Retry-After": "7"}))
        settings = RetrySettings(min_retry_delay=100, retry_jitter=0)
        settings.call(func)
        assert _delays(sleeps) == [7.0]

    def test_retry_after_capped_by_max_delay(self, sleeps):
        func = _Flaky(_http_error(503, {"Retry-After": "600"}))
        settings = RetrySettings(max_retry_delay=2_000, retry_jitter=0)
        settings.call(func)
        assert _delays(sleeps) == [2.0]

    def test_exhaustion(self, sleeps):
        func = _Flaky(*[_http_error(429) for _ in range(10)])
        settings = RetrySettings(max_retries=3, retry_jitter=0)
        with pytest.raises(RateLimitRetryError, match="still failed after 3 retries"):
            settings.call(func, description="Request 'eth_call'")

        # The first attempt and then 3 retries.
        assert func.calls == 4
        assert len(_delays(sleeps)) == 3

    def test_exhaustion_error_is_provider_error(self, sleeps):
        # Backwards compatible with what `request_with_retry` used to raise.
        func = _Flaky(*[_http_error(429) for _ in range(10)])
        with pytest.raises(ProviderError):
            RetrySettings(max_retries=1).call(func)

    def test_zero_retries_disables_retrying(self, sleeps):
        func = _Flaky(_http_error(429))
        with pytest.raises(RateLimitRetryError):
            RetrySettings(max_retries=0).call(func)

        assert func.calls == 1
        sleeps.assert_not_called()

    def test_custom_is_rate_limit(self, sleeps):
        func = _Flaky(ValueError("slow down"))
        settings = RetrySettings(retry_jitter=0)
        assert settings.call(func, is_rate_limit=lambda e: "slow down" in str(e)) == "ok"


class TestRequestWithRetry:
    def test_legacy_signature(self, sleeps):
        func = _Flaky(_http_error(429), _http_error(429))
        result = request_with_retry(
            func,
            min_retry_delay=10,
            retry_backoff_factor=3,
            max_retry_delay=1_000,
            max_retries=5,
            retry_jitter=0,
            is_rate_limit=None,
        )
        assert result == "ok"
        assert _delays(sleeps) == [0.01, 0.03]

    def test_legacy_is_rate_limit(self, sleeps):
        func = _Flaky(ValueError("rate"))
        assert request_with_retry(func, retry_jitter=0, is_rate_limit=lambda e: True) == "ok"

    def test_retries_503_by_default(self, sleeps):
        func = _Flaky(_http_error(503))
        assert request_with_retry(func) == "ok"

    def test_retry_status_codes_override(self, sleeps):
        func = _Flaky(_http_error(503))
        with pytest.raises(requests.HTTPError):
            request_with_retry(func, retry_status_codes=[429])

    def test_settings_replace_individual_values(self, sleeps):
        func = _Flaky(_http_error(429), _http_error(429))
        settings = RetrySettings(max_retries=1, retry_jitter=0)
        with pytest.raises(RateLimitRetryError):
            request_with_retry(func, max_retries=99, settings=settings)

        assert func.calls == 2


class TestParseRetryAfter:
    def test_seconds(self):
        assert parse_retry_after({"Retry-After": "3"}) == 3.0
        assert parse_retry_after({"retry-after": " 1.5 "}) == 1.5

    def test_http_date(self):
        when = datetime.now(timezone.utc) + timedelta(seconds=30)
        actual = parse_retry_after({"Retry-After": format_datetime(when, usegmt=True)})
        assert actual is not None
        assert 25 <= actual <= 30

    def test_http_date_in_past(self):
        when = datetime.now(timezone.utc) - timedelta(seconds=30)
        assert parse_retry_after({"Retry-After": format_datetime(when, usegmt=True)}) == 0.0

    @pytest.mark.parametrize("headers", (None, {}, {"Other": "1"}, {"Retry-After": "soon"}))
    def test_missing_or_invalid(self, headers):
        assert parse_retry_after(headers) is None


class TestGetErrorResponseInfo:
    def test_requests_http_error(self):
        assert get_error_response_info(_http_error(503, {"Retry-After": "1"}))[0] == 503

    def test_no_response(self):
        assert get_error_response_info(requests.HTTPError("nope")) == (None, None)
        assert get_error_response_info(ValueError("nope")) == (None, None)

    def test_websockets_invalid_status(self):
        # Shape of `websockets.exceptions.InvalidStatus`.
        class Response:
            status_code = 429
            headers: ClassVar = {"Retry-After": "2"}

        class InvalidStatus(Exception):
            response = Response()

        assert get_error_response_info(InvalidStatus()) == (429, {"Retry-After": "2"})

    def test_websocket_client_bad_status(self):
        # Shape of `websocket.WebSocketBadStatusException`.
        class WebSocketBadStatusException(Exception):
            status_code = 503
            resp_headers: ClassVar = {"Retry-After": "2"}

        assert get_error_response_info(WebSocketBadStatusException()) == (
            503,
            {"Retry-After": "2"},
        )

    def test_websocket_handshake_retried(self, sleeps):
        class WebSocketBadStatusException(Exception):
            status_code = 429
            resp_headers: ClassVar = {"Retry-After": "2"}

        func = _Flaky(WebSocketBadStatusException())
        settings = RetrySettings(min_retry_delay=100, retry_jitter=0)
        assert settings.call(func, description="Websocket handshake") == "ok"
        assert _delays(sleeps) == [2.0]
