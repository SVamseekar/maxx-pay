"""The parts of the `cryptography` package that Maxx and its passkey library use, done by the
Workers runtime's own node:crypto.

The real package is a 6 MB binary that a Worker keeps in memory several times over, about 19 MB of
the 128 it has. No cryptography is written here: every cipher and signature is node:crypto's, and
HKDF is RFC 5869's few lines of HMAC. Certificates are not supported. Only attested passkeys carry
them, Maxx never asks for attestation, and one that arrives anyway is refused.
"""

from __future__ import annotations

import base64
import hmac
import sys
from types import ModuleType

import js
from pyodide.ffi import JsException, to_js
from workers import import_from_javascript

TAG = 16


class InvalidSignature(Exception):  # noqa: N818 - the names here are the package's
    pass


class InvalidTag(Exception):  # noqa: N818
    pass


class _Refuse(type):
    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)
        raise ValueError("Certificates are not supported here.")


class Unsupported(ValueError, metaclass=_Refuse):
    """Stands for every name that is imported but not needed. Using one is a ValueError."""

    def __init__(self, *_args, **_kwargs):
        raise ValueError("Certificates are not supported here.")


def _node():
    return import_from_javascript("node:crypto")


def _object(**values):
    made = js.Object.new()
    for name, value in values.items():
        setattr(made, name, value)
    return made


def bytes_from(function) -> bytes:
    """What a JavaScript function without arguments returns as a Node Buffer. Python cannot take a
    Buffer, so it is made inside an array and read back as the plain Uint8Array built from it."""
    made = getattr(js.Array, "from")(js.Array.of(0), function)
    return js.Reflect.construct(js.Uint8Array, made).to_bytes()


def _number(value: int) -> str:
    """An unsigned integer as JWK writes it."""
    data = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _public(**jwk) -> str:
    """The key, checked and written as PEM: the runtime takes no key object beside options."""
    try:
        key = _node().createPublicKey(_object(key=_object(**jwk), format="jwk"))
        return key.export(_object(type="spki", format="pem"))
    except JsException as exc:
        raise ValueError("The public key is not valid.") from exc


def _verify(digest: str | None, data: bytes, signature: bytes, key: str, **options) -> None:
    """Raise InvalidSignature unless the runtime says True. With a digest this goes through
    createVerify: the runtime's one-call `verify` accepts padding options and ignores them."""
    data, signature = to_js(bytes(data)), to_js(bytes(signature))
    try:
        if digest is None:
            good = _node().verify(None, data, key, signature)
        else:
            verifier = _node().createVerify(digest)
            verifier.update(data)
            good = verifier.verify(_object(key=key, **options), signature)
    except JsException as exc:
        raise InvalidSignature from exc
    if good is not True:
        raise InvalidSignature


# --- hashes, HKDF and AES-GCM ---------------------------------------------------------------------


class HashAlgorithm:
    name = ""
    digest_size = 0


def _hash(name: str, size: int):
    return type(name.upper(), (HashAlgorithm,), {"name": name, "digest_size": size})


SHA1, SHA256 = _hash("sha1", 20), _hash("sha256", 32)
SHA384, SHA512 = _hash("sha384", 48), _hash("sha512", 64)


