from hashlib import sha256

import pytest
from eth_abi import encode
from eth_pydantic_types import HexBytes
from ethpm_types import ContractType

from ape.contracts import ContractContainer
from ape.contracts.base import ContractCallHandler
from ape.exceptions import ContractNotDeployedError, ContractNotFoundError
from ape.utils import ZERO_ADDRESS


def test_struct_input(
    call_handler_with_struct_input, struct_input_for_call, output_from_struct_input_call
):
    actual = call_handler_with_struct_input.encode_input(*struct_input_for_call)
    assert actual == output_from_struct_input_call


def test_call_contract_not_found(mocker, method_abi_with_struct_input, networks):
    (networks.ethereum.local.__dict__ or {}).pop("explorer", None)
    contract = mocker.MagicMock()
    contract.address = ZERO_ADDRESS
    contract.is_contract = False
    method = method_abi_with_struct_input
    handler = ContractCallHandler(contract=contract, abis=[method])
    expected = rf"No contract code at address '{ZERO_ADDRESS}' on network 'ethereum:local:test'\.$"
    with pytest.raises(ContractNotDeployedError, match=expected):
        handler()


def test_transact_contract_not_found(mocker, owner, method_abi_with_struct_input, networks):
    (networks.ethereum.local.__dict__ or {}).pop("explorer", None)
    contract = mocker.MagicMock()
    contract.address = ZERO_ADDRESS
    contract.is_contract = False
    method = method_abi_with_struct_input
    handler = ContractCallHandler(contract=contract, abis=[method])
    expected = rf"No contract code at address '{ZERO_ADDRESS}'"
    with pytest.raises(ContractNotDeployedError, match=expected):
        handler.transact(sender=owner)


def test_call_contract_not_deployed_is_contract_not_found(
    mocker, method_abi_with_struct_input, networks
):
    """
    Code catching the broader ``ContractNotFoundError`` still catches this case.
    """
    contract = mocker.MagicMock()
    contract.address = ZERO_ADDRESS
    contract.is_contract = False
    handler = ContractCallHandler(contract=contract, abis=[method_abi_with_struct_input])
    with pytest.raises(ContractNotFoundError):
        handler()


def test_call_active_and_inactive_evm_precompiles(chain, owner):
    sha256_address = "0x0000000000000000000000000000000000000002"
    inactive_p256_address = "0x0000000000000000000000000000000000000100"
    sha256_ct = ContractType(
        contractName="Sha256Precompile",
        abi=[
            {
                "type": "function",
                "name": "hashPayload",
                "stateMutability": "view",
                "inputs": [{"name": "data", "type": "bytes"}],
                "outputs": [{"name": "", "type": "bytes32"}],
            }
        ],
    )
    verify_ct = ContractType(
        contractName="P256Precompile",
        abi=[
            {
                "type": "function",
                "name": "verify",
                "stateMutability": "view",
                "inputs": [{"name": "payload", "type": "bytes32"}],
                "outputs": [{"name": "", "type": "uint256"}],
            }
        ],
    )

    with chain.contracts.use_temporary_caches():
        sha_instance = ContractContainer(sha256_ct).at(sha256_address)
        assert not sha_instance.is_contract
        calldata = sha_instance.hashPayload.encode_input(b"ape-precompile")
        assert sha_instance.hashPayload(b"ape-precompile") == HexBytes(sha256(calldata).digest())

        # Transaction path retains its bytecode guard even for precompile addresses.
        with pytest.raises(ContractNotDeployedError):
            sha_instance.hashPayload.transact(b"ape-precompile", sender=owner)

        # An unactivated precompile returning empty bytes must raise ContractNotDeployedError
        # rather than silently decoding `0x` as `0`.
        p256_instance = ContractContainer(verify_ct).at(inactive_p256_address)
        with pytest.raises(ContractNotDeployedError):
            p256_instance.verify(b"\x01" * 32)


def test_call_custom_network_precompile_and_undeployed_address(mocker, chain, eth_tester_provider):
    custom_precompile = "0x0000000000000000000000000000000000000807"
    failing_rpc_address = "0x0000000000000000000000000000000000000808"
    undeployed_address = "0x1E010D9BAEf8D1405EdcE7B9E95cc4CbeCe29fdC"
    oracle_ct = ContractType(
        contractName="HyperOraclePrecompile",
        abi=[
            {
                "type": "function",
                "name": "oraclePx",
                "stateMutability": "view",
                "inputs": [{"name": "index", "type": "uint32"}],
                "outputs": [{"name": "", "type": "uint64"}],
            }
        ],
    )
    orig_send_call = type(eth_tester_provider).send_call
    seen_calldata: list[HexBytes] = []

    def fake_send_call(self_prov, txn, **kwargs):
        expected_data = HexBytes(
            eth_tester_provider.network.ecosystem.get_method_selector(oracle_ct.view_methods[0])
            + encode(["uint32"], [3])
        )
        if txn.receiver == custom_precompile and HexBytes(txn.data) == expected_data:
            seen_calldata.append(HexBytes(txn.data))
            return HexBytes(encode(["uint64"], [3_500_000_000]))
        elif txn.receiver == failing_rpc_address and kwargs.get("raise_on_revert") is False:
            # Web3Provider returns literal "0x" str on non-logic VM errors when raise_on_revert=False.
            return "0x"
        return orig_send_call(self_prov, txn, **kwargs)

    mocker.patch.object(type(eth_tester_provider), "send_call", fake_send_call)

    with chain.contracts.use_temporary_caches():
        oracle = ContractContainer(oracle_ct).at(custom_precompile)
        assert not oracle.is_contract
        assert oracle.oraclePx(3) == 3_500_000_000
        assert seen_calldata == [oracle.oraclePx.encode_input(3)]

        # `raise_on_revert=False` returning `"0x"` str does not fail with AttributeError.
        failing_precompile = ContractContainer(oracle_ct).at(failing_rpc_address)
        assert failing_precompile.oraclePx(3, decode=False, raise_on_revert=False) == HexBytes("0x")

        undeployed = ContractContainer(oracle_ct).at(undeployed_address)
        expected = (
            rf"No contract code at address '{undeployed_address}' "
            r"on network 'ethereum:local:test'\.$"
        )
        with pytest.raises(ContractNotDeployedError, match=expected):
            undeployed.oraclePx(3)
