"""Blaze TDF wire format — binary codec.

The Blaze protocol (EA's 2011 online backend, "Blaze 3.15.08") serialises
tagged values ("TDF") into a compact binary form.  Every value is

    <3-byte tag><1-byte type><payload>

Values are encoded straight to bytes; nothing here searches them
with ``str.find``; this module works on real ``bytes`` and keeps the value
types intact, so a decoded packet is a plain Python structure.

Tag encoding
    Four printable characters are packed into 24 bits, 6 bits each, by
    subtracting 0x20 from each character.  Tags are conventionally
    space-padded to four characters ("GID " and not "GID").

Integer encoding
    Little-endian base-128 varint with a twist: the first byte carries only
    6 payload bits (the 7th bit is reserved as a sign flag that BF3 never
    uses), every following byte carries 7.  The high bit marks continuation.
"""

from __future__ import annotations

import struct
from enum import IntEnum
from functools import cache
from typing import Any

__all__ = [
    "TdfType",
    "encode_tag",
    "decode_tag",
    "encode_int",
    "decode_int",
    "Struct",
    "Union",
    "Blob",
    "Variable",
    "encode_tdf",
    "encode_pairs",
    "TdfReader",
    "decode_tdf_stream",
]

MAX_TAG_CHAR = 0x7F


class TdfType(IntEnum):
    INTEGER = 0x00
    STRING = 0x01
    BLOB = 0x02
    STRUCT = 0x03
    LIST = 0x04
    MAP = 0x05
    UNION = 0x06
    VARIABLE = 0x07
    PAIR = 0x08
    TRIPLE = 0x09
    FLOAT = 0x0A


# --------------------------------------------------------------------------
# tags
# --------------------------------------------------------------------------

@cache
def encode_tag(tag: str) -> bytes:
    """Pack a 4-character tag into 3 bytes (6 bits per character).

    The tag vocabulary is a few hundred fixed literals but every value in
    every packet carries one, so the packing is memoised.
    """
    if len(tag) < 4:
        tag = tag.ljust(4)
    elif len(tag) > 4:
        raise ValueError(f"tag too long: {tag!r}")
    value = 0
    for char in tag:
        code = ord(char)
        if code > MAX_TAG_CHAR:
            raise ValueError(f"non-ASCII tag character in {tag!r}")
        value = (value << 6) | ((code - 0x20) & 0x3F)
    return value.to_bytes(3, "big")


@cache
def decode_tag(raw: bytes) -> str:
    """Unpack 3 bytes into the 4-character tag they encode."""
    value = int.from_bytes(raw, "big")
    chars = [chr(((value >> shift) & 0x3F) + 0x20) for shift in (18, 12, 6, 0)]
    return "".join(chars)


# --------------------------------------------------------------------------
# integers
# --------------------------------------------------------------------------

class TdfError(ValueError):
    """Malformed TDF: the bytes do not describe a value that can be read.

    A ``ValueError``, so the dispatcher's existing catch-all still turns it
    into a failed request rather than a dropped process.
    """


#: A varint carries 6 bits in its first byte and 7 in each continuation, so
#: ten continuations reach 76 bits — past anything this protocol uses.  The
#: cap exists because the decoder is O(n^2) in the length of the run: without
#: it, one packet of 0xFF bytes builds a multi-megabyte integer and stalls the
#: event loop for every connection at once.
MAX_VARINT_CONTINUATIONS = 10

#: Structs, lists, maps, unions and variables all nest.  Nothing BF3 sends is
#: more than a handful deep; the limit is here so nesting cannot be driven to
#: a RecursionError from the wire.
MAX_NESTING_DEPTH = 32

#: The types that can hold other values, and so are the only ones that can
#: drive the nesting depth.
NESTING_TYPES = frozenset({0x03, 0x04, 0x05, 0x06, 0x07})  # struct/list/map/union/variable


def _append_int(out: bytearray, value: int) -> None:
    """Append a varint to ``out`` — the form used on every encode path."""
    if value < 0:
        raise ValueError("negative integers are not used by BF3 TDF")
    if value < 0x40:
        out.append(value)
        return
    out.append(0x80 | (value & 0x3F))
    value >>= 6
    while value >= 0x80:
        out.append(0x80 | (value & 0x7F))
        value >>= 7
    out.append(value)


def encode_int(value: int) -> bytes:
    """Encode a non-negative integer in Blaze's 6+7-bit varint form."""
    out = bytearray()
    _append_int(out, value)
    return bytes(out)


