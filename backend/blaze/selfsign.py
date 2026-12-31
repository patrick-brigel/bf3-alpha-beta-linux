"""Generate the redirector's self-signed certificate.

BF3 needs SSL to reach the redirector but does not check who the certificate
belongs to, so each deployment generates its own on first start.

The signature algorithm does matter: DirtySDK 8.14 understands SHA-1 and
rejects SHA-256, reporting it as a failed connection rather than an
unsupported algorithm.

Pure standard library: no OpenSSL, and no openssl binary in the image.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from base64 import b64encode
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

#: Enough for a key that guards nothing, and generated in a fraction of a
#: second.
KEY_BITS = 1024
PUBLIC_EXPONENT = 65537
COMMON_NAME = "blaze redirector"
VALID_YEARS = 30

#: DER OIDs, pre-encoded.
OID_SHA1_WITH_RSA = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x01, 0x05])
OID_RSA_ENCRYPTION = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x01, 0x01])
OID_COMMON_NAME = bytes([0x55, 0x04, 0x03])
OID_SHA1 = bytes([0x2B, 0x0E, 0x03, 0x02, 0x1A])


# -- DER ---------------------------------------------------------------------

def _tlv(tag: int, body: bytes) -> bytes:
    if len(body) < 0x80:
        return bytes([tag, len(body)]) + body
    length = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(length)]) + length + body


def _integer(value: int) -> bytes:
    raw = value.to_bytes((value.bit_length() + 8) // 8 or 1, "big")
    return _tlv(0x02, raw)


def _sequence(*parts: bytes) -> bytes:
    return _tlv(0x30, b"".join(parts))


def _bit_string(body: bytes) -> bytes:
    return _tlv(0x03, b"\x00" + body)      # 0 = no unused trailing bits


def _algorithm(oid: bytes) -> bytes:
    return _sequence(_tlv(0x06, oid), _tlv(0x05, b""))   # AlgorithmIdentifier + NULL


def _name(common_name: str) -> bytes:
    attribute = _sequence(_tlv(0x06, OID_COMMON_NAME),
                          _tlv(0x0C, common_name.encode()))   # UTF8String
    return _sequence(_tlv(0x31, attribute))                   # RDNSequence


def _time(when: datetime) -> bytes:
    """X.509 Time: UTCTime through 2049, GeneralizedTime from 2050 (RFC 5280).

    UTCTime carries a two-digit year, so anything from 50 up reads as 19xx.
    """
    if when.year < 2050:
        return _tlv(0x17, when.strftime("%y%m%d%H%M%SZ").encode())
    return _tlv(0x18, when.strftime("%Y%m%d%H%M%SZ").encode())


# -- RSA ---------------------------------------------------------------------

def _probable_prime(bits: int) -> int:
    """A random prime, by Miller-Rabin with 40 rounds."""
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        # e has to be invertible modulo p-1, which means gcd(e, p-1) == 1.
        # Testing `candidate % e` instead never rejected anything — a prime
        # this size is not divisible by 65537 — so roughly one key in 32768
        # reached pow(e, -1, lam) with a common factor and died there,
        # crashing first-run startup.
        if (candidate - 1) % PUBLIC_EXPONENT == 0:
            continue
        if _is_probable_prime(candidate, rounds=40):
            return candidate


def _is_probable_prime(number: int, rounds: int) -> bool:
    for small in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if number % small == 0:
            return number == small
    exponent, remainder = 0, number - 1
    while remainder % 2 == 0:
        remainder //= 2
        exponent += 1
    for _ in range(rounds):
        witness = secrets.randbelow(number - 3) + 2
        value = pow(witness, remainder, number)
        if value in (1, number - 1):
            continue
        for _ in range(exponent - 1):
            value = pow(value, 2, number)
            if value == number - 1:
                break
        else:
            return False
    return True


def _generate_key(bits: int) -> dict[str, int]:
    """An RSA key pair, in the field order PKCS#1 stores them."""
    half = bits // 2
    while True:
        p, q = _probable_prime(half), _probable_prime(half)
        if p == q:
            continue
        n = p * q
        if n.bit_length() != bits:
            continue
        lam = (p - 1) * (q - 1) // _gcd(p - 1, q - 1)
        d = pow(PUBLIC_EXPONENT, -1, lam)
        if p < q:                      # PKCS#1 wants p > q for the CRT terms
            p, q = q, p
        return {"n": n, "e": PUBLIC_EXPONENT, "d": d, "p": p, "q": q,
                "dp": d % (p - 1), "dq": d % (q - 1), "qinv": pow(q, -1, p)}


def _gcd(a: int, b: int) -> int:
    while b:
        a, b = b, a % b
    return a


def _sign_sha1(key: dict[str, int], message: bytes) -> bytes:
    """PKCS#1 v1.5 signature over the SHA-1 digest of ``message``."""
    digest = hashlib.sha1(message).digest()
    info = _sequence(_algorithm(OID_SHA1), _tlv(0x04, digest))
    size = (key["n"].bit_length() + 7) // 8
    padded = b"\x00\x01" + b"\xff" * (size - len(info) - 3) + b"\x00" + info
    signature = pow(int.from_bytes(padded, "big"), key["d"], key["n"])
    return signature.to_bytes(size, "big")


# -- certificate -------------------------------------------------------------

def _public_key_der(key: dict[str, int]) -> bytes:
    return _sequence(_integer(key["n"]), _integer(key["e"]))


def _certificate(key: dict[str, int], common_name: str, now: datetime) -> bytes:
    subject = _name(common_name)         # self-signed: issuer is the subject
    tbs = _sequence(
        _integer(secrets.randbits(60)),  # serial number
        _algorithm(OID_SHA1_WITH_RSA),
        subject,
        _sequence(_time(now - timedelta(days=1)),
                  _time(now + timedelta(days=365 * VALID_YEARS))),
        subject,
        _sequence(_algorithm(OID_RSA_ENCRYPTION), _bit_string(_public_key_der(key))),
    )
    return _sequence(tbs, _algorithm(OID_SHA1_WITH_RSA),
                     _bit_string(_sign_sha1(key, tbs)))


def _private_key_der(key: dict[str, int]) -> bytes:
    return _sequence(_integer(0), *(_integer(key[field]) for field in
                                    ("n", "e", "d", "p", "q", "dp", "dq", "qinv")))


def _pem(label: str, der: bytes) -> str:
    body = b64encode(der).decode()
    lines = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{lines}\n-----END {label}-----\n"


def write_self_signed(path: Path, common_name: str = COMMON_NAME) -> None:
    """Write a fresh certificate and its key to ``path``, key first to disk."""
    key = _generate_key(KEY_BITS)
    now = datetime.now(timezone.utc)
    text = (_pem("CERTIFICATE", _certificate(key, common_name, now))
            + _pem("RSA PRIVATE KEY", _private_key_der(key)))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # 0600 from the moment it exists, and created by this call or not at all.
    # touch() leaves an existing file's mode alone and follows symlinks, so a
    # pre-placed redirector.tmp — world-readable, or pointing somewhere else
    # entirely — would decide where the private key landed and who could read
    # it.  O_EXCL refuses to open anything that is already there.
    temporary = path.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    temporary.replace(path)


def ensure_certificate(path: Path) -> Path:
    """The redirector's certificate, generating one the first time."""
    if not path.exists():
        log.info("generating a %d-bit self-signed certificate at %s",
                 KEY_BITS, path)
        write_self_signed(path)
    return path
