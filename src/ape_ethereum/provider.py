import json
import os
import re
import sys
import time
from abc import ABC
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from functools import cached_property, wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import ijson  # type: ignore
import requests
from eth_pydantic_types import HexBytes
from eth_typing import HexStr
from eth_utils import add_0x_prefix, is_0x_prefixed, is_hex, to_hex
from evmchains import PUBLIC_CHAIN_META, get_random_rpc
from pydantic import Field, PrivateAttr, ValidationError
from pydantic.dataclasses import dataclass
from requests import HTTPError
from web3 import HTTPProvider, IPCProvider, Web3
from web3 import __version__ as web3_version
from web3.exceptions import ContractLogicError as Web3ContractLogicError
from web3.exceptions import (
    MethodUnavailable,
    TimeExhausted,
    TransactionNotFound,
)

from ape.types.private_mempool import Bundle, SimulationReport

try:
    from web3.exceptions import Web3RPCError  # type: ignore
except ImportError:
    Web3RPCError = ValueError  # type: ignore

try:
    from web3.providers import LegacyWebSocketProvider  # type: ignore
except ImportError:
    # web3.py v8 removed it; its `WebSocketProvider` is async-only.
    LegacyWebSocketProvider = None  # type: ignore

from web3.gas_strategies.rpc import rpc_gas_price_strategy
from web3.middleware import ExtraDataToPOAMiddleware
from web3.middleware.validation import MAX_EXTRADATA_LENGTH
from web3.providers import AutoProvider
from web3.providers.auto import load_provider_from_environment
from web3.types import FeeHistory, RPCEndpoint, TxParams

from ape.api.address import Address
from ape.api.providers import BlockAPI, CallResult, ProviderAPI
from ape.api.transactions import ReceiptAPI, TransactionAPI
from ape.exceptions import (
    _SOURCE_TRACEBACK_ARG,
    _TRACE_ARG,
    ApeException,
    APINotImplementedError,
    BlockNotFoundError,
    ConfigError,
    ContractLogicError,
    ContractNotFoundError,
    OutOfGasError,
    ProviderError,
    ProviderNotConnectedError,
    SignatureError,
    TransactionError,
    TransactionNotFoundError,
    VirtualMachineError,
)
from ape.logging import logger, sanitize_url
from ape.types.events import ContractLog, LogFilter
from ape.types.gas import AutoGasLimit
from ape.types.trace import SourceTraceback
from ape.utils.basemodel import ManagerAccessMixin
from ape.utils.misc import DEFAULT_MAX_RETRIES_TX, gas_estimation_error_message, to_int
from ape.utils.rpc import RetrySettings, request_with_retry
from ape_ethereum._print import CONSOLE_ADDRESS, console_contract
from ape_ethereum.retry import (
    RAW_TRANSACTION_METHOD,
    RetryingHTTPProvider,
    count_http_sends,
    is_already_known_error,
    raw_transaction_hash,
)
from ape_ethereum.trace import CallTrace, TraceApproach, TransactionTrace
from ape_ethereum.transactions import AccessList, AccessListTransaction, TransactionStatusEnum
from ape_ethereum.utils import get_contract_logic_error

WEB3_PROVIDER_URI_ENV_VAR_NAME = "WEB3_PROVIDER_URI"

if TYPE_CHECKING:
    from ethpm_types import EventABI
    from web3.types import RPCError

    from ape.api.trace import TraceAPI
    from ape.types.address import AddressType
    from ape.types.vm import BlockID, ContractCode


DEFAULT_PORT = 8545
DEFAULT_HOSTNAME = "localhost"
DEFAULT_HTTP_URI = f"http://{DEFAULT_HOSTNAME}:{DEFAULT_PORT}"
DEFAULT_SETTINGS = {"uri": DEFAULT_HTTP_URI}
# RPCs whose error responses can describe a contract revert.
REVERTING_RPCS = ("eth_call", "eth_estimateGas")


def _sanitize_web3_url(msg: str) -> str:
    """Sanitize RPC URI from given log string"""

    # `auto` used by some providers to figure it out automatically
    if "URI: " not in msg or "URI: auto" in msg:
        return msg

    parts = msg.split("URI: ")
    prefix = parts[0].strip()
    rest = parts[1].split(" ")

    # * To remove the `,` from the url http://127.0.0.1:8545,
    if "," in rest[0]:
        rest[0] = rest[0].rstrip(",")
    sanitized_url = sanitize_url(rest[0])
    return f"{prefix} URI: {sanitized_url} {' '.join(rest[1:])}"


def _post_send_transaction(tx: TransactionAPI, receipt: ReceiptAPI):
    """Execute post-transaction ops"""

    # TODO: Optional configuration?
    if tx.receiver and Address(tx.receiver).is_contract:
        # Look for and print any contract logging
        try:
            receipt.show_debug_logs()
        except TransactionNotFound:
            # Receipt never published. Likely failed.
            pass
        except Exception as err:  # noqa: BLE001
            # Avoid letting debug logs causes program crashes.
            logger.debug(f"Unable to show debug logs: {err}")

    logger.info(f"Confirmed {receipt.txn_hash} (total fees paid = {receipt.total_fees_paid})")