def decode_int(data: bytes, offset: int = 0) -> tuple[int, int]:
    """Decode a varint; returns ``(value, new_offset)``."""
    if offset >= len(data):
        raise TdfError("a varint starts past the end of the body")
    byte = data[offset]
    offset += 1
    value = byte & 0x3F
    if not byte & 0x80:
        return value, offset
    shift = 6
    for _ in range(MAX_VARINT_CONTINUATIONS):
        if offset >= len(data):
            raise TdfError("a varint runs past the end of the body")
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, offset
    raise TdfError("a varint carries more continuation bytes than any real "
                   "value needs")


# --------------------------------------------------------------------------
# value wrappers
# --------------------------------------------------------------------------

class Struct(dict):
    """A TDF struct: an ordered mapping of tag -> value."""

    __slots__ = ()


class Union:
    """A TDF union: one active member, identified by ``key`` (0-255).

    ``key`` 0x7F means "no member set", in which case ``value`` is ignored.
    """

    __slots__ = ("key", "value")

    def __init__(self, key: int, value: Any = None) -> None:
        self.key = key
        self.value = value

    def __repr__(self) -> str:
        return f"Union(key={self.key:#04x}, value={self.value!r})"

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Union)
            and other.key == self.key
            and other.value == self.value
        )


class Blob(bytes):
    """Raw byte blob (TDF type 0x02)."""

    __slots__ = ()


class Variable:
    """A TDF "variable" (type 0x07): an optionally-present typed value.

    On the wire: a present flag, and when set, the numeric TDF id of the
    payload followed by one tagged value.  BF3 uses it for the game report
    that the dedicated server submits at the end of a round.
    """

    __slots__ = ("tdf_id", "tag", "value")

    def __init__(self, tdf_id: int | None = None, tag: str = "", value: Any = None) -> None:
        self.tdf_id = tdf_id
        self.tag = tag
        self.value = value

    @property
    def present(self) -> bool:
        return self.tdf_id is not None

    def __repr__(self) -> str:
        if not self.present:
            return "Variable(absent)"
        return f"Variable(id={self.tdf_id}, {self.tag!r}={self.value!r})"

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Variable)
            and other.tdf_id == self.tdf_id
            and other.tag == self.tag
            and other.value == self.value
        )


# --------------------------------------------------------------------------
# encoding
# --------------------------------------------------------------------------

def _append_string(out: bytearray, value: str | bytes) -> None:
    # "surrogateescape" makes the round trip byte-exact: bytes that are not
    # valid UTF-8 (BF3 passes opaque keys through string fields) survive
    # decode/encode unchanged instead of turning into replacement characters.
    raw = value.encode("utf-8", "surrogateescape") if isinstance(value, str) else value
    _append_int(out, len(raw) + 1)
    out += raw
    out.append(0)


def _list_element_type(values: list) -> int:
    if not values:
        return TdfType.INTEGER
    first = values[0]
    # A union inside a list is written as a bare selector byte followed by the
    # member's fields inline (no "VALU" tag), but the list still advertises
    # its element type as struct.  BF3 uses this for HNET (host addresses).
    if isinstance(first, Union):
        return TdfType.STRUCT
    return _value_type(first)


def _encode_value(value: Any, out: bytearray) -> None:
    """Append the payload (no tag, no type byte) of ``value``."""
    if isinstance(value, bool):
        _append_int(out, 1 if value else 0)
    elif isinstance(value, int):
        _append_int(out, value)
    elif isinstance(value, Blob):
        _append_int(out, len(value))
        out += bytes(value)
    elif isinstance(value, (str, bytes)):
        _append_string(out, value)
    elif isinstance(value, Struct):
        for tag, item in value.items():
            _encode_tagged(tag, item, out)
        out += b"\x00"
    elif isinstance(value, Union):
        out.append(value.key & 0xFF)
        if value.key != 0x7F and value.value is not None:
            _encode_tagged("VALU", value.value, out)
    elif isinstance(value, Variable):
        if not value.present:
            out.append(0x00)
        else:
            out.append(0x01)
            _append_int(out, value.tdf_id)
            _encode_tagged(value.tag, value.value, out)
    elif isinstance(value, dict):  # plain dict -> map
        key_type, val_type = _map_types(value)
        out.append(key_type)
        out.append(val_type)
        _append_int(out, len(value))
        for key, item in value.items():
            _encode_bare(key, key_type, out)
            _encode_bare(item, val_type, out)
    elif isinstance(value, tuple):  # pair / triple: bare varints
        for item in value:
            _append_int(out, item)
    elif isinstance(value, list):
        element_type = _list_element_type(value)
        out.append(element_type)
        _append_int(out, len(value))
        for item in value:
            _encode_bare(item, element_type, out)
    elif isinstance(value, float):
        out += struct.pack("!f", value)
    else:
        raise TypeError(f"cannot encode {type(value).__name__}")


