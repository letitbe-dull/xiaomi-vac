"""Pure tests for the ijai.v3 map key's device-id candidates.

The key's seed is ``wifi_sn + owner_id + device_id``. On v3/v17/v18 the robot
sometimes uses a small index ("0".."9") as that third element instead of the
cloud device id, and switches between them, so a blob uploaded mid-clean can
only decrypt with an index — the cloud did always fails ("Padding is
incorrect"), and the integration served a stale cache.

No secrets here: the blobs are encrypted in the test with synthetic inputs.
"""
from __future__ import annotations

import base64
import hashlib
import zlib

import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

# Imported standalone (not via the HA-importing package __init__) — see conftest.
import map_parsers


WIFI_SN = "FAKESN0123456789"
OWNER = "4252455648"
MAC = "c8:5c:cc:90:cd:3c"
MODEL = "ijai.vacuum.v3"
CLOUD_DID = "1064080702"
PAYLOAD = b"\x08\x96\x01\x12\x1afake-ijai-map-protobuf" * 4


def _key_seed(device_id: str) -> str:
    return f"{WIFI_SN}+{OWNER}+{device_id}"


def _encrypt(plain: bytes, device_id: str, *, hex_key: bool) -> bytes:
    """Encrypt like the robot: AES-ECB over hex(zlib(plain)), key from the seed."""
    keymat = MAC.replace(":", "") + "00v3"
    seed = pad(_key_seed(device_id).encode(), 16, "pkcs7")
    aeskey = base64.b64encode(
        AES.new(keymat.encode(), AES.MODE_ECB).encrypt(seed)
    ).decode()
    digest = hashlib.md5(aeskey.encode()).hexdigest()
    key = bytes.fromhex(digest) if hex_key else digest[8:-8].upper().encode()
    body = zlib.compress(plain).hex().encode()
    return base64.b64encode(AES.new(key, AES.MODE_ECB).encrypt(pad(body, 16, "pkcs7")))


def _kwargs(device_id: str = CLOUD_DID) -> dict:
    return {
        "wifi_sn": WIFI_SN,
        "owner_id": OWNER,
        "device_id": device_id,
        "model": MODEL,
        "device_mac": MAC,
    }


# --- candidate list -------------------------------------------------------
def test_candidates_put_the_cloud_did_first():
    candidates = map_parsers.ijai_device_id_candidates(CLOUD_DID)

    assert candidates[0] == CLOUD_DID
    assert candidates[1:] == [str(i) for i in range(10)]


def test_candidates_never_repeat_a_short_device_id():
    candidates = map_parsers.ijai_device_id_candidates("0")

    assert candidates == [str(i) for i in range(10)]


def test_candidates_accept_an_integer_device_id():
    assert map_parsers.ijai_device_id_candidates(1234)[0] == "1234"


# --- decryption falls through to the index keys ---------------------------
@pytest.mark.parametrize(
    ("blob_device_id", "hex_key"),
    [("0", True), ("7", False), ("3", True), ("9", False)],
)
def test_unpack_finds_a_key_built_from_an_index_device_id(blob_device_id, hex_key):
    blob = _encrypt(PAYLOAD, blob_device_id, hex_key=hex_key)

    unpacked, key_type = map_parsers.ijai_unpack_any_key(blob, **_kwargs())

    assert unpacked == PAYLOAD
    assert key_type == ("hex" if hex_key else "text")


def test_unpack_still_prefers_the_cloud_device_id():
    """A blob that decrypts both ways must be read with the cloud did first."""
    blob = _encrypt(PAYLOAD, CLOUD_DID, hex_key=True)

    unpacked, key_type = map_parsers.ijai_unpack_any_key(blob, **_kwargs(CLOUD_DID))

    assert unpacked == PAYLOAD
    assert key_type == "hex"


def test_unpack_raises_for_a_blob_no_key_fits():
    with pytest.raises(Exception):
        map_parsers.ijai_unpack_any_key(base64.b64encode(b"\x00" * 64), **_kwargs())