"""Codec tests: TDF values, packet framing, and the SSLv3 primitives."""

from __future__ import annotations

import json

import pytest
from harness import CAPTURE

from blaze.packet import EXTENDED_SIZE_FLAG, MessageType, Packet, PacketStream, build
from blaze.sslv3 import Rc4, _ssl3_prf, load_pem_keypair
from blaze.tdf import (
    Blob,
    Struct,
    TdfError,
    TdfType,
    Union,
    Variable,
    decode_int,
    decode_tag,
    decode_tdf_stream,
    encode_int,
    encode_pairs,
    encode_tag,
)

# -- tags ------------------------------------------------------------------

@pytest.mark.parametrize("tag", ["GID ", "PID ", "IP  ", "USID", "ATTR", "VALU",
                                 "HNET", "EXIP", "A   ", "ZZZZ", "0000"])
def test_tag_round_trip(tag):
    assert decode_tag(encode_tag(tag)) == tag
    assert len(encode_tag(tag)) == 3


def test_tag_is_padded_to_four_characters():
    assert encode_tag("GID") == encode_tag("GID ")


def test_known_tag_encodings():
    # Verified against bytes the real client sent.
    assert encode_tag("HNET").hex() == "a2e974"
    assert encode_tag("EXIP").hex() == "978a70"
    assert encode_tag("ADDR").hex() == "864932"


# -- integers --------------------------------------------------------------

@pytest.mark.parametrize("value", [0, 1, 63, 64, 100, 127, 128, 255, 256, 1000,
                                   3659, 10041, 10071, 25200, 65535, 65536,
                                   1701729619, 3232238858, 4294967295, 2 ** 48])
def test_int_round_trip(value):
    encoded = encode_int(value)
    decoded, offset = decode_int(encoded)
    assert decoded == value
    assert offset == len(encoded)


def test_known_int_encodings():
    # 10041 is the client hub port as the real redirector encoded it.
    assert encode_int(10041).hex() == "b99c01"
    assert encode_int(10071).hex() == "979d01"
    assert encode_int(0).hex() == "00"


def test_negative_int_is_rejected():
    with pytest.raises(ValueError):
        encode_int(-1)


# -- values ----------------------------------------------------------------

def test_value_round_trips():
    values = {
        "INT ": 1234,
        "BOOL": True,
        "STR ": "hello world",
        "EMPT": "",
        "BLOB": Blob(b"\x00\x01\x02"),
        "STRU": Struct({"A   ": 1, "B   ": "two"}),
        "MAP ": {"key": "value", "other": "thing"},
        "IMAP": {1: 2, 3: 4},
        "LIST": [1, 2, 3],
        "SLST": ["a", "b"],
        "UNIO": Union(0x02, Struct({"X   ": 1})),
        "UNST": Union(0x7F),
        "PAIR": (1, 2),
        "TRIP": (1, 2, 3),
        "VAR ": Variable(42, "GAME", Struct({"Q   ": 7})),
        "VOID": Variable(),
    }
    decoded = decode_tdf_stream(encode_pairs(values))
    for tag, original in values.items():
        assert decoded[tag] == original, tag


def test_struct_list_with_union_elements():
    """HNET-style lists: a selector byte then the member's fields inline."""
    values = {"HNET": [Union(0x02, Struct({
        "EXIP": Struct({"IP  ": 3232238858, "PORT": 25200}),
        "INIP": Struct({"IP  ": 3232238858, "PORT": 25200}),
    }))]}
    encoded = encode_pairs(values)
    # element type is struct (0x03), then count, then the selector
    assert encoded[3:6] == bytes([0x04, 0x03, 0x01])
    assert encoded[6] == 0x02
    assert decode_tdf_stream(encoded) == values


def test_float_map_values_survive():
    values = {"STAT": {"c_kills": 51.2, "c_deaths": 3.0}}
    decoded = decode_tdf_stream(encode_pairs(values))
    assert decoded["STAT"]["c_kills"] == pytest.approx(51.2)


