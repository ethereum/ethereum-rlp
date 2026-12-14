"""
Defines the serialization and deserialization format used throughout Ethereum.
"""

import collections.abc
import sys
from dataclasses import Field, fields, is_dataclass
from typing import (
    Annotated,
    Any,
    Callable,
    ClassVar,
    Dict,
    Iterable,
    List,
    Protocol,
    Sequence,
    Tuple,
    Type,
    TypeAlias,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    overload,
    runtime_checkable,
)

from ethereum_types.bytes import Bytes, FixedBytes
from ethereum_types.numeric import FixedUnsigned, Uint, Unsigned

from .exceptions import DecodingError, EncodingError

_UNION_TYPES: Tuple[object, ...]

if sys.version_info >= (3, 11):  # pragma: no cover
    from types import UnionType

    _UNION_TYPES = (Union, UnionType)
else:  # pragma: no cover
    _UNION_TYPES = (Union,)


class RLP(Protocol):
    """
    [`Protocol`] that describes the requirements to be RLP-encodable.

    [`Protocol`]: https://docs.python.org/3/library/typing.html#typing.Protocol
    """

    __dataclass_fields__: ClassVar[Dict[str, Field[object]]]


Simple: TypeAlias = Union[Sequence["Simple"], bytes]

Extended: TypeAlias = Union[
    Sequence["Extended"], bytearray, bytes, Uint, FixedUnsigned, str, bool, RLP
]


#
# RLP Encode
#
# NOTE: RLP encoding is performance sensitive. These functions correspond to
# roughly 7% of the runtime of the `fill` tool. Don't modify them without
# benchmarking for performance regressions. Seemingly minor changes can have
# surprising performance impacts.


def encode(raw_data: Extended) -> Bytes:
    """
    Encodes `raw_data` into a sequence of bytes using RLP.
    """
    # These if statements are ordered by frequency in `fill` (except `str` must
    # precede `Sequence`).
    if isinstance(raw_data, (bytes, bytearray)):
        return encode_bytes(raw_data)
    elif isinstance(raw_data, Unsigned):
        return encode_bytes(raw_data.to_be_bytes())
    elif isinstance(raw_data, str):
        return encode_bytes(raw_data.encode())
    elif isinstance(raw_data, collections.abc.Sequence):
        # Testing against `collections.abc.Sequence` is equivalent to
        # `typing.Sequence`, but faster.
        # `cast()` has a performance penalty, whereas `type: ignore` is free.
        return encode_sequence(raw_data)  # type: ignore[arg-type]
    elif is_dataclass(raw_data):
        return encode_sequence(
            getattr(raw_data, field.name) for field in fields(raw_data)
        )
    elif isinstance(raw_data, bool):
        if raw_data:
            return encode_bytes(b"\x01")
        else:
            return encode_bytes(b"")
    else:
        raise EncodingError(
            "RLP Encoding of type {} is not supported".format(type(raw_data))
        )


def encode_bytes(raw_bytes: Bytes) -> Bytes:
    """
    Encodes `raw_bytes`, a sequence of bytes, using RLP.
    """
    len_raw_data = len(raw_bytes)

    if len_raw_data == 1 and raw_bytes[0] < 0x80:
        return raw_bytes
    elif len_raw_data < 0x38:
        return bytes([0x80 + len_raw_data]) + raw_bytes
    else:
        # length of raw data represented as big endian bytes
        len_raw_data_as_be = Uint(len_raw_data).to_be_bytes()
        return (
            bytes([0xB7 + len(len_raw_data_as_be)])
            + len_raw_data_as_be
            + raw_bytes
        )


