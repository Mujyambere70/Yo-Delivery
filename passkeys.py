"""
passkeys.py - version 1.10: sign in with a passkey (WebAuthn / FIDO2) - the fingerprint, face or PIN of the phone or
computer instead of a password. No outside service and no package: the small CBOR reader and the checks are here.

Registration (signed in):   options -> navigator.credentials.create() -> check_registration()
Sign-in (anybody):          options -> navigator.credentials.get()    -> check_assertion()

What is checked (W3C WebAuthn Level 2, sections 7.1 and 7.2):
  client data: the type, our challenge (used once), our origin
  authenticator data: the hash of our site name (rpId), "user present", the signature counter
  sign-in: the signature over authenticatorData + SHA-256(clientDataJSON) with the stored public key (ES256 or RS256)
The attestation of the device is not checked ("none"), as most shops do; nothing biometric ever leaves the device.
"""

import base64
import hashlib
import json
import struct

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa


class PasskeyError(Exception):
    pass


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text):
    text = text if isinstance(text, str) else text.decode()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ------------------------------------------------------------------ CBOR (RFC 8949), only what WebAuthn uses
def cbor_decode(data, pos=0):
    """(value, next position)."""
    first = data[pos]
    major, info = first >> 5, first & 31
    pos += 1
    if info < 24:
        val = info
    elif info in (24, 25, 26, 27):
        size = {24: 1, 25: 2, 26: 4, 27: 8}[info]
        val = int.from_bytes(data[pos:pos + size], "big")
        pos += size
    else:
        raise PasskeyError("Unsupported CBOR value.")
    if major == 0:
        return val, pos
    if major == 1:
        return -1 - val, pos
    if major in (2, 3):
        chunk = data[pos:pos + val]
        if len(chunk) != val:
            raise PasskeyError("Broken CBOR data.")
        return (bytes(chunk) if major == 2 else chunk.decode("utf-8")), pos + val
    if major == 4:
        out = []
        for _ in range(val):
            item, pos = cbor_decode(data, pos)
            out.append(item)
        return out, pos
    if major == 5:
        out = {}
        for _ in range(val):
            k, pos = cbor_decode(data, pos)
            out[k], pos = cbor_decode(data, pos)
        return out, pos
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], pos
    raise PasskeyError("Unsupported CBOR value.")


def cbor_encode(v):
    """Only for storing the public key and for the tests."""
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
        raise ValueError
    if v is True or v is False or v is None:
        return bytes([0xF5 if v is True else 0xF4 if v is False else 0xF6])
    if isinstance(v, int):
        return head(0, v) if v >= 0 else head(1, -1 - v)
    if isinstance(v, bytes):
        return head(2, len(v)) + v
    if isinstance(v, str):
        b = v.encode()
        return head(3, len(b)) + b
    if isinstance(v, list):
        return head(4, len(v)) + b"".join(cbor_encode(x) for x in v)
    if isinstance(v, dict):
        return head(5, len(v)) + b"".join(cbor_encode(k) + cbor_encode(x) for k, x in v.items())
    raise ValueError("cannot encode")


# ------------------------------------------------------------------ keys
def key_from_cose(cose):
    """COSE_Key map -> (cryptography public key, algorithm number)."""
    alg = cose.get(3)
    if cose.get(1) == 2 and alg == -7 and cose.get(-1) == 1:               # EC2, ES256, P-256
        x, y = int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-3], "big")
        return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key(), alg
    if cose.get(1) == 3 and alg == -257:                                    # RSA, RS256
        n, e = int.from_bytes(cose[-1], "big"), int.from_bytes(cose[-2], "big")
        return rsa.RSAPublicNumbers(e, n).public_key(), alg
    raise PasskeyError("This kind of passkey is not supported.")


def parse_auth_data(ad):
    if len(ad) < 37:
        raise PasskeyError("Broken authenticator data.")
    out = {"rp_hash": ad[:32], "flags": ad[32], "count": struct.unpack(">I", ad[33:37])[0]}
    out["user_present"], out["user_verified"] = bool(ad[32] & 1), bool(ad[32] & 4)
    if ad[32] & 64:                                                          # attested credential data
        cred_len = struct.unpack(">H", ad[53:55])[0]
        out["cred_id"] = ad[55:55 + cred_len]
        out["cose"], _ = cbor_decode(ad, 55 + cred_len)
    return out


def _client_data(raw, kind, challenge, origin):
    try:
        cd = json.loads(raw.decode("utf-8"))
    except Exception:
        raise PasskeyError("Broken client data.")
    if cd.get("type") != kind:
        raise PasskeyError("Wrong kind of answer.")
    if cd.get("challenge") != challenge:
        raise PasskeyError("This answer is for another request. Please try again.")
    if cd.get("origin") != origin:
        raise PasskeyError("This answer comes from another website.")
    return cd


def check_registration(resp, challenge, origin, rp_id):
    """resp = {"id", "clientDataJSON", "attestationObject"} (base64url). Returns {"cred_id", "public_key", "count"}."""
    try:
        cdj, att = b64url_decode(resp["clientDataJSON"]), b64url_decode(resp["attestationObject"])
    except Exception:
        raise PasskeyError("Broken answer.")
    _client_data(cdj, "webauthn.create", challenge, origin)
    obj, _ = cbor_decode(att)
    ad = parse_auth_data(obj.get("authData", b""))
    if ad["rp_hash"] != hashlib.sha256(rp_id.encode()).digest():
        raise PasskeyError("The passkey was made for another website.")
    if not ad["user_present"] or "cose" not in ad:
        raise PasskeyError("The device did not confirm the passkey.")
    key_from_cose(ad["cose"])                                                 # must be a key we can use
    return {"cred_id": b64url(ad["cred_id"]), "public_key": b64url(cbor_encode(ad["cose"])), "count": ad["count"]}


def check_assertion(resp, challenge, origin, rp_id, public_key_b64, old_count):
    """resp = {"id", "clientDataJSON", "authenticatorData", "signature"}; returns the new signature counter."""
    try:
        cdj, ad_raw, sig = (b64url_decode(resp[k]) for k in ("clientDataJSON", "authenticatorData", "signature"))
    except Exception:
        raise PasskeyError("Broken answer.")
    _client_data(cdj, "webauthn.get", challenge, origin)
    ad = parse_auth_data(ad_raw)
    if ad["rp_hash"] != hashlib.sha256(rp_id.encode()).digest():
        raise PasskeyError("The passkey belongs to another website.")
    if not ad["user_present"]:
        raise PasskeyError("The device did not confirm the sign-in.")
    cose, _ = cbor_decode(b64url_decode(public_key_b64))
    key, alg = key_from_cose(cose)
    signed = ad_raw + hashlib.sha256(cdj).digest()
    try:
        if alg == -7:
            key.verify(sig, signed, ec.ECDSA(hashes.SHA256()))
        else:
            key.verify(sig, signed, padding.PKCS1v15(), hashes.SHA256())
    except Exception:
        raise PasskeyError("The passkey signature is wrong.")
    if ad["count"] and old_count and ad["count"] <= old_count:              # a copied (cloned) key
        raise PasskeyError("This passkey looks copied. It was blocked; please sign in with your password.")
    return ad["count"]