def test_no_state_leaks_between_packets():
    """Two packets built in sequence must not share map/array state.

    The original emulator kept these in mutable *class* attributes, so one
    connection's map entries leaked into another connection's packet.
    """
    first = build(0x0009, 0x000C, values={"SMAP": {"cust": "first"}})
    second = build(0x0009, 0x000C, values={"SMAP": {"cust": "second"}})
    assert b"second" not in first.encode()
    assert b"first" not in second.encode()
    assert dict(first.decoded["SMAP"]) == {"cust": "first"}
    assert dict(second.decoded["SMAP"]) == {"cust": "second"}


# -- packets ---------------------------------------------------------------

def test_packet_header_round_trip():
    packet = build(0x0004, 0x0009, msg_id=7, values={"GID ": 1, "JGS ": 0})
    (parsed,) = list(PacketStream().feed(packet.encode()))
    assert (parsed.component, parsed.command, parsed.msg_id) == (0x0004, 0x0009, 7)
    assert dict(parsed.decoded) == {"GID ": 1, "JGS ": 0}


def test_oversized_packet_uses_the_extension_field():
    big = build(0x0007, 0x0004, values={"DATA": "x" * 70000})
    encoded = big.encode()
    assert encoded[8:10] == bytes([0x10, 0x10])  # response | extended-size flag
    (parsed,) = list(PacketStream().feed(encoded))
    assert len(parsed.body) == len(big.body)


def test_stream_reassembles_split_and_coalesced_packets():
    packets = [build(0x0009, 0x0002, msg_id=index, values={"STIM": index})
               for index in range(5)]
    blob = b"".join(packet.encode() for packet in packets)
    stream = PacketStream()
    received = []
    for start in range(0, len(blob), 7):  # deliberately awkward chunking
        received.extend(stream.feed(blob[start:start + 7]))
    assert [packet.msg_id for packet in received] == [0, 1, 2, 3, 4]


def test_stream_rejects_absurd_lengths():
    stream = PacketStream(max_packet=1024)
    header = Packet(0x0009, 0x0002, msg_type=MessageType.RESPONSE | EXTENDED_SIZE_FLAG)
    raw = bytearray(header.encode())
    raw[0:2] = (0xFFFF).to_bytes(2, "big")
    raw += (0xFFFF).to_bytes(2, "big")
    with pytest.raises(ValueError):
        list(stream.feed(bytes(raw)))


def test_notification_has_no_message_id():
    packet = Packet.notification(0x0004, 0x0064, encode_pairs({"GID ": 1}))
    assert packet.msg_id == 0
    assert packet.msg_type == MessageType.NOTIFICATION


# -- SSLv3 -----------------------------------------------------------------

def test_rc4_matches_published_vector():
    # RFC 6229 test vector for the 40-bit key 0x0102030405.
    cipher = Rc4(bytes.fromhex("0102030405"))
    assert cipher.crypt(bytes(16)).hex() == "b2396305f03dc027ccc3524a0a1118a8"


def test_certificate_loads_and_decrypts(tmp_path):
    from blaze.selfsign import write_self_signed

    path = tmp_path / "redirector.pem"
    write_self_signed(path)
    cert, key = load_pem_keypair(path)
    assert cert[:1] == b"\x30"  # DER SEQUENCE
    secret = b"\x03\x00" + bytes(range(46))
    padded = (b"\x00\x02" + b"\xff" * (key.size - len(secret) - 3)
              + b"\x00" + secret)
    ciphertext = pow(int.from_bytes(padded, "big"), key.e, key.n)
    assert key.decrypt(ciphertext.to_bytes(key.size, "big")) == secret


def test_ssl3_key_expansion_is_deterministic():
    block = _ssl3_prf(b"secret", b"seed" * 8, 72)
    assert len(block) == 72
    assert block == _ssl3_prf(b"secret", b"seed" * 8, 72)


# -- capture-based fidelity ------------------------------------------------