def _encode_bare(value: Any, tdf_type: int, out: bytearray) -> None:
    """Encode a list/map element, which carries no tag of its own."""
    if tdf_type == TdfType.INTEGER:
        _append_int(out, int(value))
    elif tdf_type == TdfType.STRING:
        _append_string(out, value)
    elif tdf_type == TdfType.STRUCT:
        if isinstance(value, Union):  # inline union member, see _list_element_type
            out.append(value.key & 0xFF)
            member = value.value or Struct()
            for tag, item in member.items():
                _encode_tagged(tag, item, out)
            out += b"\x00"
            return
        for tag, item in value.items():
            _encode_tagged(tag, item, out)
        out += b"\x00"
    elif tdf_type == TdfType.FLOAT:
        out += struct.pack("!f", value)
    else:
        _encode_value(value, out)


def _map_types(value: dict) -> tuple[int, int]:
    if not value:
        return TdfType.STRING, TdfType.STRING
    key = next(iter(value))
    key_type = TdfType.INTEGER if isinstance(key, int) else TdfType.STRING
    return key_type, _value_type(value[key])


def _value_type(value: Any) -> int:
    if isinstance(value, (bool, int)):   # bools ride along as integers
        return TdfType.INTEGER
    if isinstance(value, float):
        return TdfType.FLOAT
    if isinstance(value, Blob):
        return TdfType.BLOB
    if isinstance(value, (str, bytes)):
        return TdfType.STRING
    if isinstance(value, Struct):
        return TdfType.STRUCT
    if isinstance(value, Union):
        return TdfType.UNION
    if isinstance(value, Variable):
        return TdfType.VARIABLE
    if isinstance(value, dict):
        return TdfType.MAP
    if isinstance(value, tuple):
        if len(value) == 2:
            return TdfType.PAIR
        if len(value) == 3:
            return TdfType.TRIPLE
        raise TypeError(f"tuple of {len(value)} has no TDF type (expect 2 or 3)")
    if isinstance(value, list):
        return TdfType.LIST
    raise TypeError(f"cannot type {type(value).__name__}")


def _encode_tagged(tag: str, value: Any, out: bytearray) -> None:
    if isinstance(value, Raw):
        out += bytes(value)
        return
    out += encode_tag(tag)
    tdf_type = _value_type(value)
    out.append(tdf_type)
    if tdf_type == TdfType.FLOAT:
        out += struct.pack("!f", value)
        return
    _encode_value(value, out)


class Raw(bytes):
    """Pre-encoded bytes spliced into a packet verbatim.

    Used for the handful of structures kept as
    hex blobs and which no client ever inspects; keeping them as opaque
    bytes preserves byte-for-byte compatibility.
    """

    __slots__ = ()


def encode_tdf(tag: str, value: Any) -> bytes:
    out = bytearray()
    _encode_tagged(tag, value, out)
    return bytes(out)


def encode_pairs(pairs: dict[str, Any] | list[tuple[str, Any]]) -> bytes:
    """Encode an ordered collection of tagged values into a packet body.

    Blaze requires tags in ascending order within a struct; callers are
    expected to supply them already ordered (``dict`` keeps insertion order).
    """
    items = pairs.items() if isinstance(pairs, dict) else pairs
    out = bytearray()
    for tag, value in items:
        _encode_tagged(tag, value, out)
    return bytes(out)


# --------------------------------------------------------------------------
# decoding
# --------------------------------------------------------------------------