class Web3Provider(ProviderAPI, ABC):
    """
    A base provider mixin class that uses the
    `web3.py <https://web3py.readthedocs.io/en/stable/>`__ python package.
    """

    _web3: Web3 | None = None
    _retry_settings: RetrySettings | None = None
    _client_version: str | None = None
    _revert_errors: tuple[type[Exception], ...] = (Web3ContractLogicError,)
    """
    The exceptions a request raises when the call it makes reverts.
    """

    _call_trace_approach: TraceApproach | None = None
    """
    Is ``None`` until known.
    NOTE: This gets set in `ape_ethereum.trace.Trace`.
    """

    _supports_debug_trace_call: bool | None = None

    _transaction_trace_cache: dict[str, TransactionTrace] = PrivateAttr(default_factory=dict)

    def __new__(cls, *args, **kwargs):
        # Post-connection ops
        def post_connect_hook(connect):
            @wraps(connect)
            def connect_wrapper(self):
                connect(self)
                self._post_connect()

            return connect_wrapper

        # Patching the provider to call a post send_transaction() hook
        def post_tx_hook(send_tx):
            if getattr(send_tx, "_is_post_tx_wrapped", False):
                return send_tx

            @wraps(send_tx)
            def send_tx_wrapper(self, txn: TransactionAPI) -> ReceiptAPI:
                receipt = send_tx(self, txn)
                _post_send_transaction(txn, receipt)
                return receipt

            send_tx_wrapper._is_post_tx_wrapped = True  # type: ignore
            return send_tx_wrapper

        send_tx_wrapper = post_tx_hook(cls.send_transaction)
        connect_wrapper = post_connect_hook(cls.connect)
        cls.send_transaction = send_tx_wrapper  # type: ignore[method-assign]
        cls.connect = connect_wrapper  # type: ignore[method-assign]
        return super().__new__(cls)  # pydantic v2 doesn't want args

    def __init__(self, *args, **kwargs):
        logger.create_logger("web3.RequestManager", handlers=(_sanitize_web3_url,))
        logger.create_logger("web3.providers.HTTPProvider", handlers=(_sanitize_web3_url,))
        super().__init__(*args, **kwargs)

    @property
    def web3(self) -> Web3:
        """
        Access to the ``web3`` object as if you did ``Web3(HTTPProvider(uri))``.
        """

        if web3 := self._web3:
            return web3

        raise ProviderNotConnectedError()

    @property
    def retry_settings(self) -> RetrySettings:
        """
        Retry settings for rate-limited (HTTP 429) or unavailable (HTTP 503) requests.

        Taken from the plugin config's ``get_retry_settings()`` if defined, else its
        ``retry`` field, else the defaults.
        """
        if (cached := self._retry_settings) is None:
            cached = self._load_retry_settings()
            self._retry_settings = cached

        return cached

    def _load_retry_settings(self) -> RetrySettings:
        try:
            settings = self.settings
        except Exception:  # noqa: BLE001
            # Provider has no config (or none that can be loaded).
            return RetrySettings()

        # Plugins whose defaults depend on other config (such as a plan preset)
        # can compute the settings themselves.
        if callable(get_settings := getattr(settings, "get_retry_settings", None)):
            value = get_settings()
            if isinstance(value, RetrySettings):
                return value

            try:
                return RetrySettings.model_validate(value)
            except ValidationError as err:
                raise ConfigError(
                    f"Invalid retry settings for provider '{self.name}': {err}"
                ) from err

        value = getattr(settings, "retry", None)
        if value is None:
            return RetrySettings()

        elif isinstance(value, RetrySettings):
            return value

        try:
            return RetrySettings.model_validate(value)
        except ValidationError as err:
            raise ConfigError(
                f"Invalid 'retry' settings for provider '{self.name}': {err}"
            ) from err

    @property
    def _network_config(self) -> dict:
        config: dict = self.settings.get(self.network.ecosystem.name, None)
        if config is None:
            return {}

        return (config or {}).get(self.network.name) or {}

    def _get_configured_rpc(self, key: str, validator: Callable[[str], bool]) -> str | None:
        # key = "uri", "http_uri", "ws_uri", or "ipc_path"
        settings = self.settings  # Includes self.provider_settings and top-level config.
        result = None
        rpc: str
        if rpc := settings.get(key):
            result = f"{rpc}"

        else:
            # See if it was configured for the network directly.
            config = self._network_config
            if rpc := config.get(key):
                result = f"{rpc}"

        if result:
            if validator(result):
                return result
            else:
                raise ConfigError(f"Invalid {key}: {result}")

        # Not configured by the user.
        return None

    @property
    def _configured_http_uri(self) -> str | None:
        return self._get_configured_rpc("http_uri", _is_http_url)

    @property
    def _configured_ws_uri(self) -> str | None:
        return self._get_configured_rpc("ws_uri", _is_ws_url)

    @property
    def _configured_ipc_path(self) -> str | None:
        return self._get_configured_rpc("ipc_path", _is_ipc_path)

    @property
    def _configured_uri(self) -> str | None:
        for key in ("uri", "url", "ipc_path", "http_uri", "ws_uri"):
            if rpc := self._get_configured_rpc(key, _is_uri):
                return rpc

        return None

    @property
    def _configured_rpc(self) -> str | None:
        """
        First of URI, HTTP_URI, WS_URI, IPC_PATH
        found in the provider_settings or config.
        """

        # NOTE: Even though this only returns 1 value,
        #   each configured URI is passed in to web3 and
        #   will be used as each specific types of data
        #   is requested.
        if rpc := self._configured_uri:
            # The user specifically configured "uri:"
            return rpc

        elif rpc := self._configured_http_uri:
            # Use their configured HTTP URI.
            return rpc

        elif rpc := self._configured_ws_uri:
            # Use their configured WS URI.
            return rpc

        elif rpc := self._configured_ipc_path:
            return rpc

        return None

    def _get_connected_rpc(self, validator: Callable[[str], bool]) -> str | None:
        """
        The connected HTTP URI. If using providers
        like `ape-node`, configure your URI and that will
        be returned here instead.
        """
        if (
            (web3 := self._web3)
            and (endpoint_uri := getattr(web3.provider, "endpoint_uri", None))
            and isinstance(endpoint_uri, str)
            and validator(endpoint_uri)
        ):
            return endpoint_uri

        return None

    @property
    def _connected_http_uri(self) -> str | None:
        return self._get_connected_rpc(_is_http_url)

    @property
    def _connected_ws_uri(self) -> str | None:
        return self._get_connected_rpc(_is_ws_url)

    @property
    def _connected_ipc_path(self) -> str | None:
        return self._get_connected_rpc(_is_ipc_path)

    @property
    def _connected_uri(self) -> str | None:
        return self._get_connected_rpc(_is_uri)

    @property
    def uri(self) -> str:
        if rpc := self._connected_uri:
            # The already connected RPC URI.
            return rpc

        elif rpc := self._configured_rpc:
            # Any configured rpc from settings/config.
            return rpc

        elif rpc := self._default_http_uri:
            # Default localhost RPC or random chain from `evmchains`
            # (depending on network).
            return rpc

        # NOTE: Don't use default IPC path here. IPC must be
        #   configured if it is the only RPC.

        raise ProviderError(
            f"Missing URI for network '{self.network.name}' on '{self.network.ecosystem.name}'."
        )

    @property
    def network_choice(self) -> str:
        if uri := self._configured_uri:
            # Ensure anything using the same choice uses the same RPC.
            if self.network.name == "custom":
                # Network was not really specified. Just use URI.
                return uri

            # User is using a value like `ethereum:mainnet:<uri>` or
            # configured the URI in their Ape config.
            return f"{self.network.choice}:{uri}"

        return super().network_choice

    @property
    def http_uri(self) -> str | None:
        if (rpc := self._connected_http_uri) or (rpc := self._configured_http_uri):
            return rpc

        elif (rpc := self._configured_uri) and _is_http_url(rpc):
            # "uri" found in config/settings and is WS.
            return rpc

        return self._default_http_uri

    @property
    def _default_http_uri(self) -> str | None:
        if self.network.is_dev:
            # Nothing is configured and we are running geth --dev.
            # Use a default localhost value.
            return DEFAULT_HTTP_URI

        elif env_var := os.getenv(WEB3_PROVIDER_URI_ENV_VAR_NAME):
            # Default Web3 environment variable support that works with web3 out-the-box.
            # Eliminates need for random RPCs and allows usage of this feature. **MUST BE**
            # for the same chain the user is trying to connect to, which requires a bit of a hack.
            # NOTE: We should be able to assume NOT dev here which means chain IDs are hardcoded.
            tmp_w3 = Web3(HTTPProvider(endpoint_uri=env_var))
            if self.network.chain_id == tmp_w3.eth.chain_id:
                return env_var

            # NOTE: We **must** remove the environment variable here or else Ape won't work.
            os.environ.pop(WEB3_PROVIDER_URI_ENV_VAR_NAME, None)
            # Next, drop down and try to use a random RPc from evmchains.

        if rpc := self._get_random_rpc():
            # This works when the network is in `evmchains`.
            return rpc

        return None

    @property
    def ws_uri(self) -> str | None:
        if rpc := self._connected_ws_uri:
            return rpc

        elif rpc := self._configured_ws_uri:
            # "ws_uri" found in config/settings
            return rpc

        elif (rpc := self._configured_uri) and _is_ws_url(rpc):
            # "uri" found in config/settings and is WS.
            return rpc

        return None

    @property
    def ipc_path(self) -> Path | None:
        if rpc := self._configured_ipc_path:
            # "ipc_path" found in config/settings
            return Path(rpc)

        elif (rpc := self._configured_uri) and _is_ipc_path(rpc):
            # "uri" found in config/settings and is IPC.
            return Path(rpc)

        return None

    def _get_random_rpc(self) -> str | None:
        if self.network.is_dev:
            return None

        ecosystem = self.network.ecosystem.name
        network = self.network.name

        # Use public RPC if available
        try:
            rpc = get_random_rpc(ecosystem, network)
        except KeyError:
            return None

        def rpc_available(rpc_uri: str) -> bool:
            try:
                return Web3(HTTPProvider(rpc_uri)).is_connected()

            except Exception:  # noqa: BLE001
                return False

        retries = 10
        while retries > 0:
            if rpc_available(rpc):
                return rpc

            rpc = get_random_rpc(ecosystem, network)
            logger.warning(f"RPC at '{rpc}' not available, retrying {retries} more times")
            retries -= 1

        return None

    @property
    def client_version(self) -> str:
        if not self._web3:
            return ""

        # NOTE: Gets reset to `None` on `connect()` and `disconnect()`.
        if self._client_version is None:
            self._client_version = self.web3.client_version

        return self._client_version

    @property
    def base_fee(self) -> int:
        try:
            fee_history = self._get_fee_history()
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                f"Failed using `eth_feeHistory` for network '{self.network_choice}'. Error: {exc}"
            )
            return self._get_last_base_fee()

        base_fees = fee_history.get("baseFeePerGas") or []
        if base_fees:
            latest_fee = base_fees[-1]
            if latest_fee is not None:
                return to_int(latest_fee)

        # Fallback for non-EIP-1559 chains or missing data
        logger.debug("Insufficient or missing baseFeePerGas. Using fallback base fee.")
        return self._get_last_base_fee()

    @property
    def call_trace_approach(self) -> TraceApproach | None:
        """
        The default tracing approach to use when building up a call-tree.
        By default, Ape attempts to use the faster approach. Meaning, if
        geth-call-tracer or parity are available, Ape will use one of those
        instead of building a call-trace entirely from struct-logs.
        """
        if approach := self._call_trace_approach:
            return approach

        return self.settings.get("call_trace_approach")

    def _get_fee_history(self, block_id: "BlockID" = "latest") -> FeeHistory:
        try:
            return self.web3.eth.fee_history(1, block_id, reward_percentiles=[])  # type: ignore
        except (MethodUnavailable, AttributeError) as err:
            raise APINotImplementedError(str(err)) from err

    def _get_last_base_fee(self) -> int:
        base_fee = self._get_latest_block_rpc().get("baseFeePerGas", None)
        if base_fee is not None:
            return to_int(base_fee)

        raise APINotImplementedError("No base fee found in block.")

    @property
    def is_connected(self) -> bool:
        if self._web3 is None:
            return False

        return self._web3.is_connected()

    @property
    def max_gas(self) -> int:
        return int(self._get_latest_block_rpc()["gasLimit"], 16)

    @cached_property
    def supports_tracing(self) -> bool:
        try:
            # NOTE: Txn hash is purposely not a real hash.
            self.make_request("debug_traceTransaction", ["__CHECK_IF_SUPPORTS_TRACING__"])
        except NotImplementedError:
            return False

        except Exception:  # noqa: BLE001
            # We know tracing works because we didn't get a NotImplementedError.
            return True

        return True

    def update_settings(self, new_settings: dict):
        self.disconnect()
        self.provider_settings.update(new_settings)
        self.connect()

    def estimate_gas_cost(self, txn: TransactionAPI, block_id: "BlockID | None" = None) -> int:
        # NOTE: Using JSON mode since used as request data.
        txn_dict = txn.model_dump(by_alias=True, mode="json")

        # Force the use of hex values to support a wider range of nodes.
        if isinstance(txn_dict.get("type"), int):
            txn_dict["type"] = to_hex(txn_dict["type"])

        # NOTE: "auto" means to enter this method, so remove it from dict
        if "gas" in txn_dict and (
            txn_dict["gas"] == "auto" or isinstance(txn_dict["gas"], AutoGasLimit)
        ):
            txn_dict.pop("gas")
            # Also pop these, they are overridden by "auto"
            txn_dict.pop("maxFeePerGas", None)
            txn_dict.pop("maxPriorityFeePerGas", None)

        txn_params = cast(TxParams, txn_dict)
        try:
            return self.web3.eth.estimate_gas(txn_params, block_identifier=block_id)
        except (ValueError, Web3ContractLogicError, Web3RPCError) as err:
            # NOTE: Try to use debug_traceCall to obtain a trace.
            #  And the RPC can be very picky with inputs.
            tx_to_trace: dict = {}
            for key, val in txn_params.items():
                if isinstance(val, int):
                    tx_to_trace[key] = hex(val)
                else:
                    tx_to_trace[key] = val

            tx_error = self.get_virtual_machine_error(
                err,
                txn=txn,
                trace=lambda: CallTrace(tx=txn),
                set_ape_traceback=False,
            )

            # If this is the cause of a would-be revert,
            # raise ContractLogicError so that we can confirm tx-reverts.
            if isinstance(tx_error, ContractLogicError):
                raise tx_error from err

            message = gas_estimation_error_message(tx_error)
            raise TransactionError(
                message,
                base_err=tx_error,
                txn=txn,
                source_traceback=lambda: tx_error.source_traceback,
                set_ape_traceback=True,
            ) from err

    @cached_property
    def chain_id(self) -> int:
        default_chain_id = None
        if not self.network.is_adhoc and self.network.is_custom:
            # If using a configured, custom network, the chain ID is hardcoded.
            default_chain_id = self.network.chain_id

        elif not self.network.is_dev and not self.network.is_adhoc:
            # If using a configured public network, the chain ID is hardcoded.
            default_chain_id = self.network.chain_id

        try:
            if hasattr(self.web3, "eth"):
                return self._get_chain_id()

        except ProviderNotConnectedError:
            if default_chain_id is not None:
                return default_chain_id

            raise  # Original error

        except ValueError as err:
            # Possible syncing error.
            raise ProviderError(
                err.args[0].get("message")
                if all((hasattr(err, "args"), err.args, isinstance(err.args[0], dict)))
                else "Error getting chain ID."
            )

        if default_chain_id is not None:
            return default_chain_id

        raise ProviderNotConnectedError()

    @property
    def gas_price(self) -> int:
        price = self.web3.eth.generate_gas_price() or 0
        return to_int(price)

    @property
    def priority_fee(self) -> int:
        try:
            return self.web3.eth.max_priority_fee
        except MethodUnavailable as err:
            # The user likely should be using a more-catered plugin.
            raise APINotImplementedError(
                "eth_maxPriorityFeePerGas not supported in this RPC. Please specify manually."
            ) from err

    def _get_chain_id(self) -> int:
        result = self.make_request("eth_chainId", [])
        return result if isinstance(result, int) else int(result, 16)

    def get_block(self, block_id: "BlockID") -> BlockAPI:
        if isinstance(block_id, str) and block_id.isnumeric():
            block_id = int(block_id)

        try:
            block_data = dict(self.web3.eth.get_block(block_id))
        except Exception as err:
            raise BlockNotFoundError(block_id, reason=str(err)) from err

        return self.network.ecosystem.decode_block(block_data)

    def _get_latest_block(self) -> BlockAPI:
        # perf: By-pass as much as possible since this is a common action.
        data = self._get_latest_block_rpc()
        return self.network.ecosystem.decode_block(data)

    def _get_latest_block_rpc(self) -> dict:
        return self.make_request("eth_getBlockByNumber", ["latest", False])

    def get_nonce(self, address: "AddressType", block_id: "BlockID | None" = None) -> int:
        return self.web3.eth.get_transaction_count(address, block_identifier=block_id)

    def get_balance(self, address: "AddressType", block_id: "BlockID | None" = None) -> int:
        return self.web3.eth.get_balance(address, block_identifier=block_id)

    def get_code(self, address: "AddressType", block_id: "BlockID | None" = None) -> "ContractCode":
        return self.web3.eth.get_code(address, block_identifier=block_id)

    def get_storage(
        self, address: "AddressType", slot: int, block_id: "BlockID | None" = None
    ) -> HexBytes:
        try:
            return HexBytes(self.web3.eth.get_storage_at(address, slot, block_identifier=block_id))
        except ValueError as err:
            if "RPC Endpoint has not been implemented" in str(err):
                raise APINotImplementedError(str(err)) from err

            raise  # Raise original error

    def get_transaction_trace(self, transaction_hash: str, **kwargs) -> "TraceAPI":
        if transaction_hash in self._transaction_trace_cache:
            return self._transaction_trace_cache[transaction_hash]

        if "call_trace_approach" not in kwargs:
            kwargs["call_trace_approach"] = self.call_trace_approach

        trace = TransactionTrace(transaction_hash=transaction_hash, **kwargs)
        self._transaction_trace_cache[transaction_hash] = trace
        return trace

    def send_call(
        self,
        txn: TransactionAPI,
        block_id: "BlockID | None" = None,
        state: dict | None = None,
        **kwargs: Any,
    ) -> HexBytes:
        if block_id is not None:
            kwargs["block_identifier"] = block_id

        if state is not None:
            kwargs["state_override"] = state

        raise_on_revert = kwargs.get("raise_on_revert", txn.raise_on_revert)
        skip_trace = kwargs.pop("skip_trace", False)
        arguments = self._prepare_call(txn, **kwargs)
        if skip_trace:
            return self._eth_call(
                arguments, raise_on_revert=txn.raise_on_revert, skip_trace=skip_trace
            )

        show_gas = kwargs.pop("show_gas_report", False)
        show_trace = kwargs.pop("show_trace", False)

        if self._test_runner is not None:
            track_gas = self._test_runner.gas_tracker.enabled
            track_coverage = self._test_runner.coverage_tracker.enabled
        else:
            track_gas = False
            track_coverage = False

        needs_trace = track_gas or track_coverage or show_gas or show_trace
        if not needs_trace:
            return self._eth_call(arguments, raise_on_revert=raise_on_revert, skip_trace=skip_trace)

        # The user is requesting information related to a call's trace,
        # such as gas usage data.

        # When looking at gas, we cannot use token symbols in enrichment.
        # Else, the table is difficult to understand.
        use_symbol_for_tokens = track_gas or show_gas

        trace = CallTrace(
            tx=arguments[0],
            arguments=arguments[1:],
            use_symbol_for_tokens=use_symbol_for_tokens,
            supports_debug_trace_call=self._supports_debug_trace_call,
        )

        if track_gas and self._test_runner is not None and txn.receiver:
            self._test_runner.gas_tracker.append_gas(trace, txn.receiver)

        if (
            track_coverage
            and self._test_runner is not None
            and txn.receiver
            and (contract_type := self.chain_manager.contracts.get(txn.receiver))
            and (contract_src := self.local_project._create_contract_source(contract_type))
        ):
            method_id = HexBytes(txn.data)
            selector = (
                contract_type.methods[method_id].selector
                if method_id in contract_type.methods
                else None
            )
            source_traceback = SourceTraceback.create(contract_src, trace, method_id)
            self._test_runner.coverage_tracker.cover(
                source_traceback, function=selector, contract=contract_type.name
            )

        if show_gas:
            trace.show_gas_report()

        if show_trace:
            trace.show()

        return HexBytes(trace.return_value)

    def _eth_call(
        self, arguments: list, raise_on_revert: bool = True, skip_trace: bool = False
    ) -> HexBytes:
        # Force the usage of hex-type to support a wider-range of nodes.
        txn_dict = copy(arguments[0])
        if isinstance(txn_dict.get("type"), int):
            txn_dict["type"] = to_hex(txn_dict["type"])

        # Remove unnecessary values to support a wider-range of nodes.
        txn_dict.pop("chainId", None)

        arguments[0] = txn_dict
        try:
            result = self._make_request_with_retry("eth_call", arguments)
        except Exception as err:
            contract_address = arguments[0].get("to")
            _lazy_call_trace = _LazyCallTrace(arguments)

            if not skip_trace and (address := contract_address):
                try:
                    contract_type = self.chain_manager.contracts.get(address)
                except RecursionError:
                    # Occurs when already in the middle of fetching this contract.
                    pass
                else:
                    _lazy_call_trace.contract_type = contract_type

            vm_err = self.get_virtual_machine_error(
                err,
                trace=lambda: None if skip_trace else _lazy_call_trace.trace,
                contract_address=contract_address,
                source_traceback=lambda: None if skip_trace else _lazy_call_trace.source_traceback,
                set_ape_traceback=raise_on_revert and not skip_trace,
            )
            if raise_on_revert:
                raise vm_err.with_ape_traceback() from err

            else:
                # Return the failed call result.
                logger.error(vm_err)
                return (
                    CallResult.from_revert(vm_err)
                    if isinstance(vm_err, ContractLogicError)
                    else "0x"
                )

        if "error" in result:
            raise ProviderError(result["error"]["message"])

        return HexBytes(result)

    def _prepare_call(self, txn: dict | TransactionAPI, **kwargs) -> list:
        # NOTE: Using mode="json" because used in request data.
        txn_dict = (
            txn.model_dump(by_alias=True, mode="json") if isinstance(txn, TransactionAPI) else txn
        )
        fields_to_convert = ("data", "chainId", "value")
        for field in fields_to_convert:
            value = txn_dict.get(field)
            if value is not None and not isinstance(value, str):
                txn_dict[field] = to_hex(value)

        # Remove unneeded properties
        txn_dict.pop("gas", None)
        txn_dict.pop("gasLimit", None)
        txn_dict.pop("maxFeePerGas", None)
        txn_dict.pop("maxPriorityFeePerGas", None)
        txn_dict.pop("signature", None)

        # NOTE: Block ID is required so if given None, default to `"latest"`.
        block_identifier = kwargs.pop("block_identifier", kwargs.pop("block_id", None)) or "latest"
        if isinstance(block_identifier, int):
            block_identifier = to_hex(primitive=block_identifier)

        arguments = [txn_dict, block_identifier]
        if "state_override" in kwargs:
            arguments.append(kwargs["state_override"])

        return arguments

    def get_receipt(
        self,
        txn_hash: str,
        required_confirmations: int = 0,
        timeout: int | None = None,
        **kwargs,
    ) -> ReceiptAPI:
        if required_confirmations < 0:
            raise TransactionError("Required confirmations cannot be negative.")

        timeout = (
            timeout if timeout is not None else self.provider.network.transaction_acceptance_timeout
        )
        hex_hash = HexBytes(txn_hash)

        txn: dict = {}
        if transaction := kwargs.get("transaction"):
            # perf: If called `send_transaction()`, we should already have the data!
            txn = (
                transaction
                if isinstance(transaction, dict)
                else transaction.model_dump(by_alias=True, mode="json")
            )

        private = kwargs.get("private")

        try:
            receipt_data = dict(
                self.web3.eth.wait_for_transaction_receipt(hex_hash, timeout=timeout)
            )
        except TimeExhausted as err:
            # Since private transactions can take longer,
            #  return a partial receipt instead of throwing a TimeExhausted error.
            if private:
                # Return with a partial receipt
                data = {
                    "block_number": -1,
                    "required_confirmations": required_confirmations,
                    "txn_hash": txn_hash,
                    "status": TransactionStatusEnum.NO_ERROR,
                    **txn,
                }
                receipt = self._create_receipt(**data)
                return receipt
            msg_str = str(err)
            if f"HexBytes('{txn_hash}')" in msg_str:
                msg_str = msg_str.replace(f"HexBytes('{txn_hash}')", f"'{txn_hash}'")

            raise TransactionNotFoundError(
                transaction_hash=txn_hash, error_message=msg_str
            ) from err

        ecosystem_config = self.network.ecosystem_config
        network_config: dict = ecosystem_config.get(self.network.name, {})
        max_retries = network_config.get("max_get_transaction_retries", DEFAULT_MAX_RETRIES_TX)

        if transaction:
            if "effectiveGasPrice" in receipt_data:
                receipt_data["gasPrice"] = receipt_data["effectiveGasPrice"]

        else:
            for attempt in range(max_retries):
                try:
                    txn = dict(self.web3.eth.get_transaction(HexStr(txn_hash)))
                    break

                except TransactionNotFound:
                    if attempt < max_retries - 1:
                        # Not the last attempt. Wait and then retry.
                        time.sleep(0.5)
                        continue

                    else:
                        # It was the last attempt - raise the exception as-is.
                        raise

        data = {"required_confirmations": required_confirmations, **txn, **receipt_data}
        receipt = self._create_receipt(**data)
        return receipt.await_confirmations()

    def _create_receipt(self, **kwargs) -> ReceiptAPI:
        data = {"provider": self, **kwargs}
        return self.network.ecosystem.decode_receipt(data)

    def get_transactions_by_block(self, block_id: "BlockID") -> Iterator[TransactionAPI]:
        if isinstance(block_id, str):
            block_id = HexStr(block_id)

            if block_id.isnumeric():
                block_id = add_0x_prefix(block_id)

        block = cast(dict, self.web3.eth.get_block(block_id, full_transactions=True))
        for transaction in block.get("transactions", []):
            yield self.network.ecosystem.create_transaction(**transaction)

    def get_transactions_by_account_nonce(
        self,
        account: "AddressType",
        start_nonce: int = 0,
        stop_nonce: int = -1,
    ) -> Iterator[ReceiptAPI]:
        if start_nonce > stop_nonce:
            raise ValueError("Starting nonce cannot be greater than stop nonce for search")

        if not self.network.is_local and (stop_nonce - start_nonce) > 2:
            # NOTE: RPC usage might be acceptable to find 1 or 2 transactions reasonably quickly
            logger.warning(
                "Performing this action is likely to be very slow and may "
                f"use {20 * (stop_nonce - start_nonce)} or more RPC calls. "
                "Consider installing an alternative data query provider plugin."
            )

        yield from self._find_txn_by_account_and_nonce(
            account,
            start_nonce,
            stop_nonce,
            0,  # first block
            self.chain_manager.blocks.head.number or 0,  # last block (or 0 if genesis-only chain)
        )

    def _find_txn_by_account_and_nonce(
        self,
        account: "AddressType",
        start_nonce: int,
        stop_nonce: int,
        start_block: int,
        stop_block: int,
    ) -> Iterator[ReceiptAPI]:
        # binary search between `start_block` and `stop_block` to yield txns from account,
        # ordered from `start_nonce` to `stop_nonce`

        if start_block == stop_block:
            # Honed in on one block where there's a delta in nonce, so must be the right block
            for txn in self.get_transactions_by_block(stop_block):
                assert isinstance(txn.nonce, int)  # NOTE: just satisfying mypy here
                if txn.sender == account and start_nonce <= txn.nonce <= stop_nonce:
                    yield self.get_receipt(to_hex(txn.txn_hash))

            # Nothing else to search for

        else:
            # Break up into smaller chunks
            # NOTE: biased to `stop_block`
            block_number = start_block + (stop_block - start_block) // 2 + 1
            txn_count_prev_to_block = self.web3.eth.get_transaction_count(account, block_number - 1)

            if start_nonce < txn_count_prev_to_block:
                yield from self._find_txn_by_account_and_nonce(
                    account,
                    start_nonce,
                    min(txn_count_prev_to_block - 1, stop_nonce),  # NOTE: In case >1 txn in block
                    start_block,
                    block_number - 1,
                )

            if txn_count_prev_to_block <= stop_nonce:
                yield from self._find_txn_by_account_and_nonce(
                    account,
                    max(start_nonce, txn_count_prev_to_block),  # NOTE: In case >1 txn in block
                    stop_nonce,
                    block_number,
                    stop_block,
                )

    def poll_blocks(
        self,
        stop_block: int | None = None,
        required_confirmations: int | None = None,
        new_block_timeout: int | None = None,
    ) -> Iterator[BlockAPI]:
        # Wait half the time as the block time
        # to get data faster.
        block_time = self.network.block_time
        wait_time = block_time / 2

        # The timeout occurs when there is no chain activity
        # after a certain time.
        timeout = (
            (10.0 if self.network.is_dev else 50 * block_time)
            if new_block_timeout is None
            else new_block_timeout
        )

        # Only yield confirmed blocks.
        if required_confirmations is None:
            required_confirmations = self.network.required_confirmations

        @dataclass
        class YieldAction:
            hash: bytes
            number: int
            time: float

        # Pretend we _did_ yield the last confirmed item, for logic's sake.
        fake_last_block = self.get_block(self.web3.eth.block_number - required_confirmations)
        last_num = fake_last_block.number or 0
        last_hash = fake_last_block.hash or HexBytes(0)
        last: YieldAction = YieldAction(number=last_num, hash=last_hash, time=time.time())

        # A helper method for various points of ensuring we didn't receive a timeout.
        def assert_chain_activity():
            time_waiting = time.time() - last.time
            if time_waiting > timeout:
                raise ProviderError("Timed out waiting for next block.")

        # Begin the daemon.
        while True:
            # The next block we want is simply 1 after the last.
            next_block = last.number + 1
            head = self._get_latest_block()
            try:
                if head.number is None or head.hash is None:
                    raise ProviderError("Head block has no number or hash.")

                # Use an "adjusted" head, based on the required confirmations.
                adjusted_head = self.get_block(head.number - required_confirmations)
                if adjusted_head.number is None or adjusted_head.hash is None:
                    raise ProviderError("Adjusted head block has no number or hash.")

            except Exception:  # noqa: BLE001
                # TODO: I did encounter this sometimes in a re-org, needs better handling
                # and maybe bubbling up the block number/hash exceptions above.
                assert_chain_activity()
                continue

            if adjusted_head.number == last.number and adjusted_head.hash == last.hash:
                # The chain has not moved! Verify we have activity.
                assert_chain_activity()
                time.sleep(wait_time)
                continue

            elif adjusted_head.number < last.number or (
                adjusted_head.number == last.number and adjusted_head.hash != last.hash
            ):
                # Re-org detected! Error and catch up the chain.
                logger.error(
                    "Chain has reorganized since returning the last block. "
                    "Try adjusting the required network confirmations."
                )
                # Catch up the chain by setting the "next" to this tiny head.
                next_block = adjusted_head.number

                last.time = time.time()
                # NOTE: Drop down to code outside switch-of-ifs

            elif adjusted_head.number < next_block:
                # Wait for the next block.
                # But first, let's make sure the chain is still active.
                assert_chain_activity()
                time.sleep(wait_time)
                continue

            # NOTE: Should only get here if yielding blocks!
            #  Either because it is finally time or because a re-org allows us.
            for block_idx in range(next_block, adjusted_head.number + 1):
                block = self.get_block(block_idx)
                if block.number is None or block.hash is None:
                    raise ProviderError("Block has no number or hash.")

                # Set the last action, used for checking timeouts and re-orgs.
                last = YieldAction(number=block.number, hash=block.hash, time=time.time())

                yield block

                # This is the point at which the daemon will end,
                # provided the user passes in a `stop_block` arg.
                if stop_block is not None and block.number >= stop_block:
                    return

    def poll_logs(
        self,
        stop_block: int | None = None,
        address: "list[AddressType] | AddressType | None" = None,
        topics: list[str | list[str]] | None = None,
        required_confirmations: int | None = None,
        new_block_timeout: int | None = None,
        events: list["EventABI"] | None = None,
    ) -> Iterator[ContractLog]:
        events = events or []
        if required_confirmations is None:
            required_confirmations = self.network.required_confirmations

        if stop_block is not None and stop_block <= (self._get_latest_block().number or 0):
            raise ValueError("'stop' argument must be in the future.")

        for block in self.poll_blocks(stop_block, required_confirmations, new_block_timeout):
            if block.number is None:
                raise ValueError("Block number cannot be None")

            log_params: dict[str, Any] = {
                "start_block": block.number,
                "stop_block": block.number,
                "events": events,
            }
            if address is not None:
                log_params["addresses"] = address if isinstance(address, list) else [address]
            if topics is not None:
                log_params["topic_filter"] = topics

            log_filter = LogFilter(**log_params)
            yield from self.get_contract_logs(log_filter)

    def block_ranges(self, start: int = 0, stop: int | None = None, page: int | None = None):
        if stop is None:
            stop = self.chain_manager.blocks.height
        if page is None:
            page = self.block_page_size

        for start_block in range(start, stop + 1, page):
            stop_block = min(stop, start_block + page - 1)
            yield start_block, stop_block

    def get_contract_logs(self, log_filter: LogFilter) -> Iterator[ContractLog]:
        height = self.chain_manager.blocks.height
        start_block = log_filter.start_block
        stop_block_arg = log_filter.stop_block if log_filter.stop_block is not None else height
        stop_block = min(stop_block_arg, height)
        block_ranges = self.block_ranges(start_block, stop_block, self.block_page_size)

        def fetch_log_page(block_range):
            start, stop = block_range
            update = {"start_block": start, "stop_block": stop}
            page_filter = log_filter.model_copy(update=update)

            # NOTE: Using JSON mode since used as request data.
            filter_params = page_filter.model_dump(mode="json")
            logs = self.make_request("eth_getLogs", [filter_params])
            return self.network.ecosystem.decode_logs(logs, *log_filter.events)

        with ThreadPoolExecutor(self.concurrency) as pool:
            for page in pool.map(fetch_log_page, block_ranges):
                yield from page

    def prepare_transaction(self, txn: TransactionAPI) -> TransactionAPI:
        # NOTE: Use "expected value" for Chain ID, so if it doesn't match actual, we raise
        txn.chain_id = self.network.chain_id

        from ape_ethereum.transactions import StaticFeeTransaction, TransactionType

        txn_type = TransactionType(txn.type)
        if (
            txn_type in (TransactionType.STATIC, TransactionType.ACCESS_LIST)
            and isinstance(txn, StaticFeeTransaction)
            and txn.gas_price is None
        ):
            txn.gas_price = self.gas_price
        elif txn_type in (
            TransactionType.DYNAMIC,
            TransactionType.SHARED_BLOB,
            TransactionType.SET_CODE,
        ):
            if txn.max_priority_fee is None:
                txn.max_priority_fee = self.priority_fee

            if txn.max_fee is None:
                multiplier = self.network.base_fee_multiplier
                txn.max_fee = int(self.base_fee * multiplier + txn.max_priority_fee)

            # else: Assume user specified the correct amount or txn will fail and waste gas

        if (
            txn_type is TransactionType.ACCESS_LIST
            and isinstance(txn, AccessListTransaction)
            and not txn.access_list
        ):
            try:
                txn.access_list = self.create_access_list(txn)
            except APINotImplementedError:
                pass

        gas_limit = self.network.gas_limit if txn.gas_limit is None else txn.gas_limit
        if gas_limit in (None, "auto") or isinstance(gas_limit, AutoGasLimit):
            multiplier = (
                gas_limit.multiplier
                if isinstance(gas_limit, AutoGasLimit)
                else self.network.auto_gas_multiplier
            )
            if multiplier != 1.0:
                gas = min(int(self.estimate_gas_cost(txn) * multiplier), self.max_gas)
            else:
                gas = self.estimate_gas_cost(txn)

            txn.gas_limit = gas

        elif gas_limit == "max":
            txn.gas_limit = self.max_gas

        elif gas_limit is not None and isinstance(gas_limit, int):
            txn.gas_limit = gas_limit

        if txn.required_confirmations is None:
            txn.required_confirmations = self.network.required_confirmations
        elif not isinstance(txn.required_confirmations, int) or txn.required_confirmations < 0:
            raise TransactionError("'required_confirmations' must be a positive integer.")

        return txn

    def send_transaction(self, txn: TransactionAPI) -> ReceiptAPI:
        vm_err = None
        txn_data = None
        raise_on_revert = txn.raise_on_revert

        try:
            txn_hash = self._send_transaction(txn)
        except (Web3RPCError, Web3ContractLogicError) as err:
            vm_err = self.get_virtual_machine_error(
                err, txn=txn, set_ape_traceback=txn.raise_on_revert
            )
            if raise_on_revert:
                raise vm_err from err
            else:
                txn_hash = to_hex(txn.txn_hash)

        required_confirmations = (
            txn.required_confirmations
            if txn.required_confirmations is not None
            else self.network.required_confirmations
        )
        txn_data = txn_data or txn.model_dump(by_alias=True, mode="json")

        # Signature is excluded from the model fields, so we have to include it manually.
        txn_data["signature"] = txn.signature

        manual_mining = not getattr(self, "auto_mine", True)
        if vm_err or manual_mining:
            receipt = self._create_receipt(
                block_number=-1,  # Not in a block.
                error=vm_err,
                required_confirmations=required_confirmations,
                status=TransactionStatusEnum.FAILING if vm_err else TransactionStatusEnum.NO_ERROR,
                txn_hash=txn_hash,
                **txn_data,
            )
        else:
            receipt = self.get_receipt(
                txn_hash,
                required_confirmations=required_confirmations,
                transaction=txn_data,
            )

        # NOTE: Ensure to cache even the failed receipts.
        # NOTE: Caching must happen before error enrichment.
        self.chain_manager.history.append(receipt)

        if receipt.failed:
            # For some reason, some nodes have issues with integer-types.
            if isinstance(txn_data.get("type"), int):
                txn_data["type"] = to_hex(txn_data["type"])

            # NOTE: For some reason, some providers have issues with
            #   `nonce`, it's not needed anyway.
            txn_data.pop("nonce", None)

            # Signature causes issues when making call (instead of tx)
            txn_data.pop("signature", None)

            # NOTE: Using JSON mode since used as request data.
            txn_params = cast(TxParams, txn_data)

            # Replay txn to get revert reason
            try:
                self.web3.eth.call(txn_params)
            except Exception as err:
                vm_err = self.get_virtual_machine_error(
                    err, txn=txn, set_ape_traceback=raise_on_revert
                )
                receipt.error = vm_err
                if raise_on_revert:
                    raise vm_err from err

            if raise_on_revert:
                # If we get here, for some reason the tx-replay did not produce
                # a VM error.
                receipt.raise_for_status()

        if receipt.error:
            logger.error(receipt.error)

        return receipt

    def _send_transaction(self, txn: TransactionAPI) -> str:
        txn_hash = None
        if txn.sender is not None and txn.signature is None:
            # Missing signature, user likely trying to use an unlocked account.
            attempt_send = True
            if (
                self.network.is_dev
                and txn.sender not in self.account_manager.test_accounts._impersonated_accounts
            ):
                try:
                    self.account_manager.test_accounts.impersonate_account(txn.sender)
                except NotImplementedError:
                    # Unable to impersonate. Try sending as raw-tx.
                    attempt_send = False

            if attempt_send:
                # For some reason, some nodes have issues with integer-types.
                txn_data = {
                    k: to_hex(v) if isinstance(v, int) else v
                    for k, v in txn.model_dump(by_alias=True, mode="json").items()
                }
                tx_params = cast(TxParams, txn_data)
                txn_hash = to_hex(self.web3.eth.send_transaction(tx_params))
            # else: attempt raw tx

        if txn_hash is None:
            txn_hash = to_hex(self.web3.eth.send_raw_transaction(txn.serialize_transaction()))

        return txn_hash

    def _post_connect(self):
        # Register the console contract for trace enrichment
        self.chain_manager.contracts.cache_contract_type(
            CONSOLE_ADDRESS,
            console_contract,
            ecosystem_key=self.network.ecosystem.name,
            network_key=self.network.name,
        )

    def make_request(self, rpc: str, parameters: Iterable | None = None) -> Any:
        try:
            return self._make_request_with_retry(rpc, parameters)
        except self._revert_errors as err:
            address = _get_call_address(parameters)
            raise self.get_virtual_machine_error(err, contract_address=address) from err

    def _make_request_with_retry(self, rpc: str, parameters: Iterable | None = None) -> Any:
        # NOTE: Rate-limits that the web3 HTTP provider already retried surface as
        #   a `RateLimitRetryError`, which is not retried again here.
        if rpc != RAW_TRANSACTION_METHOD:
            return request_with_retry(
                lambda: self._make_request(rpc, parameters=parameters),
                settings=self.retry_settings,
            )

        params = list(parameters or [])
        sends = 0

        def make_request() -> Any:
            nonlocal sends
            sends += 1
            # Also count re-sends made by web3.py's own HTTP retry within one attempt.
            with count_http_sends(self.web3.provider) as http_sends:
                try:
                    return self._make_request(rpc, parameters=params)
                except ProviderError as err:
                    # An earlier attempt may have reached the node, so a retried raw send
                    # that fails with "already known" counts as success.
                    retried = sends > 1 or http_sends.count > 1
                    if retried and params and is_already_known_error(err):
                        return raw_transaction_hash(params[0])

                    raise

        return request_with_retry(make_request, settings=self.retry_settings)

    def _make_request(self, rpc: str, parameters: Iterable | None = None) -> Any:
        parameters = parameters or []
        try:
            result = self.web3.provider.make_request(RPCEndpoint(rpc), parameters)
        except HTTPError as err:
            if "method not allowed" in str(err).lower():
                raise APINotImplementedError(
                    f"RPC method '{rpc}' is not implemented by this node instance."
                )

            elif err.response is not None and (
                err.response.status_code in self.retry_settings.retry_status_codes
            ):
                raise  # Raise as-is so rate-limit handling picks it up.

            elif json_data := err.response.json():
                message = json_data.get("error", json_data).get("message", json_data)
                raise ProviderError(message) from err

            raise ProviderError(str(err)) from err

        if "error" in result:
            error = result["error"]
            message = (
                error["message"] if isinstance(error, dict) and "message" in error else str(error)
            )

            if (
                "does not exist/is not available" in str(message)
                or re.match(r"[m|M]ethod .*?not found", message)
                or message.startswith("Unknown RPC Endpoint")
                or "RPC Endpoint has not been implemented" in message
                or message == "unimplemented"
            ):
                raise APINotImplementedError(
                    f"RPC method '{rpc}' is not implemented by this node instance."
                )

            if rpc in REVERTING_RPCS and (revert_error := get_contract_logic_error(error)):
                raise revert_error

            raise ProviderError(message)

        elif "result" in result:
            return result.get("result", {})

        return result

    def stream_request(self, method: str, params: Iterable, iter_path: str = "result.item"):
        if not (uri := self.http_uri):
            raise ProviderError("This provider has no HTTP URI and is unable to stream requests.")

        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        results = ijson.sendable_list()
        coroutine = ijson.items_coro(results, iter_path)
        resp = requests.post(uri, json=payload, stream=True)
        resp.raise_for_status()

        for chunk in resp.iter_content(chunk_size=2**17):
            coroutine.send(chunk)
            yield from results
            del results[:]

    def create_access_list(
        self, transaction: TransactionAPI, block_id: "BlockID | None" = None
    ) -> list[AccessList]:
        """
        Get the access list for a transaction use ``eth_createAccessList``.

        Args:
            transaction (:class:`~ape.api.transactions.TransactionAPI`): The
              transaction to check.
            block_id (:class:`~ape.types.BlockID`): Optionally specify a block
              ID. Defaults to using the latest block.

        Returns:
            list[:class:`~ape_ethereum.transactions.AccessList`]
        """
        # NOTE: Using JSON mode since used in request data.
        tx_dict = transaction.model_dump(by_alias=True, mode="json", exclude={"chain_id"})
        tx_dict_converted = {}
        for key, val in tx_dict.items():
            if isinstance(val, int):
                # This RPC requires hex-str values.
                if val > 0:
                    tx_dict_converted[key] = to_hex(val)
                # else: 0-values cause problems.

            else:
                tx_dict_converted[key] = val

        if not tx_dict_converted.get("to") and tx_dict.get("data") in (None, "0x"):
            # Contract creation with no data, can skip.
            return []

        arguments: list = [tx_dict_converted]
        if block_id is not None:
            arguments.append(block_id)

        result = self.make_request("eth_createAccessList", arguments)
        return [AccessList.model_validate(x) for x in result.get("accessList", [])]

    def get_virtual_machine_error(self, exception: Exception, **kwargs) -> VirtualMachineError:
        txn = kwargs.get("txn")
        if isinstance(exception, Web3ContractLogicError):
            # This happens from `assert` or `require` statements.
            return self._handle_execution_reverted(exception, **kwargs)

        if not len(exception.args):
            return VirtualMachineError(base_err=exception, **kwargs)

        err_data = exception.args[0] if (hasattr(exception, "args") and exception.args) else None
        if not isinstance(err_data, dict):
            # Maybe it is a JSON-str.
            # NOTE: For some reason, it comes back with single quotes though.
            try:
                parsed = json.loads(str(err_data or "").replace("'", '"'))
            except Exception:  # noqa: BLE001
                parsed = None

            if not isinstance(parsed, dict):
                if isinstance(err_data, str) and "execution reverted" in err_data:
                    return self._handle_execution_reverted(exception, **kwargs)
                return VirtualMachineError(base_err=exception, **kwargs)

            err_data = parsed

        if not (err_msg := err_data.get("message")):
            return VirtualMachineError(base_err=exception, **kwargs)

        elif isinstance(err_msg, str) and is_0x_prefixed(err_msg) and is_hex(err_msg):
            # Some nodes return the revert data as the error message.
            return self._handle_execution_reverted(err_msg, **kwargs)

        rpc_data = err_data.get("data")
        err_msg_str = str(err_msg)
        err_msg_low = err_msg_str.lower()
        has_revert_data = (
            isinstance(rpc_data, str)
            and len(rpc_data) >= 10
            and is_0x_prefixed(rpc_data)
            and is_hex(rpc_data)
        )
        is_non_revert_vm = any(
            k in err_msg_low
            for k in (
                "out of gas",
                "intrinsic gas too low",
                "nonce too low",
                "insufficient funds",
                "gas required exceeds",
            )
        )
        if (
            err_data.get("code") == 3
            or "execution reverted" in err_msg_low
            or (has_revert_data and not is_non_revert_vm)
        ) and (revert_err := get_contract_logic_error(cast("RPCError", err_data))):
            return self._handle_execution_reverted(revert_err, **kwargs)

        if txn is not None and "nonce too low" in str(err_msg):
            txn = cast(TransactionAPI, txn)
            new_err_msg = f"Nonce '{txn.nonce}' is too low"
            return VirtualMachineError(
                new_err_msg, base_err=exception, code=err_data.get("code"), **kwargs
            )

        elif "out of gas" in str(err_msg) or "intrinsic gas too low" in str(err_msg):
            return OutOfGasError(code=err_data.get("code"), base_err=exception, **kwargs)

        return VirtualMachineError(str(err_msg), code=(err_data or {}).get("code"), **kwargs)

    def _handle_execution_reverted(
        self,
        exception: Exception | str,
        txn: TransactionAPI | None = None,
        trace: _TRACE_ARG = None,
        contract_address: "AddressType | None" = None,
        source_traceback: _SOURCE_TRACEBACK_ARG = None,
        set_ape_traceback: bool | None = None,
    ) -> ContractLogicError:
        if hasattr(exception, "args") and len(exception.args) == 2:
            first_arg = exception.args[0]
            message = (
                first_arg.replace("execution reverted: ", "")
                if isinstance(first_arg, str)
                else str(first_arg)
            )
            data = exception.args[1]
        else:
            message = str(exception).split(":")[-1].strip()
            data = None

        params: dict = {
            "trace": trace,
            "contract_address": contract_address,
            "source_traceback": source_traceback,
        }
        if set_ape_traceback is not None:
            params["set_ape_traceback"] = set_ape_traceback

        no_reason = message == "execution reverted"

        if isinstance(exception, Web3ContractLogicError) and no_reason:
            # Check for custom exception data and use that as the message instead.
            # This allows compiler exception enrichment to function.
            if (
                isinstance(data, str)
                and data != "no data"
                and is_hex(data)
                and len(hex_data := add_0x_prefix(HexStr(data))) > 2
            ):
                message = hex_data
                no_reason = False

            elif trace is None and txn is not None:
                try:
                    txn_hash = to_hex(txn.txn_hash)
                except SignatureError:
                    txn_hash = None

                if txn_hash is not None:
                    try:
                        candidate_trace = self.provider.get_transaction_trace(txn_hash)
                        if revert_message := candidate_trace.revert_message:
                            message = revert_message
                            no_reason = False
                        trace = candidate_trace
                    except (ApeException, TransactionNotFound, Web3RPCError, ValueError):
                        trace = None

            elif trace is not None:
                if callable(trace):
                    trace = params["trace"] = trace()
                if trace is not None and (revert_message := trace.revert_message):
                    message = revert_message
                    no_reason = False

        result = (
            ContractLogicError(txn=txn, **params)
            if no_reason
            else ContractLogicError(
                base_err=exception if isinstance(exception, Exception) else None,
                revert_message=message,
                txn=txn,
                **params,
            )
        )
        enriched = self.compiler_manager.enrich_error(result)

        # Show call trace if possible.
        if trace := _get_trace_from_revert_kwargs(trace=trace, txn=enriched):
            trace.show()

        return enriched


