from typing import cast

import pytest
from eth_abi import encode
from eth_pydantic_types import HexBytes
from ethpm_types import BaseModel
from ethpm_types.abi import ABIType, MethodABI

from ape.exceptions import MissingStructFieldError
from ape.types.address import AddressType
from ape.utils.abi import create_struct

ABI = MethodABI.model_validate(
    {
        "type": "function",
        "name": "test",
        "inputs": [
            {
                "name": "s",
                "type": "tuple",
                "components": [
                    {"name": "a", "type": "uint256"},
                    {"name": "b", "type": "bytes32"},
                    {"name": "c", "type": "bool"},
                    {"name": "d", "type": "address"},
                ],
            }
        ],
    }
)


class Struct(BaseModel):
    a: int
    b: bytes
    c: bool
    d: AddressType


class SimilarStruct(Struct):
    a: int
    b: bytes
    c: bool
    d: AddressType
    e: str  # Gets ignored because not in ABI.


EXPECTED = HexBytes(
    "0000000000000000000000000000000000000000000000000000000000000001"
    "0200000000000000000000000000000000000000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000001"
    "000000000000000000000000d9b7fdb3fc0a0aa3a507dcf0976bc23d49a9c7a3"
)
ADDRESS = cast(AddressType, "0xD9b7fdb3FC0A0Aa3A507dCf0976bc23D49a9C7A3")
DATA_BY_TYPE_KEY = {
    "tuple": (1, HexBytes("0x02"), True, ADDRESS),
    "dict": {"a": 1, "b": HexBytes("0x02"), "c": True, "d": ADDRESS},
    "object": Struct(a=1, b=HexBytes("0x02"), c=True, d=ADDRESS),
}


@pytest.mark.parametrize("data_type", list(DATA_BY_TYPE_KEY.keys()))
def test_encode_structs(data_type, ethereum):
    data = DATA_BY_TYPE_KEY[data_type]
    encode_calldata = ethereum.encode_calldata
    assert encode_calldata(ABI, data) == EXPECTED


def test_encode_structs_as_tuple_with_unconverted(sender, ethereum):
    normal_data: tuple = DATA_BY_TYPE_KEY["tuple"]  # type: ignore[assignment]
    data = list(normal_data)
    data[-1] = sender
    actual = ethereum.encode_calldata(ABI, normal_data)
    assert actual == EXPECTED


def test_encode_structs_as_dict_with_unconverted(sender, ethereum):
    normal_data: dict = DATA_BY_TYPE_KEY["dict"]  # type: ignore[assignment]
    data = dict(normal_data)
    data["d"] = sender
    actual = ethereum.encode_calldata(ABI, normal_data)
    assert actual == EXPECTED


def test_encode_structs_as_object_with_unconverted(sender, ethereum):
    normal_data: Struct = DATA_BY_TYPE_KEY["object"]  # type: ignore[assignment]
    data = normal_data.model_copy()
    data.d = sender
    actual = ethereum.encode_calldata(ABI, normal_data)
    assert actual == EXPECTED


def test_encode_struct_using_dict_with_more_fields(sender, ethereum):
    normal_data: dict = DATA_BY_TYPE_KEY["dict"]  # type: ignore[assignment]
    data = dict(normal_data)
    data["extra"] = "foobar"  # Should be ignored since not in ABI.
    actual = ethereum.encode_calldata(ABI, normal_data)
    assert actual == EXPECTED


def test_encode_struct_using_object_with_more_fields(sender, ethereum):
    obj = SimilarStruct(a=1, b=HexBytes("0x02"), c=True, d=ADDRESS, e="foobar")
    actual = ethereum.encode_calldata(ABI, obj)
    assert actual == EXPECTED


def test_encode_struct_missing_fields(ethereum):
    data = {"a": 1, "b": HexBytes("0x02")}  # Missing "c" and "d".
    with pytest.raises(MissingStructFieldError) as err:
        ethereum.encode_calldata(ABI, data)

    assert err.value.fields == ["c", "d"]
    assert "Struct data missing required fields 'c', 'd'" in str(err.value)


def test_encode_struct_missing_single_field(ethereum):
    data = {"a": 1, "b": HexBytes("0x02"), "c": True}  # Missing "d".
    with pytest.raises(MissingStructFieldError) as err:
        ethereum.encode_calldata(ABI, data)

    assert err.value.fields == ["d"]
    assert "Struct data missing required field 'd'" in str(err.value)


_POINT_FIELDS = (
    ABIType(name="x", type="uint256"),
    ABIType(name="y", type="uint256"),
)
_POINT_DICTS = ({"x": 1, "y": 2}, {"x": 3, "y": 4}, {"x": 5, "y": 6})
_ENCODED_POINTS = ((1, 2), (3, 4), (5, 6))


class Point(BaseModel):
    x: int
    y: int


class Row(BaseModel):
    id: int
    cells: list[Point]


def _method(name: str, *inputs: ABIType) -> MethodABI:
    return MethodABI.model_validate(
        {
            "type": "function",
            "name": name,
            "stateMutability": "nonpayable",
            "inputs": list(inputs),
            "outputs": [],
        }
    )


def _row_type(cells_type: str, name: str = "row") -> ABIType:
    return ABIType(
        name=name,
        type="tuple",
        components=(
            ABIType(name="id", type="uint256"),
            ABIType(name="cells", type=cells_type, components=_POINT_FIELDS),
        ),
    )


def _assert_encoded(ethereum, abi: MethodABI, value, canonical: str, encoded):
    assert abi.inputs[0].canonical_type == canonical
    actual = ethereum.encode_calldata(abi, value)
    assert actual == HexBytes(encode([canonical], [encoded]))


