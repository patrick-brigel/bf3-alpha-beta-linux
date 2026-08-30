"""A minimal SSL 3.0 server, implemented from scratch.

Why this exists
    The 2011 Battlefield 3 client contacts the redirector over **SSL 3.0**
    and offers exactly two cipher suites: ``TLS_RSA_WITH_RC4_128_SHA``
    (0x0005) and ``TLS_RSA_WITH_RC4_128_MD5`` (0x0004).  Both the protocol
    and the cipher were removed from OpenSSL years ago, so ``ssl`` on any
    current system simply cannot serve this client.  Rather than shipping a
    vintage OpenSSL (a large, unpatched attack surface) this module speaks
    the handshake directly: RSA key exchange, RC4 stream cipher and the
    SSLv3 MAC, all in a few hundred lines of pure Python.

Scope and security
    This implements only what the game needs: server side, RSA key exchange,
    no client certificates, no session resumption, no renegotiation, no
    extensions.  SSLv3 with RC4 is **cryptographically broken** (POODLE,
    RC4 biases).  That is inherent to the client being emulated: it is a
    LAN game backend, the "secrets" exchanged are a lobby address and a
    made-up session key, and the listener should stay on a trusted network.
    Nothing here is suitable for protecting anything real.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import struct
from contextlib import suppress
from dataclasses import dataclass

__all__ = ["SSLv3Error", "RsaKey", "load_pem_keypair", "SSLv3Server", "SSLv3Connection"]

SSL3_VERSION = (3, 0)

CONTENT_CHANGE_CIPHER_SPEC = 20
CONTENT_ALERT = 21
CONTENT_HANDSHAKE = 22
CONTENT_APPLICATION_DATA = 23

HS_CLIENT_HELLO = 1
HS_SERVER_HELLO = 2
HS_CERTIFICATE = 11
HS_SERVER_HELLO_DONE = 14
HS_CLIENT_KEY_EXCHANGE = 16
HS_FINISHED = 20

CIPHER_RSA_RC4_128_MD5 = 0x0004
CIPHER_RSA_RC4_128_SHA = 0x0005

SENDER_CLIENT = b"\x43\x4c\x4e\x54"
SENDER_SERVER = b"\x53\x52\x56\x52"

PAD1_MD5 = b"\x36" * 48
PAD2_MD5 = b"\x5c" * 48
PAD1_SHA = b"\x36" * 40
PAD2_SHA = b"\x5c" * 40


log = logging.getLogger(__name__)


class SSLv3Error(Exception):
    """Handshake or record-layer failure."""


# --------------------------------------------------------------------------
# minimal ASN.1 / PEM handling  (avoids a cryptography dependency)
# --------------------------------------------------------------------------

def _der_read_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    tag = data[offset]
    offset += 1
    length = data[offset]
    offset += 1
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[offset:offset + count], "big")
        offset += count
    return tag, data[offset:offset + length], offset + length


def _der_ints(sequence: bytes) -> list[int]:
    values: list[int] = []
    offset = 0
    while offset < len(sequence):
        tag, payload, offset = _der_read_tlv(sequence, offset)
        if tag == 0x02:  # INTEGER
            values.append(int.from_bytes(payload, "big"))
    return values


@dataclass(slots=True)
class RsaKey:
    """An RSA private key, used only for the SSLv3 key-exchange decrypt."""

    n: int
    e: int
    d: int

    @property
    def size(self) -> int:
        return (self.n.bit_length() + 7) // 8

    def decrypt(self, ciphertext: bytes) -> bytes | None:
        """Raw RSA decrypt and PKCS#1 v1.5 type-2 unpad; ``None`` if either fails.

        Returning ``None`` rather than raising is the point.  RFC 6101 asks a
        server never to tell a peer *how* an RSA key exchange went wrong: a
        reply that distinguishes bad padding from bad content is the oracle
        Bleichenbacher's attack needs, and the caller here answers by
        substituting a random premaster and letting the handshake fail later,
        identically, at Finished.
        """
        if len(ciphertext) != self.size:
            return None
        value = int.from_bytes(ciphertext, "big")
        if value >= self.n:
            return None
        plain = pow(value, self.d, self.n).to_bytes(self.size, "big")
        if plain[0] != 0x00 or plain[1] != 0x02:
            return None
        separator = plain.find(b"\x00", 2)
        if separator < 0:
            return None
        return plain[separator + 1:]


def _pem_blocks(data: bytes) -> list[tuple[str, bytes]]:
    import base64

    blocks: list[tuple[str, bytes]] = []
    lines = data.decode("ascii", "replace").splitlines()
    label: str | None = None
    buffer: list[str] = []
    for line in lines:
        if line.startswith("-----BEGIN "):
            label = line[11:].rstrip("-").strip()
            buffer = []
        elif line.startswith("-----END "):
            if label is not None:
                blocks.append((label, base64.b64decode("".join(buffer))))
            label = None
        elif label is not None:
            buffer.append(line.strip())
    return blocks


def load_pem_keypair(path: str | os.PathLike) -> tuple[bytes, RsaKey]:
    """Load a PEM file holding one certificate and its RSA private key.

    Returns the certificate in DER form (as sent on the wire) and the key.
    """
    with open(path, "rb") as handle:
        blocks = _pem_blocks(handle.read())
    cert_der: bytes | None = None
    key: RsaKey | None = None
    for label, der in blocks:
        if label == "CERTIFICATE" and cert_der is None:
            cert_der = der
        elif label == "RSA PRIVATE KEY":
            values = _der_ints(_der_read_tlv(der, 0)[1])
            key = RsaKey(n=values[1], e=values[2], d=values[3])
        elif label == "PRIVATE KEY":  # PKCS#8 wrapper
            _, seq, _ = _der_read_tlv(der, 0)
            offset = 0
            inner: bytes | None = None
            while offset < len(seq):
                tag, payload, offset = _der_read_tlv(seq, offset)
                if tag == 0x04:  # OCTET STRING holds the PKCS#1 key
                    inner = payload
            if inner is not None:
                values = _der_ints(_der_read_tlv(inner, 0)[1])
                key = RsaKey(n=values[1], e=values[2], d=values[3])
    if cert_der is None or key is None:
        raise SSLv3Error(f"{path}: need one CERTIFICATE and one private key")
    return cert_der, key


# --------------------------------------------------------------------------
# RC4
# --------------------------------------------------------------------------

class Rc4:
    """RC4 stream cipher (the only cipher this client offers)."""

    __slots__ = ("_s", "_i", "_j")

    def __init__(self, key: bytes) -> None:
        state = list(range(256))
        j = 0
        for i in range(256):
            j = (j + state[i] + key[i % len(key)]) & 0xFF
            state[i], state[j] = state[j], state[i]
        self._s = state
        self._i = 0
        self._j = 0

    def crypt(self, data: bytes) -> bytes:
        state, i, j = self._s, self._i, self._j
        out = bytearray(len(data))
        for index, byte in enumerate(data):
            i = (i + 1) & 0xFF
            j = (j + state[i]) & 0xFF
            state[i], state[j] = state[j], state[i]
            out[index] = byte ^ state[(state[i] + state[j]) & 0xFF]
        self._i, self._j = i, j
        return bytes(out)


# --------------------------------------------------------------------------
# SSLv3 key derivation
# --------------------------------------------------------------------------

def _ssl3_prf(secret: bytes, seed: bytes, length: int) -> bytes:
    """SSLv3's bespoke key-expansion (predates the TLS PRF)."""
    out = bytearray()
    index = 0
    while len(out) < length:
        index += 1
        salt = bytes([ord("A") + index - 1]) * index
        digest = hashlib.sha1(salt + secret + seed).digest()
        out += hashlib.md5(secret + digest).digest()
    return bytes(out[:length])


