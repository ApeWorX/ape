import difflib
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Collection, Iterable
from functools import cached_property
from inspect import getframeinfo, stack
from pathlib import Path
from types import CodeType, TracebackType
from typing import TYPE_CHECKING, Any, Optional, TypeAlias, Union

import click
from rich import print as rich_print

from ape.logging import LogLevel, logger

if TYPE_CHECKING:
    from eth_typing import HexStr
    from ethpm_types.abi import ConstructorABI, ErrorABI, MethodABI
    from ethpm_types.contract_type import ContractType

    from ape.api.networks import NetworkAPI
    from ape.api.providers import SubprocessProvider
    from ape.api.trace import TraceAPI
    from ape.api.transactions import ReceiptAPI, TransactionAPI
    from ape.managers.project import ProjectManager
    from ape.types.address import AddressType
    from ape.types.trace import SourceTraceback
    from ape.types.vm import BlockID, SnapshotID


# NOTE: These are used in type annotations throughout this module and are also imported
# by `ape_ethereum.provider`. Keep them available at runtime while avoiding import cycles
# by using forward references.
FailedTxn: TypeAlias = Union["TransactionAPI", "ReceiptAPI"]
_TRACE_ARG: TypeAlias = Union["TraceAPI", Callable[[], Optional["TraceAPI"]], None]
_SOURCE_TRACEBACK_ARG: TypeAlias = Union[
    "SourceTraceback",
    Callable[[], Optional["SourceTraceback"]],
    None,
]


class ApeException(Exception):
    """
    An exception raised by ape.
    """


class MissingStructFieldError(ApeException, KeyError):
    """
    Raised when a dict is missing a required field for a struct.
    """

    def __init__(self, fields: list[str]):
        self.fields = fields
        fields_str = ", ".join(f"'{f}'" for f in fields)
        noun = "field" if len(fields) == 1 else "fields"
        super().__init__(f"Struct data missing required {noun} {fields_str}.")


class ApeIndexError(ApeException, IndexError):
    """
    An exception that is also an IndexError.
    Useful for nicely displaying IndexErrors.
    """


class APINotImplementedError(ApeException, NotImplementedError):
    """
    An error raised when an API class does not implement an abstract method.
    """


class AccountsError(ApeException):
    """
    Raised when a problem occurs when using accounts.
    """


class AliasAlreadyInUseError(AccountsError):
    """
    Raised when attempting to add an account using an alias
    that already maps to another account.
    """

    def __init__(self, alias: str):
        self.alias = alias
        super().__init__(f"Account with alias '{alias}' already in use.")


class SignatureError(AccountsError):
    """
    Raised when there are issues with signing.
    """

    def __init__(self, message: str, transaction: "TransactionAPI | None" = None):
        self.transaction = transaction
        super().__init__(message)


class ContractDataError(ApeException):
    """
    Raised when issues occur with local contract.
    **NOTE**: This error has nothing to do with on-chain
    contract logic errors; it is more about ABI-related
    issues and alike.
    """


class MissingDeploymentBytecodeError(ContractDataError):
    """
    Raised when trying to deploy an interface or empty data.
    """

    def __init__(self, contract_type: "ContractType"):
        message = "Cannot deploy: contract"
        if name := contract_type.name:
            message = f"{message} '{name}'"

        message = (
            f"{message} has no deployment-bytecode. Are you attempting to deploy an interface?"
        )
        super().__init__(message)


class ArgumentsLengthError(ContractDataError):
    """
    Raised when calling a contract method with the wrong number of arguments.
    """

    def __init__(
        self,
        arguments_length: int,
        inputs: "MethodABI | ConstructorABI | int | list | None" = None,
        **kwargs,
    ):
        prefix = (
            f"The number of the given arguments ({arguments_length}) "
            f"does not match what is defined in the ABI"
        )
        if inputs is None:
            super().__init__(f"{prefix}.")
            return

        inputs_ls: list[MethodABI | ConstructorABI | int] = (
            inputs if isinstance(inputs, list) else [inputs]
        )
        if not inputs_ls:
            suffix = ""
        elif any(not isinstance(x, int) for x in inputs_ls):
            # Handle ABI arguments
            parts = ""
            for idx, ipt in enumerate(inputs_ls):
                if isinstance(ipt, int):
                    part = f"{ipt}"
                else:
                    # Signature without outputs.
                    input_args = ", ".join(i.signature for i in ipt.inputs)
                    part = f"{getattr(ipt, 'name', '__init__')}({input_args})"

                parts = f"{parts}\n\t{part}"

            suffix = f":\n{parts}"

        else:
            # Was only given integers.
            options = ", ".join([str(x) for x in inputs_ls])
            one_of = "one of " if len(inputs_ls) > 1 else ""
            suffix = f" ({one_of}{options})"

        super().__init__(f"{prefix}{suffix}")