def encode_sequence(
    raw_sequence: Iterable[Extended],
) -> Bytes:
    """
    Encodes a list of RLP encodable objects (`raw_sequence`) using RLP.
    """
    joined_encodings = join_encodings(raw_sequence)
    len_joined_encodings = len(joined_encodings)

    if len_joined_encodings < 0x38:
        return Bytes([0xC0 + len_joined_encodings]) + joined_encodings
    else:
        len_joined_encodings_as_be = Uint(len_joined_encodings).to_be_bytes()
        return (
            Bytes([0xF7 + len(len_joined_encodings_as_be)])
            + len_joined_encodings_as_be
            + joined_encodings
        )


def join_encodings(raw_sequence: Iterable[Extended]) -> Bytes:
    """
    Obtain concatenation of rlp encoding for each item in the sequence
    raw_sequence.
    """
    return b"".join(encode(item) for item in raw_sequence)


#
# RLP Decode
#


def decode(encoded_data: Bytes) -> Simple:
    """
    Decodes an integer, byte sequence, or list of RLP encodable objects
    from the byte sequence `encoded_data`, using RLP.
    """
    if len(encoded_data) <= 0:
        raise DecodingError("Cannot decode empty bytestring")

    if encoded_data[0] <= 0xBF:
        # This means that the raw data is of type bytes
        return decode_to_bytes(encoded_data)
    else:
        # This means that the raw data is of type sequence
        return decode_to_sequence(encoded_data)


U = TypeVar("U", bound=Extended)


def decode_to(cls: Type[U], encoded_data: Bytes) -> U:
    """
    Decode the bytes in `encoded_data` to an object of type `cls`. `cls` can be
    a `Bytes` subclass, a dataclass, `Uint`, `U256` or `Tuple[cls]`.
    """
    decoded = decode(encoded_data)
    try:
        return deserialize_to(cls, decoded)
    except Exception as e:
        raise DecodingError(f"cannot decode into `{cls.__name__}`") from e


@overload
def deserialize_to(class_: Type[U], value: Simple) -> U:
    pass  # pragma: no cover


@overload
def deserialize_to(class_: object, value: Simple) -> Extended:
    pass  # pragma: no cover


def deserialize_to(class_: object, value: Simple) -> Extended:
    """
    Convert the already decoded `value` (see [`decode`]) into an object of type
    `class_`.

    [`decode`]: ref:ethereum_rlp.rlp.decode
    """
    origin = get_origin(class_)

    while origin is Annotated:
        assert isinstance(class_, _Annotation)
        result, class_ = _deserialize_annotated(class_, value)
        if result is not None:
            return result
        origin = get_origin(class_)

    if not isinstance(class_, type):
        return _deserialize_to_annotation(class_, value)
    elif is_dataclass(class_):
        return _deserialize_to_dataclass(class_, value)
    elif issubclass(class_, (Uint, FixedUnsigned)):
        return _deserialize_to_uint(class_, value)
    elif issubclass(class_, (Bytes, FixedBytes)):
        return _deserialize_to_bytes(class_, value)
    elif class_ is bool:
        return _deserialize_to_bool(value)
    else:
        raise NotImplementedError(class_)


def _deserialize_to_dataclass(cls: Type[U], decoded: Simple) -> U:
    assert is_dataclass(cls)
    hints = get_type_hints(cls, include_extras=True)
    target_fields = fields(cls)

    if isinstance(decoded, bytes):
        raise DecodingError(f"got `bytes` while decoding `{cls.__name__}`")

    if len(target_fields) != len(decoded):
        name = cls.__name__
        actual = len(decoded)
        expected = len(target_fields)
        raise DecodingError(
            f"`{name}` needs {expected} field(s), but got {actual} instead"
        )

    values: Dict[str, Any] = {}

    for value, target_field in zip(decoded, target_fields):
        resolved_type = hints[target_field.name]
        try:
            values[target_field.name] = deserialize_to(resolved_type, value)
        except Exception as e:
            msg = f"cannot decode field `{cls.__name__}.{target_field.name}`"
            raise DecodingError(msg) from e

    result = cls(**values)
    assert isinstance(result, cls)
    return cast(U, result)


