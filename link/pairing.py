"""Pair and authenticate the USB receiver before opening any media channels."""

import hashlib
import hmac
import os
import struct

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa, x25519
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from device import public_bytes
from iap2 import accessory_key, verify_accessory

# Wired Pair-Setup uses the RFC 5054 3072-bit group and a protocol-defined setup code.
N = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
    "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
    "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
    "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
    "9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183"
    "995497CEA956AE515D2261898FA051015728E5A8AAAC42DAD33170D04507A33A"
    "85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7AB"
    "F5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864D8"
    "7602733EC86A64521F2B18177B200CBBE117577A615D6C770988C0BAD946E208"
    "E24FA074E5AB3143DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF", 16)
G = 5
N_BYTES = 384
SETUP_USER, SETUP_CODE = b"Pair-Setup", b"3939"

T_METHOD, T_IDENTIFIER, T_SALT, T_PUBLIC_KEY, T_PROOF = 0x00, 0x01, 0x02, 0x03, 0x04
T_ENCRYPTED, T_STATE, T_ERROR, T_SIGNATURE = 0x05, 0x06, 0x07, 0x0A


def sha512(*parts):
    h = hashlib.sha512()
    for p in parts:
        h.update(p)
    return h.digest()


def to_bytes(n):
    return n.to_bytes(max(1, (n.bit_length() + 7) // 8), "big")


def pad(n):
    return n.to_bytes(N_BYTES, "big")


def from_bytes(b):
    return int.from_bytes(b, "big")


def hkdf(key, salt, info, length=32):
    return HKDF(algorithm=hashes.SHA512(), length=length, salt=salt.encode(), info=info.encode()).derive(key)


def nonce_label(label):
    return b"\0\0\0\0" + label.encode()[:8].ljust(8, b"\0")


def nonce64(counter):
    return b"\0\0\0\0" + struct.pack("<Q", counter)


def seal(key, nonce, data, aad=b""):
    return ChaCha20Poly1305(key).encrypt(nonce, data, aad or None)


def open_(key, nonce, data, aad=b""):
    return ChaCha20Poly1305(key).decrypt(nonce, data, aad or None)


def tlv_encode(items):
    out, prev = b"", None
    for t, v in items:
        if t == prev:
            out += b"\xff\x00"
        o = 0
        while True:
            chunk = v[o:o + 255]
            out += bytes([t, len(chunk)]) + chunk
            o += 255
            if o >= len(v):
                break
        prev = t
    return out


def tlv_decode(buf):
    out, o, last_t, last_len = {}, 0, None, 0
    while o + 2 <= len(buf):
        t, ln = buf[o], buf[o + 1]
        o += 2
        if o + ln > len(buf):
            raise PairingError("short TLV data")
        v = buf[o:o + ln]
        o += ln
        out[t] = out.get(t, b"") + v if (t == last_t and last_len == 255) else v
        last_t, last_len = t, ln
    if o != len(buf):
        raise PairingError("incomplete TLV header")
    return out


class ControlCipher:
    """[u16 LE length][ciphertext][16-byte tag], length is the AAD, 64-bit LE nonce counter."""

    def __init__(self, read_key, write_key):
        self.rk, self.wk, self.rc, self.wc = read_key, write_key, 0, 0

    def encrypt(self, data):
        out = b""
        for o in range(0, max(len(data), 1), 0x4000):
            chunk = data[o:o + 0x4000]
            head = struct.pack("<H", len(chunk))
            out += head + seal(self.wk, nonce64(self.wc), chunk, head)
            self.wc += 1
        return out

    def decrypt(self, buf):
        out, o = b"", 0
        while len(buf) - o >= 2:
            ln = struct.unpack_from("<H", buf, o)[0]
            end = o + 2 + ln + 16
            if len(buf) < end:
                break
            out += open_(self.rk, nonce64(self.rc), buf[o + 2:end], buf[o:o + 2])
            self.rc += 1
            o = end
        return out, buf[o:]


class PairingError(Exception):
    pass


def check(tlv, state, step):
    if T_ERROR in tlv:
        raise PairingError("%s: receiver returned TLV error %s (state %s)" % (step, tlv[T_ERROR].hex(), tlv.get(T_STATE, b"").hex()))
    if tlv.get(T_STATE) != bytes([state]):
        raise PairingError(f"{step}: expected state {state}")


def pair_setup(rtsp, me):
    ct = "application/octet-stream"
    m1 = tlv_encode([(T_STATE, b"\x01"), (T_METHOD, b"\x00")])
    _, _, body = rtsp.request("POST", "/pair-setup", m1, ct)
    m2 = tlv_decode(body)
    check(m2, 2, "pair-setup M2")
    salt, B = m2[T_SALT], from_bytes(m2[T_PUBLIC_KEY])
    if not 0 < B < N:
        raise PairingError("invalid SRP server public value")

    a = from_bytes(os.urandom(32))
    A = pow(G, a, N)
    k = from_bytes(sha512(to_bytes(N), pad(G)))
    u = from_bytes(sha512(pad(A), pad(B)))
    x = from_bytes(sha512(salt, sha512(SETUP_USER, b":", SETUP_CODE)))
    S = pow((B - k * pow(G, x, N)) % N, a + u * x, N)
    K = sha512(to_bytes(S))
    hn, hg = sha512(to_bytes(N)), sha512(to_bytes(G))
    M1 = sha512(bytes(p ^ q for p, q in zip(hn, hg)), sha512(SETUP_USER), salt, pad(A), pad(B), K)

    _, _, body = rtsp.request("POST", "/pair-setup", tlv_encode([(T_STATE, b"\x03"), (T_PUBLIC_KEY, pad(A)), (T_PROOF, M1)]), ct)
    m4 = tlv_decode(body)
    check(m4, 4, "pair-setup M4")
    if not hmac.compare_digest(m4.get(T_PROOF, b""), sha512(pad(A), M1, K)):
        raise PairingError("pair-setup M4: server proof does not match")

    enc_key = hkdf(K, "Pair-Setup-Encrypt-Salt", "Pair-Setup-Encrypt-Info")
    sign_key = hkdf(K, "Pair-Setup-Controller-Sign-Salt", "Pair-Setup-Controller-Sign-Info")
    my_id = me.id.encode()
    sig = me.key.sign(sign_key + my_id + me.ltpk)
    sub = tlv_encode([(T_IDENTIFIER, my_id), (T_PUBLIC_KEY, me.ltpk), (T_SIGNATURE, sig)])
    _, _, body = rtsp.request("POST", "/pair-setup", tlv_encode([(T_STATE, b"\x05"),
                                                                   (T_ENCRYPTED, seal(enc_key, nonce_label("PS-Msg05"), sub))]), ct)
    m6 = tlv_decode(body)
    check(m6, 6, "pair-setup M6")
    inner = tlv_decode(open_(enc_key, nonce_label("PS-Msg06"), m6[T_ENCRYPTED]))
    acc_id, acc_ltpk, acc_sig = inner[T_IDENTIFIER], inner[T_PUBLIC_KEY], inner[T_SIGNATURE]
    acc_sign_key = hkdf(K, "Pair-Setup-Accessory-Sign-Salt", "Pair-Setup-Accessory-Sign-Info")
    ed25519.Ed25519PublicKey.from_public_bytes(acc_ltpk).verify(acc_sig, acc_sign_key + acc_id + acc_ltpk)
    return acc_id, acc_ltpk


def pair_verify(rtsp, me, expected_id, acc_ltpk):
    ct = "application/pairing+tlv8"
    eph = x25519.X25519PrivateKey.generate()
    eph_pub = public_bytes(eph)
    _, _, body = rtsp.request("POST", "/pair-verify", tlv_encode([(T_STATE, b"\x01"), (T_PUBLIC_KEY, eph_pub)]), ct)
    m2 = tlv_decode(body)
    check(m2, 2, "pair-verify M2")
    srv_pub = m2[T_PUBLIC_KEY]
    shared = eph.exchange(x25519.X25519PublicKey.from_public_bytes(srv_pub))
    enc_key = hkdf(shared, "Pair-Verify-Encrypt-Salt", "Pair-Verify-Encrypt-Info")
    inner = tlv_decode(open_(enc_key, nonce_label("PV-Msg02"), m2[T_ENCRYPTED]))
    acc_id, acc_sig = inner.get(T_IDENTIFIER, b""), inner.get(T_SIGNATURE, b"")
    if acc_id != expected_id:
        raise PairingError("receiver identity changed during pairing")
    ed25519.Ed25519PublicKey.from_public_bytes(acc_ltpk).verify(acc_sig, srv_pub + acc_id + eph_pub)

    my_id = me.id.encode()
    sub = tlv_encode([(T_IDENTIFIER, my_id), (T_SIGNATURE, me.key.sign(eph_pub + my_id + srv_pub))])
    _, _, body = rtsp.request("POST", "/pair-verify", tlv_encode([(T_STATE, b"\x03"),
                                                                    (T_ENCRYPTED, seal(enc_key, nonce_label("PV-Msg03"), sub))]), ct)
    m4 = tlv_decode(body)
    check(m4, 4, "pair-verify M4")
    # receiver reads with "Write" and writes with "Read": the controller is the reverse
    rtsp.cipher = ControlCipher(read_key=hkdf(shared, "Control-Salt", "Control-Read-Encryption-Key"),
                                write_key=hkdf(shared, "Control-Salt", "Control-Write-Encryption-Key"))
    return shared


def authenticate(rtsp, me, certificate):
    """Bind the encrypted control channel to the accessory that answered on USB."""
    receiver, public_key = pair_setup(rtsp, me)
    peer = receiver.decode("ascii")
    pinned = me.peers.get(peer)
    if pinned is not None and pinned != public_key.hex():
        raise PairingError("receiver key changed. Check the head unit before pairing again")
    secret = pair_verify(rtsp, me, receiver, public_key)
    ephemeral = x25519.X25519PrivateKey.generate()
    local = public_bytes(ephemeral)
    _, _, reply = rtsp.request("POST", "/auth-setup", b"\x01" + local, "application/octet-stream")
    remote, size = reply[:32], int.from_bytes(reply[32:36], "big")
    if size != len(certificate) or reply[36:36 + size] != certificate:
        raise PairingError("accessory certificate differs from USB")
    length = int.from_bytes(reply[36 + size:40 + size], "big")
    encrypted = reply[40 + size:]
    if not length or len(encrypted) != length:
        raise PairingError("malformed accessory signature")
    shared = ephemeral.exchange(x25519.X25519PublicKey.from_public_bytes(remote))
    # This legacy accessory exchange uses SHA-1 for the AES key and counter.
    key = hashlib.sha1(b"AES-KEY" + shared).digest()[:16]
    iv = hashlib.sha1(b"AES-IV" + shared).digest()[:16]
    decoder = Cipher(algorithms.AES(key), modes.CTR(iv)).decryptor()
    signature = decoder.update(encrypted) + decoder.finalize()
    accessory = accessory_key(certificate)
    digest = hashlib.sha1 if isinstance(accessory, rsa.RSAPublicKey) else hashlib.sha256
    verify_accessory(accessory, digest(remote + local).digest(), signature)
    if pinned is None:
        me.peers[peer] = public_key.hex()
        me.save()
    return secret