class DecodingError(ContractDataError):
    """
    Raised when issues occur while decoding data from
    a contract call, transaction, or event.
    """

    def __init__(self, message: str | None = None):
        message = message or "Output corrupted."
        super().__init__(message)


class MethodNonPayableError(ContractDataError):
    """
    Raises when sending funds to a non-payable method
    """


class TransactionError(ApeException):
    """
    Raised when issues occur related to transactions.
    """

    DEFAULT_MESSAGE = "Transaction failed."

    def __init__(
        self,
        message: str | None = None,
        base_err: Exception | None = None,
        code: int | None = None,
        txn: FailedTxn | None = None,
        trace: _TRACE_ARG = None,
        contract_address: "AddressType | None" = None,
        source_traceback: _SOURCE_TRACEBACK_ARG = None,
        project: "ProjectManager | None" = None,
        set_ape_traceback: bool = False,  # Overridden in ContractLogicError
    ):
        message = message or (str(base_err) if base_err else self.DEFAULT_MESSAGE)
        self.message = message
        self.base_err = base_err
        self.code = code
        self.txn = txn
        self._trace = trace
        self.contract_address = contract_address
        self._source_traceback = source_traceback
        self._project = project
        ex_message = f"({code}) {message}" if code else message

        # Finalizes expected revert message.
        super().__init__(ex_message)

        self._attempted_source_traceback = False
        if set_ape_traceback:
            self.with_ape_traceback()

    @property
    def address(self) -> "AddressType | None":
        if addr := self.contract_address:
            return addr

        receiver = getattr(self.txn, "receiver", None)
        if receiver in (None, "0x0000000000000000000000000000000000000000") and (
            addr := getattr(self.txn, "contract_address", None)
        ):
            return addr

        return receiver

    @cached_property
    def contract_type(self) -> "ContractType | None":
        if not (address := self.address):
            # Contract address not found.
            return None

        # Lazy import because of exceptions.py root nature.
        from ape.utils.basemodel import ManagerAccessMixin

        try:
            return ManagerAccessMixin.chain_manager.contracts.get(address)
        except (RecursionError, ProviderNotConnectedError):
            return None

    @property
    def trace(self) -> "TraceAPI | None":
        tr = self._trace
        if callable(tr):
            result = tr()
            self._trace = result
            return result

        return tr

    @trace.setter
    def trace(self, value):
        self._trace = value

    @property
    def source_traceback(self) -> "SourceTraceback | None":
        tb = self._source_traceback
        result: SourceTraceback | None
        if not self._attempted_source_traceback and tb is None and self.txn is not None:
            result = _get_ape_traceback_from_tx(self.txn)
            # Prevent re-trying.
            self._attempted_source_traceback = True
        elif callable(tb):
            result = tb()
        else:
            result = tb

        self._source_traceback = result
        return result

    @source_traceback.setter
    def source_traceback(self, value):
        self._source_traceback = value

    def _get_ape_traceback(self) -> TracebackType | None:
        if (src_tb := self.source_traceback) and (
            py_tb := _get_custom_python_traceback(self, src_tb, project=self._project)
        ):
            return py_tb

        return None

    def with_ape_traceback(self):
        return self.with_traceback(self._get_ape_traceback())


class VirtualMachineError(TransactionError):
    """
    Raised when a transaction error occurs in a virtual machine.
    """


