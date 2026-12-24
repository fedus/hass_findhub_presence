"""Small, independently testable parser for Find Hub FMDN service data."""

from __future__ import annotations

from .const import FMDN_FRAME_TYPES

FEAA_UUIDS = frozenset({
    "feaa",
    "0000feaa",
    "0000feaa00001000800000805f9b34fb",
})
_VALID_SERVICE_DATA_LENGTHS = {21, 22, 33, 34}


def normalize_service_uuid(value: object) -> str:
    """Normalize a Bluetooth UUID string to compact lowercase hex."""
    compact = str(value).lower().strip().replace("-", "").replace("{", "").replace("}", "")
    return compact[2:] if compact.startswith("0x") else compact


def is_feaa_uuid(value: object) -> bool:
    return normalize_service_uuid(value) in FEAA_UUIDS


def parse_fmdn_service_data(service_uuid: object, service_data: bytes) -> tuple[int, bytes] | None:
    """Return (frame_type, resolver_payload) for a valid FEAA FMDN block.

    HA's service_data value excludes the AD header and UUID, so byte 0 is the
    0x40/0x41 frame type, followed by the EID and the optional hashed-flags
    byte. The resolver payload is the *whole* block, frame byte included: with
    the frame byte present GoogleFindMy-HA's resolver knows exactly where the
    EID and the flags byte sit. Stripping it makes the resolver guess, and an
    EID whose first byte happens to be 0x40/0x41 is then sliced at the wrong
    offset and never matches.
    """
    if not is_feaa_uuid(service_uuid):
        return None
    payload = bytes(service_data)
    if len(payload) not in _VALID_SERVICE_DATA_LENGTHS:
        return None
    frame_type = payload[0]
    if frame_type not in FMDN_FRAME_TYPES:
        return None
    return frame_type, payload