def test_codec_reproduces_recorded_traffic():
    """Decode then re-encode every recorded packet and compare bytes.

    A handful of packets built by the *original* emulator omit the trailing
    terminator of the last struct (or add a stray one at the very end); the
    game accepts both, so that single byte is tolerated here.
    """
    with open(CAPTURE) as capture:
        records = [json.loads(line) for line in capture]
    total = exact = tolerated = 0
    problems = []
    for hub in ("server", "client"):
        for direction in ("c2s", "s2c"):
            data = b"".join(
                bytes.fromhex(record["hex"]) for record in records
                if record["hub"] == hub and record["dir"] == direction and record["hex"]
            )
            for packet in PacketStream().feed(data):
                total += 1
                body = encode_pairs(decode_tdf_stream(packet.body))
                if body == packet.body:
                    exact += 1
                elif body in (packet.body + b"\x00", packet.body[:-1]):
                    tolerated += 1
                else:
                    problems.append(
                        f"{hub}/{direction} {packet.component:#06x}/{packet.command:#06x}"
                    )
    assert total > 100, "capture looks truncated"
    assert not problems, f"{len(problems)} packets differ: {problems[:5]}"
    assert exact >= total - tolerated


# -- what the decoder refuses ------------------------------------------------
#
# Nothing in a body may be believed past the bytes that are actually there.
# The two counts below are not merely malformed input: a count and a varint
# length drive an allocation and an arithmetic loop, neither of which is an
# exception, so the dispatcher's catch-all cannot turn them into a failed
# request.  Unbounded, they take the process down with every player on it.

def _tagged(tdf_type: int, payload: bytes = b"") -> bytes:
    return encode_tag("TEST") + bytes([tdf_type]) + payload


def test_a_list_cannot_claim_more_elements_than_there_are_bytes():
    """An 8-byte body used to build a million objects, a 13-byte one 2**60.

    A list of structs is the shape that does it: at end of data the struct
    reader returns an empty struct without consuming a byte and without
    raising, so every iteration of the count appends another one.
    """
    body = _tagged(TdfType.LIST, bytes([TdfType.STRUCT]) + encode_int(1_000_000))
    assert len(body) <= 16
    with pytest.raises(TdfError, match="1000000 elements"):
        decode_tdf_stream(body)


def test_a_map_cannot_claim_more_entries_than_there_are_bytes():
    body = _tagged(TdfType.MAP,
                   bytes([TdfType.INTEGER, TdfType.INTEGER]) + encode_int(2 ** 40))
    with pytest.raises(TdfError):
        decode_tdf_stream(body)


def test_a_varint_run_is_cut_off_long_before_it_gets_expensive():
    """Decoding is quadratic in the run length, and the packet limit is 8 MiB.

    Left uncapped, one in-spec packet of continuation bytes builds a
    multi-megabyte integer and blocks the event loop for minutes.
    """
    with pytest.raises(TdfError, match="continuation"):
        decode_tdf_stream(_tagged(TdfType.INTEGER, b"\xff" * 50_000))


def test_a_string_longer_than_the_body_is_refused_not_truncated():
    """It used to decode to whatever happened to be left, cursor past the end.

    No error, a silently shortened value, and every later field skipped —
    the handler then acts on data that was never validated.
    """
    body = _tagged(TdfType.STRING, encode_int(1_000_000) + b"hi")
    with pytest.raises(TdfError, match="short"):
        decode_tdf_stream(body)


def test_nesting_is_capped_before_the_interpreter_runs_out_of_stack():
    body = encode_tag("TEST") + bytes([TdfType.STRUCT]) + \
        (encode_tag("N   ") + bytes([TdfType.STRUCT])) * 200
    with pytest.raises(TdfError, match="nested deeper"):
        decode_tdf_stream(body)


def test_a_body_ending_inside_a_tag_header_is_refused():
    with pytest.raises(TdfError, match="short"):
        decode_tdf_stream(encode_tag("TES")[:3])


@pytest.mark.parametrize("payload", [b"", b"\xff", b"\xff\xff\xff"])
def test_a_varint_that_runs_off_the_end_is_refused(payload):
    with pytest.raises(TdfError):
        decode_int(payload)


def test_valid_bodies_still_decode_unchanged():
    """The bounds must not cost anything a real packet relies on."""
    body = encode_pairs({
        "GID ": 7,
        "NAME": "patrick",
        "BLOB": Blob(b"\x00\x01\x02"),
        "LIST": [1, 2, 3],
        "STRC": Struct({"A   ": 1, "B   ": "two"}),
    })
    assert decode_tdf_stream(body) == {
        "GID ": 7, "NAME": "patrick", "BLOB": Blob(b"\x00\x01\x02"),
        "LIST": [1, 2, 3], "STRC": {"A   ": 1, "B   ": "two"},
    }