class TdfReader:
    """Sequential decoder for a TDF body."""

    def __init__(self, data: bytes, offset: int = 0) -> None:
        self.data = data
        self.offset = offset
        self._depth = 0

    @property
    def remaining(self) -> int:
        return len(self.data) - self.offset

    def _take(self, count: int) -> bytes:
        """The next ``count`` bytes, or an error if the body is shorter.

        Every fixed-size read goes through here.  Slicing past the end of a
        ``bytes`` yields a short result rather than raising, so reading
        directly would advance the cursor past the end and let decoding carry
        on against data that was never there.
        """
        if count > self.remaining:
            raise TdfError(f"body ends {count - self.remaining} byte(s) short "
                           f"of a {count}-byte value")
        raw = self.data[self.offset:self.offset + count]
        self.offset += count
        return raw

    def _read_count(self, what: str) -> int:
        """An element count, refused if it exceeds the bytes left to hold it.

        No element of any type occupies zero bytes, so a count larger than
        the remaining length cannot describe real data.  Without this a
        13-byte body can ask for 2**60 elements: the struct reader returns an
        empty struct at end-of-data without consuming anything, so the loop
        appends forever and the process runs out of memory.  That is not an
        exception, so nothing upstream can catch it.
        """
        count, self.offset = decode_int(self.data, self.offset)
        if count > self.remaining:
            raise TdfError(f"{what} of {count} elements in {self.remaining} "
                           f"remaining byte(s)")
        return count

    def read_tagged(self) -> tuple[str, Any] | None:
        """Read one tagged value; ``None`` at a struct terminator or EOF."""
        if self.remaining <= 0:
            return None
        data = self.data
        offset = self.offset
        if data[offset] == 0x00:  # struct terminator
            self.offset = offset + 1
            return None
        if offset + 4 > len(data):
            raise TdfError(f"body ends {offset + 4 - len(data)} byte(s) short "
                           f"of a tag header")
        self.offset = offset + 4
        return decode_tag(data[offset:offset + 3]), self.read_value(data[offset + 3])

    def read_value(self, tdf_type: int) -> Any:
        """Read one value, refusing input nested deeper than we ever send.

        Only the container types can recurse, and in a real body they are
        the minority — so everything else skips the depth bookkeeping rather
        than paying for a counter it could never move.
        """
        if tdf_type not in NESTING_TYPES:
            return self._read_value(tdf_type)
        self._depth += 1
        try:
            if self._depth > MAX_NESTING_DEPTH:
                raise TdfError(f"TDF nested deeper than {MAX_NESTING_DEPTH} levels")
            return self._read_value(tdf_type)
        finally:
            self._depth -= 1

    def _read_value(self, tdf_type: int) -> Any:
        if tdf_type == TdfType.INTEGER:
            value, self.offset = decode_int(self.data, self.offset)
            return value
        if tdf_type == TdfType.STRING:
            length, self.offset = decode_int(self.data, self.offset)
            raw = self._take(length)
            return raw.rstrip(b"\x00").decode("utf-8", "surrogateescape")
        if tdf_type == TdfType.BLOB:
            length, self.offset = decode_int(self.data, self.offset)
            return Blob(self._take(length))
        if tdf_type == TdfType.STRUCT:
            result = Struct()
            while True:
                item = self.read_tagged()
                if item is None:
                    break
                result[item[0]] = item[1]
            return result
        if tdf_type == TdfType.LIST:
            element_type = self._take(1)[0]
            count = self._read_count("list")
            values = []
            for _ in range(count):
                # A struct element starting with a byte too small to be a tag
                # is really a union member: selector, then the fields inline.
                if (
                    element_type == TdfType.STRUCT
                    and self.remaining > 0
                    and self.data[self.offset] < 0x20
                ):
                    key = self.data[self.offset]
                    self.offset += 1
                    values.append(Union(key, self.read_value(TdfType.STRUCT)))
                else:
                    values.append(self.read_value(element_type))
            return values
        if tdf_type == TdfType.MAP:
            key_type, val_type = self._take(2)
            count = self._read_count("map")
            result: dict[Any, Any] = {}
            for _ in range(count):
                key = self.read_value(key_type)
                result[key] = self.read_value(val_type)
            return result
        if tdf_type == TdfType.UNION:
            key = self._take(1)[0]
            if key == 0x7F:
                return Union(key)
            item = self.read_tagged()
            return Union(key, item[1] if item else None)
        if tdf_type == TdfType.VARIABLE:
            present = self._take(1)[0]
            if not present:
                return Variable()
            tdf_id, self.offset = decode_int(self.data, self.offset)
            item = self.read_tagged()
            return Variable(tdf_id, item[0] if item else "", item[1] if item else None)
        if tdf_type == TdfType.PAIR:
            first, self.offset = decode_int(self.data, self.offset)
            second, self.offset = decode_int(self.data, self.offset)
            return (first, second)
        if tdf_type == TdfType.TRIPLE:
            first, self.offset = decode_int(self.data, self.offset)
            second, self.offset = decode_int(self.data, self.offset)
            third, self.offset = decode_int(self.data, self.offset)
            return (first, second, third)
        if tdf_type == TdfType.FLOAT:
            return struct.unpack("!f", self._take(4))[0]
        raise TdfError(f"unknown TDF type {tdf_type:#04x} at offset {self.offset}")


def decode_tdf_stream(data: bytes) -> Struct:
    """Decode a full packet body into a :class:`Struct`."""
    reader = TdfReader(data)
    result = Struct()
    while reader.remaining > 0:
        item = reader.read_tagged()
        if item is None:
            continue
        result[item[0]] = item[1]
    return result