def _deserialize_to_bool(value: Simple) -> bool:
    if value == b"":
        return False
    elif value == b"\x01":
        return True
    else:
        raise DecodingError("invalid boolean")


def _deserialize_to_bytes(
    class_: Union[Type[Bytes], Type[FixedBytes]], value: Simple
) -> Union[Bytes, FixedBytes]:
    if not isinstance(value, bytes):
        raise DecodingError("invalid bytes")
    try:
        return class_(value)
    except ValueError as e:
        raise DecodingError from e


def _deserialize_to_uint(
    class_: Union[Type[Uint], Type[FixedUnsigned]], decoded: Simple
) -> Union[Uint, FixedUnsigned]:
    if not isinstance(decoded, bytes):
        raise DecodingError("invalid uint")
    if len(decoded) > 0 and decoded[0] == 0:
        raise DecodingError("non-canonical integer")
    try:
        return class_.from_be_bytes(decoded)
    except ValueError as e:
        raise DecodingError from e


@runtime_checkable
class _Annotation(Protocol):
    __metadata__: Sequence[object]
    __origin__: object


def _deserialize_annotated(
    annotation: _Annotation, value: Simple
) -> Union[Tuple[Extended, None], Tuple[None, object]]:
    codecs = [x for x in annotation.__metadata__ if isinstance(x, With)]
    if not codecs:
        return (None, annotation.__origin__)

    if len(codecs) > 1:
        raise Exception(
            "multiple rlp.With annotations applied to the same type"
        )

    codec = codecs[0]
    result = codec._decoder(value)

    try:
        assert isinstance(
            result, annotation.__origin__  # type: ignore[arg-type]
        ), "annotated returned wrong type"
    except TypeError as e:
        # TODO: Check annotation types that don't work with `isinstance`.
        msg = f"annotation {annotation.__origin__} doesn't support isinstance"
        raise NotImplementedError(msg) from e

    return (codec._decoder(value), None)


def _deserialize_to_annotation(annotation: object, value: Simple) -> Extended:
    origin = get_origin(annotation)
    if origin in _UNION_TYPES:
        return _deserialize_to_union(annotation, value)
    elif origin in (Tuple, tuple):
        return _deserialize_to_tuple(annotation, value)
    elif origin in (List, Sequence, list):
        return _deserialize_to_list(annotation, value)
    elif origin is None:
        raise Exception(annotation)
    else:
        raise NotImplementedError(f"RLP non-type {origin!r}")


def _deserialize_to_union(annotation: object, value: Simple) -> Extended:
    arguments = get_args(annotation)
    successes: List[Extended] = []
    failures = []
    for argument in arguments:
        try:
            success = deserialize_to(argument, value)
        except Exception as e:
            failures.append(e)
            continue

        successes.append(success)

    if len(successes) == 1:
        return successes[0]
    elif not successes:
        raise DecodingError(f"no matching union variant\n{failures!r}")
    else:
        raise DecodingError("multiple matching union variants")


def _deserialize_to_tuple(
    annotation: object, values: Simple
) -> Sequence[Extended]:
    if isinstance(values, bytes):
        raise DecodingError("invalid tuple")
    arguments = list(get_args(annotation))

    if arguments and arguments[-1] is Ellipsis:
        arguments.pop()
        fill_count = len(values) - len(arguments)
        arguments = list(arguments) + [arguments[-1]] * fill_count
    elif len(arguments) != len(values):
        expected = len(arguments)
        actual = len(values)
        raise DecodingError(
            f"tuple needs {expected} element(s), but got {actual} instead"
        )

    decoded = []
    for index, (argument, value) in enumerate(zip(arguments, values)):
        try:
            deserialized = deserialize_to(argument, value)
        except Exception as e:
            msg = f"cannot decode tuple element {index} of type `{argument}`"
            raise DecodingError(msg) from e
        decoded.append(deserialized)

    return tuple(decoded)