# Abstracted for unit-testing.
def _get_trace_from_revert_kwargs(**kwargs) -> "TraceAPI | None":
    trace = kwargs.get("trace")
    txn = kwargs.get("txn")

    if trace and callable(trace):
        trace = trace()

    if not trace and (txn := txn):
        if isinstance(txn, TransactionAPI):
            if txn.receipt:
                return txn.receipt.trace

            # Calls it from the provider.
            return txn.trace

        elif isinstance(txn, ReceiptAPI):
            return txn.trace

    return trace


class EthereumNodeProvider(Web3Provider, ABC):
    # optimal values for geth
    block_page_size: int = 5000
    concurrency: int = 16

    name: str = "node"

    # NOTE: Appends user-agent to base User-Agent string.
    request_header: dict = Field(
        default_factory=lambda: {"User-Agent": f"EthereumNodeProvider/web3.py/{web3_version}"}
    )

    @property
    def connection_str(self) -> str:
        return self.uri or f"{self.ipc_path}"

    @property
    def connection_id(self) -> str | None:
        return f"{self.network_choice}:{self.uri}"

    @property
    def _clean_uri(self) -> str:
        uri = f"{self.uri}"
        return sanitize_url(uri) if _is_http_url(uri) or _is_ws_url(uri) else uri

    @property
    def data_dir(self) -> Path:
        if self.settings.data_dir:
            return self.settings.data_dir.expanduser()

        return _get_default_data_dir()

    @property
    def ipc_path(self) -> Path | None:
        if path := super().ipc_path:
            return path

        # Default (used by geth-process).
        return self.data_dir / "geth.ipc"

    @cached_property
    def has_poa_history(self) -> bool:
        """
        ``True`` if detected any PoA history. If the chain was _ever_ PoA, the special
        middleware is needed for web3.py. Provider plugins use this property when
        creating Web3 instances.
        """
        findings = False
        for option in ("earliest", "latest"):
            # NOTE: Use a raw request so web3.py's block result formatters (which raise
            #   a generic ValueError on >32-byte extraData, e.g. Besu QBFT/IBFT2 RLP
            #   extraData or Clique seals) don't hide the PoA data from us.
            try:
                response = self.web3.provider.make_request(
                    "eth_getBlockByNumber",  # type: ignore[arg-type]
                    [option, False],
                )
            except Exception:  # noqa: BLE001, S112
                # Some chains are "light" and we may not be able to detect
                # if it needs PoA middleware.
                continue

            block = (response or {}).get("result") or {}
            if "proofOfAuthorityData" in block:
                findings = True
                break

            extra_data = block.get("extraData") or "0x"
            try:
                extra_data_size = len(HexBytes(extra_data))
            except Exception:  # noqa: BLE001, S112
                continue

            if extra_data_size > MAX_EXTRADATA_LENGTH:
                findings = True
                break

        return findings

    @cached_property
    def _ots_api_level(self) -> int | None:
        # NOTE: Returns None when OTS namespace is not enabled.
        try:
            result = self.make_request("ots_getApiLevel")
        except (NotImplementedError, ApeException, ValueError):
            return None

        if isinstance(result, int):
            return result

        elif isinstance(result, str) and result.isnumeric():
            return int(result)

        return None

    def _set_web3(self):
        # Clear cached version when connecting to another URI.
        self._client_version = None
        self._retry_settings = None
        headers = self.network_manager.get_request_headers(
            self.network.ecosystem.name, self.network.name, self.name
        )
        self._web3 = _create_web3(
            http_uri=self.http_uri,
            ipc_path=self.ipc_path,
            ws_uri=self.ws_uri,
            request_kwargs={"headers": headers},
            retry_settings=self.retry_settings,
        )

    def _complete_connect(self):
        client_version = self.client_version.lower()
        if "geth" in client_version:
            self._log_connection("Geth")
        elif "reth" in client_version:
            self._log_connection("Reth")
        elif "erigon" in client_version:
            self._log_connection("Erigon")
            self.concurrency = 8
            self.block_page_size = 40_000
        elif "nethermind" in client_version:
            self._log_connection("Nethermind")
            self.concurrency = 32
            self.block_page_size = 50_000
        else:
            client_name = client_version.partition("/")[0]
            logger.info(f"Connecting to a '{client_name}' node.")

        if not self.network.is_dev:
            self.web3.eth.set_gas_price_strategy(rpc_gas_price_strategy)

        if (
            self.network.inject_poa_middleware or self.has_poa_history
        ) and ExtraDataToPOAMiddleware not in self.web3.middleware_onion:
            self.web3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

        chain_id = self.chain_id
        self.network.verify_chain_id(chain_id)

        # Correct network name, if using custom-URL approach.
        if self.network.name == "custom":
            for ecosystem_name, network in PUBLIC_CHAIN_META.items():
                for network_name, meta in network.items():
                    if "chainId" not in meta or meta["chainId"] != chain_id:
                        continue

                    # Network found.
                    self.network.name = network_name
                    self.network.ecosystem.name = ecosystem_name
                    break

    def disconnect(self):
        self._call_trace_approach = None
        self._web3 = None
        self._retry_settings = None
        self._client_version = None

    def _log_connection(self, client_name: str):
        msg = f"Connecting to existing {client_name.strip()} node at"

        suffix = (
            self.ipc_path.as_posix().replace(Path.home().as_posix(), "$HOME")
            if self.ipc_path is not None and self.ipc_path.exists()
            else self._clean_uri
        )
        logger.info(f"{msg} {suffix}.")

    def ots_get_contract_creator(self, address: "AddressType") -> dict | None:
        if self._ots_api_level is None:
            return None

        result = self.make_request("ots_getContractCreator", [address])
        if result is None:
            # NOTE: Skip the explorer part of the error message via `has_explorer=True`.
            raise ContractNotFoundError(address, True, self.network_choice)

        return result

    def _get_contract_creation_receipt(self, address: "AddressType") -> ReceiptAPI | None:
        if result := self.ots_get_contract_creator(address):
            tx_hash = result["hash"]
            return self.get_receipt(tx_hash)

        return None

    def connect(self):
        self._set_web3()
        if not self.is_connected:
            uri = self._clean_uri
            message = f"No (supported) node found on '{uri}'."
            raise ProviderError(message)

        self._complete_connect()

    def simulate_transaction_bundle(
        self, bundle: Bundle, sim_overrides: dict | None = None
    ) -> SimulationReport:
        """
        Submit a bundle and get the simulation result.

        Args:
            bundle (:class:`~ape.types.private_mempool.Bundle`) A bundle of transactions to send to the matchmaker.
            sim_overrides (dict | None) Optional fields to override simulation state.

        Returns:
            :class:`~ape.types.private_mempool.SimulationReport`
        """
        bundle_request = {"bundle": bundle.model_dump(), "simOverrides": sim_overrides or {}}
        result = self.provider.make_request("mev_simBundle", bundle_request)
        return SimulationReport.model_validate(result)