class ContractLogicError(VirtualMachineError):
    """
    Raised when there is a contract-defined revert,
    such as from an assert/require statement.
    """

    def __init__(
        self,
        revert_message: str | None = None,
        txn: FailedTxn | None = None,
        trace: _TRACE_ARG = None,
        contract_address: "AddressType | None" = None,
        source_traceback: _SOURCE_TRACEBACK_ARG = None,
        base_err: Exception | None = None,
        project: "ProjectManager | None" = None,
        set_ape_traceback: bool = True,  # Overridden default.
    ):
        self.txn = txn
        self.contract_address = contract_address
        super().__init__(
            base_err=base_err,
            contract_address=contract_address,
            message=revert_message,
            project=project,
            set_ape_traceback=set_ape_traceback,
            source_traceback=source_traceback,
            trace=trace,
            txn=txn,
        )
        if not revert_message and source_traceback is not None and (dev := self.dev_message):
            try:
                # Attempt to use dev message as main exception message.
                self.message = dev
            except Exception:  # noqa: BLE001, S110
                pass

    @property
    def revert_message(self):
        return self.message

    @revert_message.setter
    def revert_message(self, value):
        self.message = value
        if args := self.args:
            self.args = (value, *args[1:])

    @property
    def dev_message(self) -> str | None:
        """
        The dev-string message of the exception.

        Raises:
            ``ValueError``: When unable to get dev message.
        """
        return self.source_traceback.revert_type if self.source_traceback else None

    @classmethod
    def from_error(cls, err: Exception):
        """
        Creates this class from the error message of the given
        error.

        This should be overridden whenever possible to handle
        provider-specific use-cases for raising this error.
        """
        return cls(str(err))


class OutOfGasError(VirtualMachineError):
    """
    Raised when detecting a transaction failed because it ran
    out of gas.
    """

    def __init__(
        self,
        code: int | None = None,
        txn: FailedTxn | None = None,
        base_err: Exception | None = None,
        set_ape_traceback: bool = False,
    ):
        super().__init__(
            "The transaction ran out of gas.",
            code=code,
            txn=txn,
            base_err=base_err,
            set_ape_traceback=set_ape_traceback,
        )


class NetworkError(ApeException):
    """
    Raised when a problem occurs when using blockchain networks.
    """


class EcosystemNotFoundError(NetworkError):
    """
    Raised when the ecosystem with the given name was not found.
    """

    def __init__(self, ecosystem: str, options: Collection[str] | None = None):
        self.ecosystem = ecosystem
        self.options = options
        message = f"No ecosystem named '{ecosystem}'."
        if options:
            close_matches = difflib.get_close_matches(ecosystem, options, cutoff=0.6)
            if close_matches:
                message = f"{message} Did you mean '{', '.join(close_matches)}'?"
            else:
                # No close matches. Show all the options.
                options_str = "\n".join(sorted(options))
                message = f"{message} Options:\n{options_str}"

        super().__init__(message)


class NetworkNotFoundError(NetworkError):
    """
    Raised when the network with the given name was not found.
    """

    def __init__(
        self,
        network: str,
        ecosystem: str | None = None,
        options: Collection[str] | None = None,
    ):
        self.network = network
        options = options or []
        if network in options:
            # Only seen in testing scenarios. Not realistic.
            raise ValueError(
                f"{network} found in options. Should not have gotten `NetworkNotFoundError`."
            )

        if options:
            message = (
                f"No network in '{ecosystem}' named '{network}'."
                if ecosystem
                else f"No network named '{network}'."
            )
            close_matches = difflib.get_close_matches(network, options, cutoff=0.6)
            if close_matches:
                message = f"{message} Did you mean '{', '.join(close_matches)}'?"
            else:
                # No close matches - show all options.
                options_str = "\n".join(sorted(options))
                message = f"{message} Options:\n{options_str}"

        elif ecosystem:
            message = f"'{ecosystem}' has no networks."
        else:
            message = "No networks found."

        super().__init__(message)