class HKDF:
    def __init__(self, algorithm, length: int, salt: bytes | None, info: bytes | None):
        self.name, self.size = algorithm.name, algorithm.digest_size
        self.length, self.salt, self.info = length, salt or bytes(self.size), info or b""

    def derive(self, material: bytes) -> bytes:
        key = hmac.new(self.salt, material, self.name).digest()
        made = block = b""
        for count in range(1, -(-self.length // self.size) + 1):
            block = hmac.new(key, block + self.info + bytes([count]), self.name).digest()
            made += block
        return made[: self.length]


class AESGCM:
    def __init__(self, key: bytes):
        if len(key) not in (16, 24, 32):
            raise ValueError("AESGCM key must be 128, 192, or 256 bits.")
        self.key, self.cipher = key, f"aes-{len(key) * 8}-gcm"

    def _start(self, make, nonce: bytes, extra: bytes | None):
        made = make(self.cipher, to_js(self.key), to_js(nonce), _object(authTagLength=TAG))
        if extra:
            made.setAAD(to_js(extra))
        return made

    def encrypt(self, nonce: bytes, data: bytes, extra: bytes | None) -> bytes:
        cipher = self._start(_node().createCipheriv, nonce, extra)
        sealed = cipher.update(to_js(data), None, "hex") + cipher.final("hex")
        return bytes.fromhex(sealed) + bytes_from(cipher.getAuthTag.bind(cipher))

    def decrypt(self, nonce: bytes, data: bytes, extra: bytes | None) -> bytes:
        if len(data) < TAG:
            raise InvalidTag
        try:
            cipher = self._start(_node().createDecipheriv, nonce, extra)
            cipher.setAuthTag(to_js(data[-TAG:]))
            return bytes.fromhex(
                cipher.update(to_js(data[:-TAG]), None, "hex") + cipher.final("hex")
            )
        except JsException as exc:
            raise InvalidTag from exc


# --- signatures -----------------------------------------------------------------------------------


class EllipticCurve:
    name = ""


def _curve(name: str, jwk: str, size: int):
    return type(name.upper(), (EllipticCurve,), {"name": name, "jwk": jwk, "size": size})


SECP256R1 = _curve("secp256r1", "P-256", 32)
SECP384R1 = _curve("secp384r1", "P-384", 48)
SECP521R1 = _curve("secp521r1", "P-521", 66)


class ECDSA:
    def __init__(self, algorithm):
        self.algorithm = algorithm


class EllipticCurvePublicKey:
    def __init__(self, key, curve):
        self.key, self.curve = key, curve

    def verify(self, signature: bytes, data: bytes, algorithm: ECDSA) -> None:
        _verify(algorithm.algorithm.name, data, signature, self.key, dsaEncoding="der")


class EllipticCurvePublicNumbers:
    def __init__(self, x: int, y: int, curve):
        self.x, self.y, self.curve = x, y, curve

    def public_key(self) -> EllipticCurvePublicKey:
        def place(value: int) -> str:
            data = value.to_bytes(self.curve.size, "big")
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

        try:
            x, y = place(self.x), place(self.y)
        except OverflowError as exc:
            raise ValueError("The point is not on the curve.") from exc
        return EllipticCurvePublicKey(_public(kty="EC", crv=self.curve.jwk, x=x, y=y), self.curve)


class EllipticCurvePrivateKey:
    def __init__(self, pem: str, curve):
        self.pem, self.curve = pem, curve

    def sign(self, data: bytes, algorithm: ECDSA) -> bytes:
        signer = _node().createSign(algorithm.algorithm.name)
        signer.update(to_js(data))
        return bytes.fromhex(signer.sign(self.pem, "hex"))


def load_pem_private_key(data: bytes, password: bytes | None):
    if password is not None:
        raise ValueError("A key with a password is not supported here.")
    try:
        key = _node().createPrivateKey(data.decode())
    except JsException as exc:
        raise ValueError("The private key could not be read.") from exc
    if key.asymmetricKeyType != "ec" or key.asymmetricKeyDetails.namedCurve != "prime256v1":
        raise ValueError("Only an ECDSA P-256 private key is supported here.")
    return EllipticCurvePrivateKey(data.decode(), SECP256R1())


def decode_dss_signature(der: bytes) -> tuple[int, int]:
    """The two integers of a DER ECDSA signature this module has just made."""
    if len(der) < 8 or der[0] != 0x30 or der[1] != len(der) - 2 or der[2] != 2:
        raise ValueError("The signature is not DER.")
    end = 4 + der[3]
    return int.from_bytes(der[4:end], "big"), int.from_bytes(der[end + 2 :], "big")


class Ed25519PublicKey:
    def __init__(self, key):
        self.key = key

    @classmethod
    def from_public_bytes(cls, data: bytes) -> Ed25519PublicKey:
        if len(data) != 32:
            raise ValueError("An Ed25519 public key is 32 bytes long.")
        x = base64.urlsafe_b64encode(data).rstrip(b"=").decode()
        return cls(_public(kty="OKP", crv="Ed25519", x=x))

    def verify(self, signature: bytes, data: bytes) -> None:
        _verify(None, data, signature, self.key)


class PKCS1v15:
    pass


class MGF1:
    def __init__(self, algorithm):
        self.algorithm = algorithm


class PSS:
    MAX_LENGTH = object()

    def __init__(self, mgf, salt_length):
        if salt_length is not PSS.MAX_LENGTH:
            raise ValueError("Only the longest salt is supported here.")


class RSAPublicKey:
    def __init__(self, key, n: int):
        self.key, self.n = key, n

    def verify(self, signature: bytes, data: bytes, padding, algorithm) -> None:
        constants = _node().constants
        if isinstance(padding, PSS):
            size = (self.n.bit_length() + 6) // 8
            options = {
                "padding": constants.RSA_PKCS1_PSS_PADDING,
                "saltLength": size - algorithm.digest_size - 2,
            }
        else:
            options = {"padding": constants.RSA_PKCS1_PADDING}
        _verify(algorithm.name, data, signature, self.key, **options)


class RSAPublicNumbers:
    def __init__(self, e: int, n: int):
        self.e, self.n = e, n

    def public_key(self) -> RSAPublicKey:
        if self.e < 3 or self.e % 2 == 0 or self.n.bit_length() < 1024:
            raise ValueError("The RSA key is not acceptable.")
        return RSAPublicKey(_public(kty="RSA", e=_number(self.e), n=_number(self.n)), self.n)


# --- the package's module names -------------------------------------------------------------------

_P = "hazmat.primitives"
_MODULES = {
    "exceptions": (InvalidSignature, InvalidTag),
    f"{_P}.hashes": (HashAlgorithm, SHA1, SHA256, SHA384, SHA512),
    f"{_P}.serialization": (load_pem_private_key,),
    f"{_P}.kdf.hkdf": (HKDF,),
    f"{_P}.ciphers.aead": (AESGCM,),
    f"{_P}.asymmetric.ec": (
        ECDSA,
        SECP256R1,
        SECP384R1,
        SECP521R1,
        EllipticCurve,
        EllipticCurvePrivateKey,
        EllipticCurvePublicKey,
        EllipticCurvePublicNumbers,
    ),
    f"{_P}.asymmetric.rsa": (RSAPublicKey, RSAPublicNumbers),
    f"{_P}.asymmetric.ed25519": (Ed25519PublicKey,),
    f"{_P}.asymmetric.padding": (MGF1, PSS, PKCS1v15),
    f"{_P}.asymmetric.utils": (decode_dss_signature,),
    f"{_P}.asymmetric.types": (),
    "x509.oid": (),
    "x509.extensions": (),
}


def _missing(name: str):
    if name.startswith("__"):
        raise AttributeError(name)
    return Unsupported


def install() -> None:
    """Answer `import cryptography` (and `OpenSSL`, which is all certificates) with this module."""
    for path, members in [
        *((f"cryptography.{name}", members) for name, members in _MODULES.items()),
        ("OpenSSL.crypto", ()),
    ]:
        parts = path.split(".")
        for depth in range(1, len(parts) + 1):
            name = ".".join(parts[:depth])
            if name not in sys.modules:
                module = sys.modules[name] = ModuleType(name)
                module.__path__ = []
                module.__getattr__ = _missing
                if depth > 1:
                    setattr(sys.modules[".".join(parts[: depth - 1])], parts[depth - 1], module)
        for member in members:
            setattr(sys.modules[path], member.__name__, member)