def _raise_sync_ws_unsupported():
    # TODO: Remove once `ProviderAPI` can support async WebSocketProvider in v0.9
    raise ProviderError(
        "Connecting over websockets requires `web3<8`, as web3.py v8 removed the "
        "synchronous websocket provider. Use an HTTP or IPC endpoint instead."
    )


def _create_web3(
    http_uri: str | None = None,
    ipc_path: Path | None = None,
    ws_uri: str | None = None,
    request_kwargs: dict | None = None,
    retry_settings: RetrySettings | None = None,
):
    # NOTE: This list is ordered by try-attempt.
    # Try ENV, then IPC, and then HTTP last.
    providers: list = [load_provider_from_environment]
    if ipc := ipc_path:
        providers.append(lambda: IPCProvider(ipc_path=ipc))
    if http := http_uri:
        request_kwargs = request_kwargs or {}
        if "timeout" not in request_kwargs:
            request_kwargs["timeout"] = 30 * 60

        providers.append(
            lambda: RetryingHTTPProvider(
                endpoint_uri=http, request_kwargs=request_kwargs, retry_settings=retry_settings
            )
        )
    if ws := ws_uri:
        if LegacyWebSocketProvider is None:
            # No sync websocket provider on web3.py v8: rather than hand the sync
            # AutoProvider an async one (every call returns a coroutine), fail clearly
            # if and when the websocket URI is the only endpoint left to try.
            providers.append(_raise_sync_ws_unsupported)
        else:
            # Must be sync: AutoProvider calls is_connected() and make_request()
            # without awaiting.
            providers.append(lambda: LegacyWebSocketProvider(endpoint_uri=ws))

    provider = AutoProvider(potential_providers=providers)

    return Web3(provider, middleware=[])