class ProviderNotFoundError(NetworkError):
    """
    Raised when the provider with the given name was not found.
    """

    def __init__(
        self,
        provider: str,
        network: str | None = None,
        ecosystem: str | None = None,
        options: Collection[str] | None = None,
    ):
        self.provider = provider
        self.network = network
        self.ecosystem = ecosystem
        message = f"No provider named '{provider}'"
        if network:
            message = f"{message} in network '{network}'"
        if ecosystem:
            message = f"{message} in ecosystem '{ecosystem}'"
        if options:
            close_matches = difflib.get_close_matches(provider, options, cutoff=0.6)
            if close_matches:
                message = f"{message}. Did you mean '{', '.join(close_matches)}'?"
            else:
                # No close matches. Show all provider options.
                options_str = "\n".join(sorted(options))
                message = f"{message}. Options:\n{options_str}"
        else:
            message = f"{message}."

        super().__init__(message)


class CompilerError(ApeException):
    """
    Raised when unable to compile.
    """


class ProjectError(ApeException):
    """
    Raised when problems occur in a project.
    """


class ApeAttributeError(ProjectError, AttributeError):
    """
    Raised when trying to access items via ``.`` access.
    """

    def __init__(self, msg: str, base_err: Exception | None = None):
        self.base_err = base_err
        super().__init__(msg)


class UnknownVersionError(ProjectError):
    """
    Raised when trying to install an unknown version of a package.
    """

    def __init__(self, version: str, name: str):
        super().__init__(f"Unknown version '{version}' for repo '{name}'.")


class ConversionError(ApeException):
    """
    Raised when unable to convert a value.
    """


class ProviderError(ApeException):
    """
    Raised when a problem occurs when using providers.
    """


class BlockNotFoundError(ProviderError):
    """
    Raised when unable to find a block.
    """

    def __init__(self, block_id: "BlockID", reason: str | None = None):
        if isinstance(block_id, bytes):
            block_id_str = block_id.hex()
            if not block_id_str.startswith("0x"):
                block_id_str = f"0x{block_id_str}"
        else:
            block_id_str: HexStr = f"{block_id}"  # type: ignore

        message = (
            "Missing latest block."
            if block_id == "latest"
            else f"Block with ID '{block_id_str}' not found."
        )
        if reason:
            message = f"{message} Reason: {reason}"

        super().__init__(message)


class TransactionNotFoundError(ProviderError):
    """
    Raised when unable to find a transaction.
    """

    def __init__(self, transaction_hash: str | None = None, error_message: str | None = None):
        message = (
            f"Transaction '{transaction_hash}' not found."
            if transaction_hash
            else "Transaction not found"
        )
        suffix = f" Error: {error_message}" if error_message else ""
        super().__init__(f"{message}{suffix}")


class NetworkMismatchError(ProviderError):
    """
    Raised when connecting a provider to the wrong network.
    """

    def __init__(self, chain_id: int, network: "NetworkAPI"):
        message = (
            f"Provider connected to chain ID '{chain_id}', which does not match "
            f"network chain ID '{network.chain_id}'. Are you connected to '{network.name}'?"
        )
        super().__init__(message)


class ProviderNotConnectedError(ProviderError):
    """
    Raised when not connected to a provider.
    """

    def __init__(self):
        super().__init__("Not connected to a network provider.")


class ConfigError(ApeException):
    """
    Raised when a problem occurs from the configuration file.
    """


class ChainError(ApeException):
    """
    Raised when problems occur in the :class:`~ape.managers.chain.ChainManager`.
    """


class ContractNotFoundError(ChainError):
    """
    Raised when a contract is not found at an address.
    """

    # TODO: In 0.9, pass in provider object directly (instead of network choice + name)
    def __init__(self, address: "AddressType", has_explorer: bool, network_choice: str):
        msg = f"Failed to get contract type for address '{address}'."

        # NOTE: Network name is optional to avoid breaking change.
        choice_parts = network_choice.split(":")
        if len(choice_parts) > 1:
            network_name = network_choice.split(":")[1]
        else:
            network_name = network_choice

        if has_explorer:
            msg += " Contract may need verification."
        elif network_name != "local":
            # Only bother mentioning explorer plugins if we are not the local network.
            msg += (
                f" Current network '{network_choice}' has no associated "
                "explorer plugin. Try installing an explorer plugin using "
                f"{click.style(text='ape plugins install etherscan', fg='green')}, "
                "or using a network with explorer support."
            )

        super().__init__(msg)