_ROW_ABI = _method("useRow", _row_type("tuple[3]"))
_ROW_CANONICAL = "(uint256,(uint256,uint256)[3])"
_ENCODED_ROW = (1, _ENCODED_POINTS)


def test_encode_calldata_struct_with_too_many_values(ethereum):
    abi = _method("usePoint", ABIType(name="point", type="tuple", components=_POINT_FIELDS))
    with pytest.raises(ValueError, match=r"zip\(\) argument 2 is longer than argument 1"):
        ethereum.encode_calldata(abi, (1, 2, 3))


def test_encode_calldata_struct_with_create_struct_values(ethereum):
    point_structs = [create_struct("Point", _POINT_FIELDS, (x, y)) for x, y in _ENCODED_POINTS]
    _assert_encoded(
        ethereum,
        _ROW_ABI,
        {"id": 1, "cells": point_structs},
        _ROW_CANONICAL,
        _ENCODED_ROW,
    )

    row = create_struct("Row", _ROW_ABI.inputs[0].components, (1, point_structs))
    _assert_encoded(ethereum, _ROW_ABI, row, _ROW_CANONICAL, _ENCODED_ROW)


@pytest.mark.parametrize(
    "value",
    [
        {"id": 1, "cells": list(_POINT_DICTS)},
        (1, list(_POINT_DICTS)),
        {"id": 1, "cells": [[1, 2], [3, 4], [5, 6]]},
        Row(id=1, cells=[Point(x=x, y=y) for x, y in _ENCODED_POINTS]),
    ],
)
def test_encode_calldata_struct_with_struct_array_field(ethereum, value):
    _assert_encoded(ethereum, _ROW_ABI, value, _ROW_CANONICAL, _ENCODED_ROW)


def test_encode_calldata_tuple_struct_with_dict_elements(ethereum):
    abi = _method("useRow", _row_type("tuple[]"))
    _assert_encoded(
        ethereum,
        abi,
        (1, [{"x": 1, "y": 2}]),
        "(uint256,(uint256,uint256)[])",
        (1, ((1, 2),)),
    )


def test_encode_calldata_dynamic_struct_array_field(ethereum):
    abi = _method("useRow", _row_type("tuple[]"))
    _assert_encoded(
        ethereum,
        abi,
        {"id": 1, "cells": list(_POINT_DICTS)},
        "(uint256,(uint256,uint256)[])",
        _ENCODED_ROW,
    )


def test_encode_calldata_empty_struct_array_field(ethereum):
    abi = _method("useRow", _row_type("tuple[]"))
    _assert_encoded(ethereum, abi, {"id": 1, "cells": []}, "(uint256,(uint256,uint256)[])", (1, ()))


def test_encode_calldata_array_of_structs_with_struct_array_field(ethereum):
    abi = _method(
        "useRows",
        ABIType(name="rows", type="tuple[2]", components=_row_type("tuple[3]").components),
    )
    value = [{"id": 1, "cells": list(_POINT_DICTS)}, {"id": 1, "cells": list(_POINT_DICTS)}]
    _assert_encoded(
        ethereum,
        abi,
        value,
        "(uint256,(uint256,uint256)[3])[2]",
        (_ENCODED_ROW, _ENCODED_ROW),
    )


def test_encode_calldata_nested_struct_array_fields(ethereum):
    abi = _method(
        "useDeep",
        ABIType(
            name="deep",
            type="tuple",
            components=(
                ABIType(name="id", type="uint256"),
                ABIType(
                    name="rows",
                    type="tuple[2]",
                    components=_row_type("tuple[]", name="rows").components,
                ),
            ),
        ),
    )
    value = {
        "id": 1,
        "rows": [
            {"id": 2, "cells": [{"x": 3, "y": 4}]},
            {"id": 5, "cells": [{"x": 6, "y": 7}]},
        ],
    }
    _assert_encoded(
        ethereum,
        abi,
        value,
        "(uint256,(uint256,(uint256,uint256)[])[2])",
        (1, ((2, ((3, 4),)), (5, ((6, 7),)))),
    )


def test_encode_calldata_struct_array_argument(ethereum):
    abi = _method("usePoints", ABIType(name="cells", type="tuple[3]", components=_POINT_FIELDS))
    _assert_encoded(
        ethereum,
        abi,
        list(_POINT_DICTS),
        "(uint256,uint256)[3]",
        _ENCODED_POINTS,
    )


def test_encode_calldata_nested_struct_field(ethereum):
    abi = _method(
        "useWrapper",
        ABIType(
            name="wrapper",
            type="tuple",
            components=(
                ABIType(name="id", type="uint256"),
                ABIType(name="point", type="tuple", components=_POINT_FIELDS),
            ),
        ),
    )
    _assert_encoded(
        ethereum,
        abi,
        {"id": 1, "point": {"x": 2, "y": 3}},
        "(uint256,(uint256,uint256))",
        (1, (2, 3)),
    )


def test_encode_calldata_struct_with_uint_array_field(ethereum):
    abi = _method(
        "useNums",
        ABIType(
            name="numRow",
            type="tuple",
            components=(
                ABIType(name="id", type="uint256"),
                ABIType(name="nums", type="uint256[3]"),
            ),
        ),
    )
    _assert_encoded(
        ethereum, abi, {"id": 1, "nums": [2, 3, 4]}, "(uint256,uint256[3])", (1, (2, 3, 4))
    )


def test_encode_struct_array_field_missing(ethereum):
    with pytest.raises(MissingStructFieldError) as err:
        ethereum.encode_calldata(_ROW_ABI, {"id": 1})

    assert err.value.fields == ["cells"]