def _deserialize_to_list(
    annotation: object, values: Simple
) -> Sequence[Extended]:
    if isinstance(values, bytes):
        raise DecodingError("invalid list")
    argument = get_args(annotation)[0]
    results = []
    for index, value in enumerate(values):
        try:
            deserialized = deserialize_to(argument, value)
        except Exception as e:
            msg = f"cannot decode list item {index} of type `{annotation}`"
            raise DecodingError(msg) from e
        results.append(deserialized)
    return results


def decode_to_bytes(encoded_bytes: Bytes) -> Bytes:
    """
    Decodes a rlp encoded byte stream assuming that the decoded data
    should be of type `bytes`.
    """
    # A lone byte below 0x80 decodes to the caller's own object.
    if len(encoded_bytes) == 1 and encoded_bytes[0] < 0x80:
        return encoded_bytes
    return _decode_to_bytes(encoded_bytes, 0, len(encoded_bytes))


def decode_to_sequence(encoded_sequence: Bytes) -> Sequence[Simple]:
    """
    Decodes a rlp encoded byte stream assuming that the decoded data
    should be of type `Sequence` of objects.
    """
    return _decode_to_sequence(encoded_sequence, 0, len(encoded_sequence))


def decode_joined_encodings(joined_encodings: Bytes) -> Sequence[Simple]:
    """
    Decodes `joined_encodings`, which is a concatenation of RLP encoded
    objects.
    """
    return _decode_joined_encodings(joined_encodings, 0, len(joined_encodings))


def decode_item_length(encoded_data: Bytes) -> int:
    """
    Return the encoded length of the first RLP item.

    `encoded_data` must contain the first item's complete length prefix.
    Bytes beyond that prefix are ignored.
    """
    return _decode_item_length(encoded_data, 0, len(encoded_data))


#
# The functions below decode `buffer[start:end]` without slicing it. Nested
# items are read in place, so only the decoded byte strings are copied, rather
# than every level of a nested sequence copying its whole payload.
#


def _decode(buffer: Bytes, start: int, end: int) -> Simple:
    if buffer[start] <= 0xBF:
        return _decode_to_bytes(buffer, start, end)
    else:
        return _decode_to_sequence(buffer, start, end)


def _decode_to_bytes(buffer: Bytes, start: int, end: int) -> Bytes:
    length = end - start
    first_rlp_byte = buffer[start]
    if length == 1 and first_rlp_byte < 0x80:
        return buffer[start:end]
    elif first_rlp_byte <= 0xB7:
        len_raw_data = first_rlp_byte - 0x80
        if len_raw_data < 0:
            raise DecodingError("negative length")
        if len_raw_data >= length:
            raise DecodingError("truncated")
        if 1 + len_raw_data < length:
            raise DecodingError("trailing bytes")
        if len_raw_data == 1 and buffer[start + 1] < 0x80:
            raise DecodingError
        return buffer[start + 1 : end]
    else:
        # This is the index (relative to `start`) at which decoded data
        # starts from.
        decoded_data_start_idx = 1 + first_rlp_byte - 0xB7
        if decoded_data_start_idx - 1 >= length:
            raise DecodingError("truncated")
        if buffer[start + 1] == 0:
            raise DecodingError
        len_decoded_data = int(
            Uint.from_be_bytes(
                buffer[start + 1 : start + decoded_data_start_idx]
            )
        )
        if len_decoded_data < 0x38:
            raise DecodingError
        decoded_data_end_idx = decoded_data_start_idx + len_decoded_data
        if decoded_data_end_idx - 1 >= length:
            raise DecodingError("truncated")
        if decoded_data_end_idx < length:
            raise DecodingError("trailing bytes")
        return buffer[start + decoded_data_start_idx : end]