class ContractNotDeployedError(ContractNotFoundError):
    """
    Raised when calling or transacting a contract method at an address
    with no contract code, such as on a forked network that starts at a
    block before the contract was deployed.
    """

    def __init__(self, address: "AddressType", network_choice: str):
        msg = f"No contract code at address '{address}' on network '{network_choice}'."

        choice_parts = network_choice.split(":")
        network_name = choice_parts[1] if len(choice_parts) > 1 else network_choice
        if network_name.endswith("-fork"):
            msg += (
                " The fork may start at a block before the contract was deployed. "
                "Try forking from a later block."
            )

        # NOTE: Skip `ContractNotFoundError.__init__()`, which describes a
        #   missing contract type rather than missing contract code.
        ChainError.__init__(self, msg)


class UnknownSnapshotError(ChainError):
    """
    Raised when given an unknown snapshot ID.
    """

    def __init__(self, snapshot_id: "SnapshotID"):
        snapshot_id_str: str
        if isinstance(snapshot_id, bytes):
            # Is block hash. Logic borrowed from `eth_utils.humanize_hash()`.
            if len(snapshot_id) <= 5:
                snapshot_id_str = snapshot_id.hex()
            else:
                value_hex = snapshot_id.hex()
                head = value_hex[:4]
                tail_idx = -1 * 4
                tail = value_hex[tail_idx:]
                snapshot_id_str = f"{head}..{tail}"

            snapshot_id_str = (
                f"0x{snapshot_id_str}" if not snapshot_id_str.startswith("0x") else snapshot_id_str
            )

        else:
            snapshot_id_str = f"{snapshot_id}"  # type: ignore

        super().__init__(f"Unknown snapshot ID '{snapshot_id_str}'.")


class QueryEngineError(ApeException):
    """
    Raised when issues occur in a query engine.
    """


class SubprocessError(ApeException):
    """
    An error raised whilst managing a subprocess.
    """


class SubprocessTimeoutError(SubprocessError):
    """
    A context-manager exception that raises if its operations exceed
    the given timeout seconds.

    This implementation was inspired from py-geth.
    """

    def __init__(
        self,
        provider: "SubprocessProvider",
        message: str | None = None,
        seconds: int | None = None,
        exception: Exception | None = None,
        *args,
        **kwargs,
    ):
        self._provider = provider
        self._message = message or "Timed out waiting for process."
        self._seconds = seconds
        self._exception = exception
        self._start_time: float | None = None
        self._is_running: bool | None = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def __str__(self) -> str:
        if self._seconds in [None, ""]:
            return ""

        return self._message

    @property
    def expire_at(self) -> float:
        if self._seconds is None:
            raise ValueError("Timeouts with 'seconds == None' do not have an expiration time.")
        elif self._start_time is None:
            raise ValueError("Timeout has not been started.")

        return self._start_time + self._seconds

    def start(self):
        if self._is_running is not None:
            raise ValueError("Timeout has already been started.")

        self._start_time = time.time()
        self._is_running = True

    def check(self):
        if self._is_running is None:
            raise ValueError("Timeout has not been started.")

        elif self._is_running is False:
            raise ValueError("Timeout has already been cancelled.")

        elif self._seconds is None:
            return

        elif time.time() > self.expire_at:
            self.cancel()
            self._is_running = False

            if isinstance(self._exception, type):
                raise self._exception(str(self))

            elif isinstance(self._exception, Exception):
                raise self._exception

            raise self

    def cancel(self):
        if self._provider:
            self._provider.stop()

        self._is_running = False


class RPCTimeoutError(SubprocessTimeoutError):
    def __init__(
        self,
        provider: "SubprocessProvider",
        seconds: int | None = None,
        exception: Exception | None = None,
        *args,
        **kwargs,
    ):
        error_message = (
            "Timed out waiting for successful RPC connection to "
            f"the '{provider.process_name}' process ({seconds} seconds)."
        )
        kwargs["message"] = error_message
        if seconds:
            kwargs["seconds"] = seconds
        if exception:
            kwargs["exception"] = exception

        super().__init__(provider, *args, **kwargs)


class PluginInstallError(ApeException):
    """
    An error to use when installing a plugin fails.
    """