def _get_default_data_dir() -> Path:
    # Modified from web3.py package to always return IPC even when none exist.
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Ethereum"

    elif sys.platform.startswith("linux") or sys.platform.startswith("freebsd"):
        return Path.home() / "ethereum"

    elif sys.platform == "win32":
        return Path(os.path.join("\\\\", ".", "pipe"))

    else:
        raise ValueError(
            f"Unsupported platform '{sys.platform}'.  Only darwin/linux/win32/"
            "freebsd are supported.  You must specify the data_dir."
        )


def _is_uri(val: str) -> bool:
    return _is_http_url(val) or _is_ws_url(val) or _is_ipc_path(val)


def _is_http_url(val: str) -> bool:
    return val.startswith(("https://", "http://"))


def _is_ws_url(val: str) -> bool:
    return val.startswith(("wss://", "ws://"))


def _is_ipc_path(val: str | Path) -> bool:
    return f"{val}".endswith(".ipc")


class _LazyCallTrace(ManagerAccessMixin):
    def __init__(self, eth_call_args: list):
        self._arguments = eth_call_args

        self.contract_type = None

    @cached_property
    def trace(self) -> CallTrace:
        return CallTrace(
            tx=self._arguments[0], arguments=self._arguments[1:], use_tokens_for_symbols=True
        )

    @cached_property
    def source_traceback(self) -> SourceTraceback | None:
        ct = self.contract_type
        if ct is None:
            return None

        method_id = self._arguments[0].get("data", "")[:10] or None
        if ct and method_id and (contract_src := self.local_project._create_contract_source(ct)):
            return SourceTraceback.create(contract_src, self.trace, method_id)

        return None


def _get_call_address(parameters: Iterable | None) -> "AddressType | None":
    call = next(iter(parameters or []), None)
    return call.get("to") if isinstance(call, dict) else None
