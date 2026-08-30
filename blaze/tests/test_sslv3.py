"""SSL 3.0 layer: known-answer vectors, and a handshake with a real client.

The rest of the backend is checked against a recorded session, but the
recording is of *decrypted* traffic — nothing in it exercises this module.
So the cipher is pinned to published RC4 vectors, the MAC and key expansion
to the formulas in RFC 6101 written out here independently, and the whole
thing to a client that does its own key derivation.

That last part is what matters.  A server talking to itself agrees with
itself however it splits the key block: only a peer that derives the halves
separately, and writes with the one the server reads with, can tell a
correct split from a mirrored one.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import struct
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from blaze.selfsign import write_self_signed
from blaze.sslv3 import (
    CIPHER_RSA_RC4_128_MD5,
    CIPHER_RSA_RC4_128_SHA,
    CONTENT_APPLICATION_DATA,
    CONTENT_CHANGE_CIPHER_SPEC,
    CONTENT_HANDSHAKE,
    HS_CERTIFICATE,
    HS_CLIENT_HELLO,
    HS_CLIENT_KEY_EXCHANGE,
    HS_FINISHED,
    HS_SERVER_HELLO,
    HS_SERVER_HELLO_DONE,
    SENDER_CLIENT,
    SENDER_SERVER,
    SSL3_VERSION,
    Rc4,
    SSLv3Server,
    _ssl3_finished,
    _ssl3_mac,
    _ssl3_prf,
    load_pem_keypair,
)


@pytest.fixture(scope="module")
def cert(tmp_path_factory) -> Path:
    """A certificate made the way a real deployment makes its own."""
    path = tmp_path_factory.mktemp("certs") / "redirector.pem"
    write_self_signed(path)
    return path


# -- the cipher, against published vectors ----------------------------------

@pytest.mark.parametrize("key,plaintext,expected", [
    (b"Key", b"Plaintext", "bbf316e8d940af0ad3"),
    (b"Wiki", b"pedia", "1021bf0420"),
    (b"Secret", b"Attack at dawn", "45a01f645fc35b383552544b9bf5"),
])
def test_rc4_matches_the_published_vectors(key, plaintext, expected):
    """RC4 test vectors that long predate this code."""
    assert Rc4(key).crypt(plaintext).hex() == expected


def test_rc4_keystream_is_continuous_across_calls():
    """One cipher per direction, used record after record.

    Restarting the keystream per record — the easy mistake — would make the
    second record decrypt to garbage at the peer.
    """
    together = Rc4(b"Key").crypt(b"Plaintext")
    piecemeal = Rc4(b"Key")
    assert piecemeal.crypt(b"Plain") + piecemeal.crypt(b"text") == together


# -- MAC and key expansion, against the formulas in RFC 6101 ----------------

def reference_mac(secret: bytes, seq: int, content_type: int, payload: bytes,
                  hash_name: str) -> bytes:
    """RFC 6101 6.2.3.1, written out here rather than imported.

        hash(secret + pad_2 + hash(secret + pad_1 + seq + type + length + data))

    pad_1/pad_2 are 0x36/0x5c repeated 48 times for MD5 and 40 for SHA-1.
    """
    factory = hashlib.md5 if hash_name == "md5" else hashlib.sha1
    repeat = 48 if hash_name == "md5" else 40
    pad_1, pad_2 = b"\x36" * repeat, b"\x5c" * repeat
    header = struct.pack("!Q", seq) + bytes([content_type]) + struct.pack("!H", len(payload))
    inner = factory(secret + pad_1 + header + payload).digest()
    return factory(secret + pad_2 + inner).digest()


@pytest.mark.parametrize("hash_name,mac_len", [("md5", 16), ("sha1", 20)])
def test_record_mac_follows_the_specification(hash_name, mac_len):
    secret = bytes(range(mac_len))
    for seq in (0, 1, 2**32, 2**40 - 1):
        digest = _ssl3_mac(secret, seq, CONTENT_APPLICATION_DATA, b"hello", hash_name)
        assert digest == reference_mac(secret, seq, CONTENT_APPLICATION_DATA,
                                       b"hello", hash_name)
        assert len(digest) == mac_len


def test_the_mac_covers_the_sequence_number():
    """Replaying a record under a different sequence number must not verify.

    The sequence number is never transmitted, so leaving it out of the MAC
    goes unnoticed until someone replays a record.
    """
    secret = bytes(range(20))
    first = _ssl3_mac(secret, 0, CONTENT_APPLICATION_DATA, b"hello", "sha1")
    second = _ssl3_mac(secret, 1, CONTENT_APPLICATION_DATA, b"hello", "sha1")
    assert first != second


def test_the_mac_covers_the_content_type():
    secret = bytes(range(20))
    as_data = _ssl3_mac(secret, 0, CONTENT_APPLICATION_DATA, b"x", "sha1")
    as_handshake = _ssl3_mac(secret, 0, CONTENT_HANDSHAKE, b"x", "sha1")
    assert as_data != as_handshake


def reference_prf(secret: bytes, seed: bytes, length: int) -> bytes:
    """RFC 6101 6.2.2, written out here: 'A', 'BB', 'CCC', ... salts."""
    out = b""
    letter = 0
    while len(out) < length:
        letter += 1
        salt = bytes([ord("A") + letter - 1]) * letter
        out += hashlib.md5(secret + hashlib.sha1(salt + secret + seed).digest()).digest()
    return out[:length]


def test_key_expansion_follows_the_specification():
    secret, seed = bytes(range(48)), bytes(range(64))
    for length in (16, 48, 72, 104):
        assert _ssl3_prf(secret, seed, length) == reference_prf(secret, seed, length)


def test_finished_differs_by_sender():
    """Client and server sign the same transcript with different labels."""
    master, log = bytes(range(48)), b"transcript"
    assert (_ssl3_finished(master, log, SENDER_CLIENT)
            != _ssl3_finished(master, log, SENDER_SERVER))
    assert len(_ssl3_finished(master, log, SENDER_CLIENT)) == 16 + 20


# -- a client that derives its own keys -------------------------------------

class ReferenceClient:
    """Enough of an SSLv3 client to complete a handshake and talk.

    Deliberately not sharing the server's derivation: it computes the key
    block itself and takes the *client* halves to write with and the
    *server* halves to read with.  If the server split the block the other
    way round, nothing here would verify.
    """

    def __init__(self, reader, writer, cipher: int, cert: Path) -> None:
        self._reader, self._writer = reader, writer
        self._cert = cert
        self._cipher = cipher
        self._hash = "sha1" if cipher == CIPHER_RSA_RC4_128_SHA else "md5"
        self._mac_len = 20 if self._hash == "sha1" else 16
        self._log = bytearray()
        self._read_cipher = self._write_cipher = None
        self._read_mac = self._write_mac = b""
        self._read_seq = self._write_seq = 0

    async def _read_record(self):
        header = await self._reader.readexactly(5)
        payload = await self._reader.readexactly(struct.unpack("!H", header[3:5])[0])
        if self._read_cipher is not None:
            plain = self._read_cipher.crypt(payload)
            body, mac = plain[:-self._mac_len], plain[-self._mac_len:]
            expected = reference_mac(self._read_mac, self._read_seq, header[0],
                                     body, self._hash)
            assert mac == expected, "server record failed its MAC"
            self._read_seq += 1
            payload = body
        return header[0], payload

    def _write_record(self, content_type: int, payload: bytes) -> None:
        if self._write_cipher is not None:
            mac = reference_mac(self._write_mac, self._write_seq, content_type,
                                payload, self._hash)
            self._write_seq += 1
            payload = self._write_cipher.crypt(payload + mac)
        self._writer.write(bytes([content_type, *SSL3_VERSION])
                           + struct.pack("!H", len(payload)) + payload)

    def _write_handshake(self, msg_type: int, body: bytes) -> None:
        message = bytes([msg_type]) + len(body).to_bytes(3, "big") + body
        self._log += message
        self._write_record(CONTENT_HANDSHAKE, message)

    async def _read_handshake(self) -> tuple[int, bytes]:
        content_type, payload = await self._read_record()
        assert content_type == CONTENT_HANDSHAKE
        self._log += payload
        return payload[0], payload[4:]

    async def handshake(self) -> None:
        client_random = os.urandom(32)
        self._write_handshake(
            HS_CLIENT_HELLO,
            bytes(SSL3_VERSION) + client_random + b"\x00"
            + struct.pack("!H", 2) + struct.pack("!H", self._cipher)
            + b"\x01\x00")
        await self._writer.drain()

        msg_type, body = await self._read_handshake()
        assert msg_type == HS_SERVER_HELLO
        server_random = body[2:34]
        assert struct.unpack("!H", body[35:37])[0] == self._cipher

        msg_type, _ = await self._read_handshake()
        assert msg_type == HS_CERTIFICATE
        msg_type, _ = await self._read_handshake()
        assert msg_type == HS_SERVER_HELLO_DONE

        # RSA key exchange.  The public key comes from the same PEM the
        # server presents, so this is a real encrypt/decrypt round trip.
        _, key = load_pem_keypair(self._cert)
        premaster = bytes(SSL3_VERSION) + os.urandom(46)
        padding = bytearray()
        while len(padding) < key.size - len(premaster) - 3:
            padding += bytes(b for b in os.urandom(16) if b)
        padding = bytes(padding[:key.size - len(premaster) - 3])
        block = b"\x00\x02" + padding + b"\x00" + premaster
        encrypted = pow(int.from_bytes(block, "big"), key.e,
                        key.n).to_bytes(key.size, "big")
        self._write_handshake(HS_CLIENT_KEY_EXCHANGE, encrypted)

        master = reference_prf(premaster, client_random + server_random, 48)
        block = reference_prf(master, server_random + client_random,
                              2 * self._mac_len + 32)
        mac_len = self._mac_len
        client_mac, server_mac = block[:mac_len], block[mac_len:2 * mac_len]
        client_key = block[2 * mac_len:2 * mac_len + 16]
        server_key = block[2 * mac_len + 16:2 * mac_len + 32]

        self._write_record(CONTENT_CHANGE_CIPHER_SPEC, b"\x01")
        self._write_cipher, self._write_mac, self._write_seq = Rc4(client_key), client_mac, 0
        self._write_handshake(HS_FINISHED,
                              _ssl3_finished(master, bytes(self._log), SENDER_CLIENT))
        await self._writer.drain()

        content_type, _ = await self._read_record()
        assert content_type == CONTENT_CHANGE_CIPHER_SPEC
        self._read_cipher, self._read_mac, self._read_seq = Rc4(server_key), server_mac, 0
        expected = _ssl3_finished(master, bytes(self._log), SENDER_SERVER)
        msg_type, body = await self._read_handshake()
        assert msg_type == HS_FINISHED
        assert body == expected, "server Finished did not verify"

    def write(self, data: bytes) -> None:
        self._write_record(CONTENT_APPLICATION_DATA, data)

    async def read(self) -> bytes:
        content_type, payload = await self._read_record()
        assert content_type == CONTENT_APPLICATION_DATA
        return payload


async def _exchange(cipher: int, payloads: list[bytes], cert: Path) -> list[bytes]:
    """Run one handshake and echo ``payloads`` back through the server."""
    seen: list[bytes] = []

    async def handler(connection, _peer):
        for _ in payloads:
            chunk = await connection.read()
            seen.append(chunk)
            connection.write(b"re: " + chunk)
            await connection.drain()

    server = SSLv3Server(cert, handler)
    listener = await server.start("127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        client = ReferenceClient(reader, writer, cipher, cert)
        await client.handshake()
        replies = []
        for payload in payloads:
            client.write(payload)
            await writer.drain()
            replies.append(await client.read())
        writer.close()
        return replies
    finally:
        listener.close()
        await listener.wait_closed()


@pytest.mark.parametrize("cipher", [CIPHER_RSA_RC4_128_SHA, CIPHER_RSA_RC4_128_MD5])
def test_a_client_deriving_its_own_keys_completes_the_handshake(cipher, cert):
    """Both cipher suites BF3 offers, end to end.

    Covers the whole chain at once: RSA decrypt of the premaster, the master
    secret, the key block and how it is cut up, the Finished transcripts in
    both directions, and the record layer under encryption.
    """
    replies = asyncio.run(_exchange(cipher, [b"hello"], cert))
    assert replies == [b"re: hello"]


def test_several_records_keep_the_keystream_and_sequence_in_step(cert):
    """Sequence numbers and RC4 state have to advance together on both ends.

    One handshake, several records each way: a MAC that forgot to count, or
    a cipher restarted per record, survives the first exchange and fails
    here.
    """
    payloads = [b"one", b"two", b"three", b"x" * 5000]
    replies = asyncio.run(_exchange(CIPHER_RSA_RC4_128_SHA, payloads, cert))
    assert replies == [b"re: " + payload for payload in payloads]


# -- the certificate we generate --------------------------------------------

def test_a_generated_certificate_is_well_formed(tmp_path):
    """DER that parses, a key that matches it, and a usable private half."""
    path = tmp_path / "redirector.pem"
    write_self_signed(path)

    cert_der, key = load_pem_keypair(path)
    assert cert_der[:1] == b"\x30"                      # SEQUENCE
    assert key.n.bit_length() == 1024
    assert key.e == 65537
    # the modulus in the certificate is the one we hold the private half of
    assert key.n.to_bytes(128, "big") in cert_der
    secret = bytes(SSL3_VERSION) + bytes(range(46))
    padded = b"\x00\x02" + b"\xab" * (key.size - len(secret) - 3) + b"\x00" + secret
    ciphertext = pow(int.from_bytes(padded, "big"), key.e, key.n)
    assert key.decrypt(ciphertext.to_bytes(key.size, "big")) == secret


def test_the_certificate_is_signed_with_sha1_not_sha256():
    """The one property the game actually checks.

    DirtySDK 8.14 rejects a SHA-256 signature, and reports it as a failed
    connection rather than as an unsupported algorithm — so nothing about
    the symptom points at this.
    """
    from blaze.selfsign import OID_SHA1_WITH_RSA, _certificate, _generate_key

    key = _generate_key(1024)
    der = _certificate(key, "test", datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert OID_SHA1_WITH_RSA in der
    sha256_with_rsa = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x01, 0x0B])
    assert sha256_with_rsa not in der


@pytest.mark.parametrize("year,tag,label", [
    (2049, 0x17, "UTCTime"),
    (2050, 0x18, "GeneralizedTime"),
])
def test_dates_past_2049_switch_to_generalized_time(year, tag, label):
    """UTCTime's two-digit year reads 50 as 1950.

    A thirty-year certificate written as UTCTime expires in the 1950s, and
    every parser then calls it expired — which reads like a rejected
    certificate rather than a broken date.
    """
    from blaze.selfsign import _time

    encoded = _time(datetime(year, 6, 1, 12, 0, 0, tzinfo=timezone.utc))
    assert encoded[0] == tag, f"{year} should be {label}"


def _validity(cert_der: bytes) -> tuple[datetime, datetime]:
    """notBefore/notAfter, decoded the way any X.509 parser would.

    Times appear nowhere else in a certificate this minimal, so finding the
    two Time values is enough — and reading them back is the only way to
    catch a date that encodes to something other than what was meant.
    """
    times = []
    index = 0
    while index < len(cert_der) - 1:
        tag, length = cert_der[index], cert_der[index + 1]
        if tag in (0x17, 0x18) and length < 0x80:
            text = cert_der[index + 2:index + 2 + length].decode("ascii", "replace")
            if text.endswith("Z"):
                pattern = "%y%m%d%H%M%SZ" if tag == 0x17 else "%Y%m%d%H%M%SZ"
                with suppress(ValueError):
                    times.append(datetime.strptime(text, pattern)
                                 .replace(tzinfo=timezone.utc))
        index += 1
    assert len(times) == 2, f"expected notBefore and notAfter, got {times}"
    return times[0], times[1]


def test_the_certificate_is_valid_now_and_for_years(tmp_path):
    """Read the dates back, rather than trusting how they were written.

    The first attempt at this encoded a 2056 expiry as UTCTime, where the
    two-digit year made it 1956: every parser called the certificate expired
    the moment it was made.
    """
    path = tmp_path / "redirector.pem"
    write_self_signed(path)
    not_before, not_after = _validity(load_pem_keypair(path)[0])

    now = datetime.now(timezone.utc)
    assert not_before <= now < not_after
    assert not_after - now > timedelta(days=365 * 20)


def test_every_deployment_gets_its_own_key(tmp_path):
    """Generated, not shipped: two installations must not share a key."""
    first, second = tmp_path / "a.pem", tmp_path / "b.pem"
    write_self_signed(first)
    write_self_signed(second)
    assert first.read_bytes() != second.read_bytes()
    assert load_pem_keypair(first)[1].n != load_pem_keypair(second)[1].n


def test_the_private_key_is_not_world_readable(tmp_path):
    path = tmp_path / "redirector.pem"
    write_self_signed(path)
    assert path.stat().st_mode & 0o077 == 0


def test_a_generated_certificate_completes_a_real_handshake(tmp_path):
    """The point of all of it: our own certificate, a client that checks."""
    path = tmp_path / "redirector.pem"
    write_self_signed(path)
    assert asyncio.run(_exchange(CIPHER_RSA_RC4_128_SHA, [b"ping"], path)) == [b"re: ping"]


# -- what a connection that never handshakes is logged as --------------------

def _client_hello(cipher: int = CIPHER_RSA_RC4_128_SHA) -> bytes:
    """One well-formed ClientHello record, laid out as the client sends it."""
    body = (bytes(SSL3_VERSION) + os.urandom(32) + b"\x00"
            + struct.pack("!H", 2) + struct.pack("!H", cipher) + b"\x01\x00")
    message = bytes([HS_CLIENT_HELLO]) + len(body).to_bytes(3, "big") + body
    return (bytes([CONTENT_HANDSHAKE, *SSL3_VERSION])
            + struct.pack("!H", len(message)) + message)


async def _dropped(cert: Path, records: list, payload: bytes = b"",
                   drain_reply: bool = False) -> None:
    """Open a connection to a live redirector, send ``payload``, drop it.

    ``drain_reply`` reads whatever the server writes back and waits for it to
    go quiet before closing.  Without that the close can land while the
    server is still writing, and it sees a reset rather than the clean
    end-of-file the case under test is about.

    Waits for the server task to notice the close and log, because that
    happens after the client is already gone.
    """
    async def handler(connection, peer):  # pragma: no cover - never reached
        raise AssertionError("a handshake completed that should not have")

    server = SSLv3Server(cert, handler)
    listener = await server.start("127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        if payload:
            writer.write(payload)
            await writer.drain()
        if drain_reply:
            while True:
                try:
                    chunk = await asyncio.wait_for(reader.read(4096), 0.25)
                except (asyncio.TimeoutError, ConnectionError):
                    break
                if not chunk:
                    break
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()
        for _ in range(400):
            if records:
                return
            await asyncio.sleep(0.005)
    finally:
        listener.close()
        await listener.wait_closed()


def test_a_port_probe_is_not_logged_as_a_failed_handshake(cert, caplog):
    """Connect, send nothing, close — which is what a readiness check does.

    ``wait_tcp`` in ``wine/entrypoint.sh`` opens ``/dev/tcp`` on the
    redirector port and drops it, so this used to put a warning about a
    failed SSLv3 handshake in the log on every single start, which reads as
    a broken redirector when nothing is wrong.
    """
    caplog.set_level(logging.DEBUG, logger="blaze.sslv3")
    asyncio.run(_dropped(cert, caplog.records))

    assert [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_truncated_record_header_is_still_a_warning(cert, caplog):
    """Bytes that arrived and then stopped are a real failure, not a probe.

    Same exception type as the probe — the difference is that this one sent
    something first, so the partial read is not empty.
    """
    caplog.set_level(logging.DEBUG, logger="blaze.sslv3")
    asyncio.run(_dropped(cert, caplog.records, payload=b"\x16\x03"))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "handshake" in warnings[0].getMessage()


def test_a_record_that_is_not_a_client_hello_is_still_a_warning(cert, caplog):
    """A whole record read, and the wrong one: nothing probe-like about it."""
    caplog.set_level(logging.DEBUG, logger="blaze.sslv3")
    # application data, length 1 — a complete record, just not a ClientHello.
    asyncio.run(_dropped(cert, caplog.records, payload=b"\x17\x03\x00\x00\x01\x00"))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "expected ClientHello" in warnings[0].getMessage()


def test_a_client_that_leaves_mid_handshake_is_still_a_warning(cert, caplog):
    """A ClientHello, then nothing — the same empty read as a port probe.

    The exception is identical to the probe's, down to the empty partial
    read: all that separates them is that a record had already come off the
    wire, which is the whole reason the connection remembers that it did.
    This peer really did start a handshake and abandon it, so it is worth a
    line.
    """
    caplog.set_level(logging.DEBUG, logger="blaze.sslv3")
    asyncio.run(_dropped(cert, caplog.records, payload=_client_hello(),
                         drain_reply=True))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "handshake" in warnings[0].getMessage()


# -- what a hostile or clumsy peer gets ------------------------------------

def test_a_malformed_client_hello_does_not_escape_the_handler(cert, caplog):
    """The hello is parsed by indexing into whatever arrived.

    A short record therefore raises IndexError or struct.error, neither of
    which the handler used to catch: they escaped into asyncio's unhandled
    exception path, which prints a full traceback per connection. Six bytes
    in, kilobytes of log out.
    """
    caplog.set_level(logging.DEBUG, logger="blaze.sslv3")
    # a ClientHello record whose body stops before the version
    asyncio.run(_dropped(cert, caplog.records,
                         payload=b"\x16\x03\x00\x00\x05\x01\x00\x00\x01\x03"))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "handshake" in warnings[0].getMessage()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_silent_connection_is_dropped_instead_of_held_forever(cert, caplog, monkeypatch):
    """Every read is a bare await, so without a deadline a peer that connects
    and says nothing holds the socket until the process runs out of them."""
    monkeypatch.setattr("blaze.sslv3.HANDSHAKE_TIMEOUT", 0.05)
    caplog.set_level(logging.DEBUG, logger="blaze.sslv3")

    async def hold() -> float:
        async def handler(connection, peer):  # pragma: no cover
            raise AssertionError("no handshake should complete")
        server = SSLv3Server(cert, handler)
        listener = await server.start("127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        try:
            started = asyncio.get_running_loop().time()
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"\x16\x03")          # start a record, then go quiet
            await writer.drain()
            await reader.read()                # returns when the server gives up
            return asyncio.get_running_loop().time() - started
        finally:
            listener.close()
            await listener.wait_closed()

    elapsed = asyncio.run(hold())
    assert elapsed < 5, "the server never dropped a silent peer"
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


def test_the_key_file_is_not_written_through_a_planted_temp_file(tmp_path):
    """touch() leaves an existing file's mode alone and follows symlinks.

    A pre-placed world-readable redirector.tmp used to decide the mode of
    the private key that replaced it.
    """
    target = tmp_path / "redirector.pem"
    planted = tmp_path / "redirector.tmp"
    planted.write_text("planted")
    planted.chmod(0o666)

    write_self_signed(target)

    assert target.stat().st_mode & 0o777 == 0o600
    assert "PRIVATE KEY" in target.read_text()
    assert not planted.exists()


def test_primes_that_would_make_the_exponent_uninvertible_are_rejected():
    """The guard used to test `candidate % e`, which never fires.

    A prime this size is not divisible by 65537, so the check rejected
    nothing and roughly one key in 32768 reached pow(e, -1, lam) with a
    common factor and died there, crashing first-run startup.
    """
    from blaze.selfsign import PUBLIC_EXPONENT, _generate_key

    # A key generated the normal way must always have an invertible exponent.
    key = _generate_key(256)
    for prime in (key["p"], key["q"]):
        assert (prime - 1) % PUBLIC_EXPONENT != 0
        assert math.gcd(PUBLIC_EXPONENT, prime - 1) == 1
