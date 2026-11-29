"""Single-use local authorization bound to one exact payload fingerprint."""
import hashlib
import hmac
import secrets
from dataclasses import dataclass


@dataclass
class SendAuthorization:
    fingerprint: str
    nonce: bytes
    proof: bytes
    consumed: bool = False

    @classmethod
    def issue(cls, send_key: bytes, fingerprint: str):
        if len(send_key) != 32 or len(fingerprint) != 64:
            raise ValueError("Invalid SendChatKey or payload fingerprint.")
        nonce = secrets.token_bytes(32)
        proof = hmac.new(send_key, b"PowerSocketSend:v1:" + fingerprint.encode() + nonce,
                         hashlib.sha256).digest()
        return cls(fingerprint, nonce, proof)

    def consume(self, send_key: bytes, current_fingerprint: str) -> bool:
        if self.consumed:
            return False
        self.consumed = True
        if not hmac.compare_digest(self.fingerprint, current_fingerprint):
            return False
        expected = hmac.new(send_key, b"PowerSocketSend:v1:" + self.fingerprint.encode() + self.nonce,
                            hashlib.sha256).digest()
        return hmac.compare_digest(self.proof, expected)