def _ssl3_mac(mac_secret: bytes, seq: int, content_type: int, payload: bytes,
              hash_name: str) -> bytes:
    """SSLv3 MAC: hash(secret + pad2 + hash(secret + pad1 + seq + type + len + data))."""
    if hash_name == "md5":
        pad1, pad2, factory = PAD1_MD5, PAD2_MD5, hashlib.md5
    else:
        pad1, pad2, factory = PAD1_SHA, PAD2_SHA, hashlib.sha1
    header = struct.pack("!QB H", seq, content_type, len(payload))
    inner = factory(mac_secret + pad1 + header + payload).digest()
    return factory(mac_secret + pad2 + inner).digest()


def _ssl3_finished(master_secret: bytes, handshake_messages: bytes, sender: bytes) -> bytes:
    digest = b""
    for factory, pad1, pad2 in ((hashlib.md5, PAD1_MD5, PAD2_MD5),
                                (hashlib.sha1, PAD1_SHA, PAD2_SHA)):
        inner = factory(handshake_messages + sender + master_secret + pad1).digest()
        digest += factory(master_secret + pad2 + inner).digest()
    return digest


# --------------------------------------------------------------------------
# connection
# --------------------------------------------------------------------------

class SSLv3Connection:
    """Server side of one SSLv3 connection, driven by asyncio streams."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 cert_der: bytes, key: RsaKey) -> None:
        self._reader = reader
        self._writer = writer
        self._cert = cert_der
        self._key = key
        self._handshake_log = bytearray()
        self._read_seq = 0
        self._write_seq = 0
        self._read_cipher: Rc4 | None = None
        self._write_cipher: Rc4 | None = None
        self._read_mac = b""
        self._write_mac = b""
        self._hash_name = "sha1"
        self._mac_len = 20
        self._inbox = bytearray()
        #: Set once a record header has been read, so a peer that opened the
        #: connection and said nothing can be told from one that got part of
        #: the way through and then failed.
        self.received_record = False
        #: Who this is, for the log.
        peer = writer.get_extra_info("peername")
        self._peer_label = peer[0] if peer else "?"

    # -- record layer ------------------------------------------------------

    async def _read_record(self) -> tuple[int, bytes]:
        header = await self._reader.readexactly(5)
        self.received_record = True
        content_type = header[0]
        length = struct.unpack("!H", header[3:5])[0]
        payload = await self._reader.readexactly(length)
        if self._read_cipher is not None:
            plain = self._read_cipher.crypt(payload)
            body, mac = plain[:-self._mac_len], plain[-self._mac_len:]
            expected = _ssl3_mac(self._read_mac, self._read_seq, content_type, body,
                                 self._hash_name)
            if not hmac.compare_digest(mac, expected):
                raise SSLv3Error("bad record MAC")
            self._read_seq += 1
            payload = body
        return content_type, payload

    def _write_record(self, content_type: int, payload: bytes) -> None:
        if self._write_cipher is not None:
            mac = _ssl3_mac(self._write_mac, self._write_seq, content_type, payload,
                            self._hash_name)
            self._write_seq += 1
            payload = self._write_cipher.crypt(payload + mac)
        self._writer.write(
            bytes([content_type, SSL3_VERSION[0], SSL3_VERSION[1]])
            + struct.pack("!H", len(payload))
            + payload
        )

    def _write_handshake(self, msg_type: int, body: bytes) -> None:
        message = bytes([msg_type]) + len(body).to_bytes(3, "big") + body
        self._handshake_log += message
        self._write_record(CONTENT_HANDSHAKE, message)

    # -- handshake ---------------------------------------------------------

    async def handshake(self) -> None:
        content_type, payload = await self._read_record()
        if content_type != CONTENT_HANDSHAKE or not payload or payload[0] != HS_CLIENT_HELLO:
            raise SSLv3Error("expected ClientHello")
        self._handshake_log += payload
        client_hello = payload[4:]

        client_version = (client_hello[0], client_hello[1])
        client_random = client_hello[2:34]
        offset = 34
        session_id_len = client_hello[offset]
        offset += 1 + session_id_len
        suites_len = struct.unpack("!H", client_hello[offset:offset + 2])[0]
        offset += 2
        suites = {
            struct.unpack("!H", client_hello[offset + i:offset + i + 2])[0]
            for i in range(0, suites_len, 2)
        }
        if CIPHER_RSA_RC4_128_SHA in suites:
            cipher = CIPHER_RSA_RC4_128_SHA
            self._hash_name, self._mac_len = "sha1", 20
        elif CIPHER_RSA_RC4_128_MD5 in suites:
            cipher = CIPHER_RSA_RC4_128_MD5
            self._hash_name, self._mac_len = "md5", 16
        else:
            self._send_alert(2, 40)  # fatal, handshake_failure
            raise SSLv3Error(f"no shared cipher suite (offered {sorted(suites)})")

        server_random = os.urandom(32)
        self._write_handshake(
            HS_SERVER_HELLO,
            bytes(SSL3_VERSION) + server_random + b"\x00"
            + struct.pack("!H", cipher) + b"\x00",
        )
        self._write_handshake(
            HS_CERTIFICATE,
            (len(self._cert) + 3).to_bytes(3, "big")
            + len(self._cert).to_bytes(3, "big")
            + self._cert,
        )
        self._write_handshake(HS_SERVER_HELLO_DONE, b"")
        await self._writer.drain()

        content_type, payload = await self._read_record()
        if content_type != CONTENT_HANDSHAKE or payload[0] != HS_CLIENT_KEY_EXCHANGE:
            raise SSLv3Error("expected ClientKeyExchange")
        self._handshake_log += payload
        encrypted = payload[4:]
        # SSLv3 sends the premaster without a length prefix; TLS adds one.
        if len(encrypted) != self._key.size:
            encrypted = encrypted[2:]
        # Every way this can go wrong takes the same path: a random premaster,
        # so the handshake runs on to Finished and fails there, telling the
        # peer nothing about which check it tripped.  Distinguishable errors
        # here are what turns an RSA key exchange into a padding oracle.
        # Not offloaded to a thread: CPython's pow() over ints holds the GIL
        # for the whole modexp, so a worker blocks the loop exactly as much
        # while adding a hop.  The 2.6 ms is bounded by the handshake cap
        # instead.
        premaster = self._key.decrypt(encrypted)
        if premaster is None or len(premaster) != 48 or \
                (premaster[0], premaster[1]) != client_version:
            # Rollback protection lives in that version comparison; the client
            # echoes its offered version inside the premaster.
            log.debug("premaster from %s did not check out; continuing with a "
                      "random one so the failure is uniform", self._peer_label)
            premaster = bytes(client_version) + os.urandom(46)

        master_secret = _ssl3_prf(premaster, client_random + server_random, 48)
        key_block = _ssl3_prf(master_secret, server_random + client_random,
                              2 * self._mac_len + 32)
        # The block is laid out as both MACs, then both 128-bit RC4 keys.
        mac = self._mac_len
        client_mac, server_mac = key_block[:mac], key_block[mac:2 * mac]
        client_key = key_block[2 * mac:2 * mac + 16]
        server_key = key_block[2 * mac + 16:2 * mac + 32]

        content_type, _ = await self._read_record()
        if content_type != CONTENT_CHANGE_CIPHER_SPEC:
            raise SSLv3Error("expected ChangeCipherSpec")
        self._read_cipher = Rc4(client_key)
        self._read_mac = client_mac
        self._read_seq = 0

        expected_finished = _ssl3_finished(master_secret, bytes(self._handshake_log),
                                           SENDER_CLIENT)
        content_type, payload = await self._read_record()
        if content_type != CONTENT_HANDSHAKE or payload[0] != HS_FINISHED:
            raise SSLv3Error("expected client Finished")
        if not hmac.compare_digest(payload[4:], expected_finished):
            self._send_alert(2, 40)
            raise SSLv3Error("client Finished mismatch")
        self._handshake_log += payload

        self._write_record(CONTENT_CHANGE_CIPHER_SPEC, b"\x01")
        self._write_cipher = Rc4(server_key)
        self._write_mac = server_mac
        self._write_seq = 0
        server_finished = _ssl3_finished(master_secret, bytes(self._handshake_log),
                                         SENDER_SERVER)
        self._write_handshake(HS_FINISHED, server_finished)
        await self._writer.drain()

    def _send_alert(self, level: int, description: int) -> None:
        with suppress(Exception):  # best effort on a dying connection
            self._write_record(CONTENT_ALERT, bytes([level, description]))

    # -- application data --------------------------------------------------

    async def read(self, size: int = 65536) -> bytes:
        """Read decrypted application data; ``b""`` once the peer is done."""
        while not self._inbox:
            try:
                content_type, payload = await self._read_record()
            except (asyncio.IncompleteReadError, ConnectionResetError):
                return b""
            if content_type == CONTENT_APPLICATION_DATA:
                self._inbox += payload
            elif content_type == CONTENT_ALERT:
                return b""
            # ChangeCipherSpec/handshake after the initial one: ignore
        chunk = bytes(self._inbox[:size])
        del self._inbox[:size]
        return chunk

    def write(self, data: bytes) -> None:
        for start in range(0, len(data), 16384):
            self._write_record(CONTENT_APPLICATION_DATA, data[start:start + 16384])

    async def drain(self) -> None:
        await self._writer.drain()

    def close(self) -> None:
        self._send_alert(1, 0)  # warning, close_notify
        with suppress(Exception):
            self._writer.close()


#: A handshake is a handful of round trips on a LAN.  Without a deadline a
#: peer can open a connection, send nothing, and hold it forever: every read
#: here is a bare await, so a few hundred silent sockets exhaust the file
#: descriptors and the redirector stops answering anyone.
HANDSHAKE_TIMEOUT = 20.0

#: Concurrent handshakes in flight.  Well above what a household of players
#: and their dedicated servers ever needs, and low enough that a flood is
#: refused at accept time instead of becoming file descriptors.
MAX_CONCURRENT_HANDSHAKES = 64


class SSLv3Server:
    """``asyncio.start_server`` wrapper that hands over SSLv3 connections."""

    def __init__(self, cert_path: str | os.PathLike, handler) -> None:
        self._cert, self._key = load_pem_keypair(cert_path)
        self._handler = handler
        self._handshakes = asyncio.Semaphore(MAX_CONCURRENT_HANDSHAKES)

    async def _on_client(self, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> None:
        connection = SSLv3Connection(reader, writer, self._cert, self._key)
        if self._handshakes.locked():
            log.warning("refusing %s: %d handshakes already in flight",
                        connection._peer_label, MAX_CONCURRENT_HANDSHAKES)
            writer.close()
            return
        try:
            async with self._handshakes:
                await asyncio.wait_for(connection.handshake(), HANDSHAKE_TIMEOUT)
        # IndexError and struct.error belong here as much as SSLv3Error does:
        # the ClientHello is parsed by indexing into whatever arrived, so a
        # short record raises one of those.  Left uncaught they escaped into
        # asyncio's "unhandled exception in callback", which prints a full
        # traceback per connection — a six-byte record answered with kilobytes
        # of log.
        except (SSLv3Error, asyncio.IncompleteReadError, ConnectionResetError,
                asyncio.TimeoutError, IndexError, struct.error) as error:
            # A peer that opened the connection and closed it without sending
            # a byte never started a handshake, so calling one failed reads
            # as a broken redirector when nothing is wrong.  The launcher's
            # own readiness check is exactly this — wait_tcp in
            # wine/entrypoint.sh opens /dev/tcp and drops it — so it fired
            # on every single start.
            #
            # Anything that sent something first and then failed still gets a
            # warning: it gets no further, and no other log here mentions it.
            if (isinstance(error, asyncio.IncompleteReadError)
                    and not error.partial and not connection.received_record):
                log.debug("SSLv3 connection from %s closed without sending "
                          "anything; a port probe, not a handshake",
                          connection._peer_label)
            else:
                log.warning("SSLv3 handshake with %s failed: %s: %s",
                            connection._peer_label, type(error).__name__,
                            error or "(no detail)")
            with suppress(Exception):
                writer.close()
            return
        try:
            await self._handler(connection, writer.get_extra_info("peername"))
        finally:
            connection.close()

    async def start(self, host: str, port: int) -> asyncio.AbstractServer:
        return await asyncio.start_server(self._on_client, host, port)