class PluginVersionError(PluginInstallError):
    """
    An error related to specified plugin version.
    """

    def __init__(self, operation: str, reason: str | None = None, resolution: str | None = None):
        message = f"Unable to {operation} plugin."
        if reason:
            message = f"{message}\nReason: {reason}"
        if resolution:
            message = f"{message}\nTo resolve: {resolution}"

        super().__init__(message)


def handle_ape_exception(err: ApeException, base_paths: Iterable[Path | str]) -> bool:
    """
    Handle a transaction error by showing relevant stack frames,
    including custom contract frames added to the exception.
    This method must be called within an ``except`` block or with
    an exception on the exc-stack.

    Args:
        err (:class:`~ape.exceptions.TransactionError`): The transaction error
          being handled.
        base_paths (Iterable[Path | str] | None): Optionally include additional
          source-path prefixes to use when finding relevant frames.

    Returns:
        bool: ``True`` if outputted something.
    """
    home_str = str(Path.home())
    if not (relevant_frames := _get_relevant_frames(base_paths)):
        return False

    formatted_tb = [x.replace(home_str, "$HOME") for x in relevant_frames]
    rich_print(f"\n{''.join(formatted_tb)}")

    # Prevent double logging of a traceback by using `show_traceback=False`.
    logger.error(Abort.from_ape_exception(err, show_traceback=False))
    return True


def _get_relevant_frames(base_paths: Iterable[Path | str]):
    # Abstracted for testing easement.
    tb = traceback.extract_tb(sys.exc_info()[2])
    if relevant_tb := [f for f in tb if any(str(p) in f.filename for p in base_paths)]:
        return [x for x in traceback.format_list(relevant_tb)]

    return []


class Abort(click.ClickException):
    """
    A wrapper around a CLI exception. When you raise this error,
    the error is nicely printed to the terminal. This is
    useful for all user-facing errors.
    """

    def __init__(self, message: str | None = None):
        if not message:
            caller = getframeinfo(stack()[1][0])
            file_path = Path(caller.filename)
            location = file_path.name if file_path.is_file() else caller.filename
            message = f"Operation aborted in {location}::{caller.function} on line {caller.lineno}."

        super().__init__(message)

    @classmethod
    def from_ape_exception(cls, exc: ApeException, show_traceback: bool | None = None):
        show_traceback = (
            logger.level == LogLevel.DEBUG.value if show_traceback is None else show_traceback
        )
        if show_traceback:
            tb = traceback.format_exc()
            err_message = tb or str(exc)
        else:
            err_message = str(exc)

        err_type_name = getattr(type(exc), "__name__", "Exception")
        return Abort(f"({err_type_name}) {err_message}")

    def show(self, file=None):
        """
        Override default ``show`` to print CLI errors in red text.
        """

        logger.error(self.format_message())


class CustomError(ContractLogicError):
    """
    An error defined in a smart contract.
    """

    def __init__(
        self,
        abi: "ErrorABI",
        inputs: dict[str, Any],
        txn: FailedTxn | None = None,
        trace: _TRACE_ARG = None,
        contract_address: "AddressType | None" = None,
        base_err: Exception | None = None,
        source_traceback: _SOURCE_TRACEBACK_ARG = None,
    ):
        self.abi = abi
        self.inputs = inputs

        if inputs:
            message = ", ".join(sorted([f"{k}={v}" for k, v in inputs.items()]))
        else:
            # Name of the custom error is all custom info.
            message = TransactionError.DEFAULT_MESSAGE

        super().__init__(
            message,
            base_err=base_err,
            contract_address=contract_address,
            source_traceback=source_traceback,
            trace=trace,
            txn=txn,
        )

    @property
    def name(self) -> str:
        """
        The name of the error.
        """
        return self.abi.name

    def __repr__(self) -> str:
        name = self.__class__.__name__  # Custom error name
        calldata = ", ".join(sorted([f"{k}={v}" for k, v in self.inputs.items()])) or ""
        return f"{name}({calldata})"