def _decode_to_sequence(
    buffer: Bytes, start: int, end: int
) -> Sequence[Simple]:
    length = end - start
    first_rlp_byte = buffer[start]
    if first_rlp_byte <= 0xF7:
        len_joined_encodings = first_rlp_byte - 0xC0
        if len_joined_encodings >= length:
            raise DecodingError("truncated")
        if 1 + len_joined_encodings < length:
            raise DecodingError("trailing bytes")
        return _decode_joined_encodings(buffer, start + 1, end)
    else:
        joined_encodings_start_idx = 1 + first_rlp_byte - 0xF7
        if joined_encodings_start_idx - 1 >= length:
            raise DecodingError("truncated")
        if buffer[start + 1] == 0:
            raise DecodingError
        len_joined_encodings = int(
            Uint.from_be_bytes(
                buffer[start + 1 : start + joined_encodings_start_idx]
            )
        )
        if len_joined_encodings < 0x38:
            raise DecodingError
        joined_encodings_end_idx = (
            joined_encodings_start_idx + len_joined_encodings
        )
        if joined_encodings_end_idx - 1 >= length:
            raise DecodingError("truncated")
        if joined_encodings_end_idx < length:
            raise DecodingError("trailing bytes")
        return _decode_joined_encodings(
            buffer, start + joined_encodings_start_idx, end
        )


def _decode_joined_encodings(
    buffer: Bytes, start: int, end: int
) -> Sequence[Simple]:
    decoded_sequence = []

    item_start_idx = start
    while item_start_idx < end:
        encoded_item_length = _decode_item_length(buffer, item_start_idx, end)
        item_end_idx = item_start_idx + encoded_item_length
        if item_end_idx - 1 >= end:
            raise DecodingError("truncated")
        decoded_sequence.append(_decode(buffer, item_start_idx, item_end_idx))
        item_start_idx = item_end_idx

    return decoded_sequence


def _decode_item_length(buffer: Bytes, start: int, end: int) -> int:
    if end - start <= 0:
        raise DecodingError

    first_rlp_byte = buffer[start]

    # This is the length of the big endian representation of the length of
    # rlp encoded object byte stream.
    length_length = 0
    decoded_data_length = 0

    # This occurs only when the raw_data is a single byte whose value < 128
    if first_rlp_byte < 0x80:
        # We return 1 here, as the end formula
        # 1 + length_length + decoded_data_length would be invalid for
        # this case.
        return 1
    # This occurs only when the raw_data is a byte stream with length < 56
    # and doesn't fall into the above cases
    elif first_rlp_byte <= 0xB7:
        decoded_data_length = first_rlp_byte - 0x80
    # This occurs only when the raw_data is a byte stream and doesn't fall
    # into the above cases
    elif first_rlp_byte <= 0xBF:
        length_length = first_rlp_byte - 0xB7
        if length_length >= end - start:
            raise DecodingError("truncated")
        if buffer[start + 1] == 0:
            raise DecodingError
        decoded_data_length = int(
            Uint.from_be_bytes(buffer[start + 1 : start + 1 + length_length])
        )
    # This occurs only when the raw_data is a sequence of objects with
    # length(concatenation of encoding of each object) < 56
    elif first_rlp_byte <= 0xF7:
        decoded_data_length = first_rlp_byte - 0xC0
    # This occurs only when the raw_data is a sequence of objects and
    # doesn't fall into the above cases.
    else:
        assert first_rlp_byte <= 0xFF
        length_length = first_rlp_byte - 0xF7
        if length_length >= end - start:
            raise DecodingError("truncated")
        if buffer[start + 1] == 0:
            raise DecodingError
        decoded_data_length = int(
            Uint.from_be_bytes(buffer[start + 1 : start + 1 + length_length])
        )

    return 1 + length_length + decoded_data_length


Decoder: TypeAlias = Callable[[Simple], Extended]


class With:
    """
    When used with [`Annotated`][0], indicates that a value needs to be
    encoded/decoded using a custom function.

    [0]: https://docs.python.org/3/library/typing.html#typing.Annotated
    """

    def __init__(self, decoder: Decoder) -> None:
        self._decoder = decoder
