"""Canonical payload fingerprinting."""
import hashlib
import json


def canonical_payload_bytes(payload) -> bytes:
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Payload cannot be fingerprinted safely: {exc}") from exc


def payload_fingerprint(payload) -> str:
    return hashlib.sha256(canonical_payload_bytes(payload)).hexdigest()