class AmbiguousCustomError(ContractLogicError):
    """
    Raised when the revert data's selector matches custom errors with different
    signatures in several known contract types, so the raised error is unknown.
    """

    def __init__(
        self,
        selector: str,
        candidates: list[tuple["ErrorABI", dict[str, Any] | None]],
        txn: FailedTxn | None = None,
        trace: _TRACE_ARG = None,
        contract_address: "AddressType | None" = None,
        base_err: Exception | None = None,
        source_traceback: _SOURCE_TRACEBACK_ARG = None,
    ):
        self.selector = selector
        # Each matching error ABI with its decoded inputs, or ``None`` when they do not decode.
        self.candidates = candidates
        super().__init__(
            f"Custom error {selector} matches several known errors: {self._format_candidates()}",
            base_err=base_err,
            contract_address=contract_address,
            source_traceback=source_traceback,
            trace=trace,
            txn=txn,
        )

    def _format_candidates(self) -> str:
        return ", ".join(
            abi.signature
            if inputs is None
            else f"{abi.name}({', '.join(f'{k}={v!r}' for k, v in inputs.items())})"
            for abi, inputs in sorted(self.candidates, key=lambda c: c[0].signature)
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._format_candidates()})"


def _get_ape_traceback_from_tx(txn: FailedTxn) -> "SourceTraceback | None":
    from ape.api.transactions import ReceiptAPI

    try:
        receipt: ReceiptAPI = txn if isinstance(txn, ReceiptAPI) else txn.receipt  # type: ignore
    except Exception:  # noqa: BLE001
        # Receipt not real enough, maybe was a re-played call.
        return None

    if not receipt:
        return None

    try:
        ape_traceback = receipt.source_traceback
    except (ApeException, NotImplementedError):
        return None

    if ape_traceback is None or not len(ape_traceback):
        return None

    return ape_traceback


def _get_custom_python_traceback(
    err: TransactionError,
    ape_traceback: "SourceTraceback",
    project: "ProjectManager | None" = None,
) -> TracebackType | None:
    # Manipulate python traceback to show lines from contract.
    # Help received from Jinja lib:
    #  https://github.com/pallets/jinja/blob/main/src/jinja2/debug.py#L142

    if project is None:
        from ape.utils.basemodel import ManagerAccessMixin as access

        project = access.local_project

    if not (base_path := getattr(project, "path", None)):
        # TODO: Add support for manifest-projects.
        return None

    _, _exc_value, tb = sys.exc_info()
    depth = None
    idx = len(ape_traceback) - 1
    frames = []
    while tb is not None:
        if not tb.tb_frame.f_code.co_filename.startswith(str(base_path)):
            # Ignore frames outside the project.
            # This allows both contract code an scripts to appear.
            tb = tb.tb_next
            continue

        frames.append(tb)
        tb = tb.tb_next

    while (depth is None or depth > 1) and idx >= 0:
        exec_item = ape_traceback[idx]
        if depth is not None and exec_item.depth >= depth:
            # Wait for decreasing depth.
            idx -= 1
            continue

        depth = exec_item.depth

        # NOTE: Use the last lineno executed as "the line number".
        lineno = exec_item.begin_lineno if exec_item.end_lineno is None else exec_item.end_lineno
        if lineno is None:
            idx -= 1
            continue

        if exec_item.source_path is None:
            # File is not local. Create a temporary file in its place.
            # This is necessary for tracebacks to work in Python.
            temp_file = tempfile.NamedTemporaryFile(prefix="unknown_contract_")  # noqa: SIM115
            filename = temp_file.name
        else:
            filename = str(exec_item.source_path)

        # Raise an exception at the correct line number.
        py_code: CodeType = compile(
            "\n" * (lineno - 1) + "raise __ape_exception__", filename, "exec"
        )
        py_code = py_code.replace(co_name=exec_item.closure.name)

        # Execute the new code to get a new (fake) tb with contract source info.
        try:
            exec(py_code, {"__ape_exception__": err}, {})  # noqa: S102
        except BaseException:  # noqa: BLE001
            real_tb = sys.exc_info()[2]
            fake_tb = getattr(real_tb, "tb_next", None)
            if isinstance(fake_tb, TracebackType):
                frames.append(fake_tb)

        idx -= 1

    if not frames:
        return None

    tb_next = None
    for tb in frames:
        tb.tb_next = tb_next
        tb_next = tb

    return frames[-1]
