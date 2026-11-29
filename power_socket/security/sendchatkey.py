"""Password-wrapped SendChatKey lock file (Argon2id + AES-256-GCM)."""
from __future__ import annotations

import base64
import json
import os
import secrets
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .device import device_fingerprint


class SendChatKeyError(RuntimeError):
    pass


class LockAlreadyRegistered(SendChatKeyError):
    pass


class InvalidPassword(SendChatKeyError):
    pass


class LockFileError(SendChatKeyError):
    pass


class SendChatKeyManager:
    MAGIC = "PSCK"
    VERSION = 1
    MEMORY_KIB = 32768
    TIME_COST = 3
    PARALLELISM = 1

    def __init__(self, state_path: Path, device_id: str | None = None):
        self.state_path = Path(state_path)
        self.device_id = device_id or device_fingerprint()
        self.registration_lock = self.state_path.with_name(".sendchatkey.registration.lock")

    @contextmanager
    def _registration_guard(self):
        self.registration_lock.parent.mkdir(parents=True, exist_ok=True)
        handle = self.registration_lock.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                # Lock byte zero before initializing the sentinel byte. Initializing
                # first races when several processes open the new empty file together.
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    @staticmethod
    def _lock_target(path: Path) -> Path:
        path = Path(path).expanduser()
        if path.exists() and path.is_dir():
            path = path / "sendchatkey.lock"
        if path.name != "sendchatkey.lock":
            raise LockFileError("The selected lock file must be named exactly sendchatkey.lock.")
        if not path.parent.is_dir():
            raise LockFileError("The selected lock-file folder does not exist.")
        return path.resolve()

    @staticmethod
    def _derive(password: str, salt: bytes, memory_kib: int, time_cost: int,
                parallelism: int) -> bytes:
        if (memory_kib, time_cost, parallelism) != (
            SendChatKeyManager.MEMORY_KIB, SendChatKeyManager.TIME_COST,
            SendChatKeyManager.PARALLELISM,
        ):
            raise LockFileError("Unsupported Argon2id parameters for SendChatKey format v1.")
        try:
            return hash_secret_raw(
                secret=password.encode("utf-8"), salt=salt, time_cost=time_cost,
                memory_cost=memory_kib, parallelism=parallelism, hash_len=32,
                type=Type.ID,
            )
        except Exception as exc:
            raise LockFileError(f"Argon2id key derivation failed: {exc}") from exc

    @staticmethod
    def _b64(data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")

    @staticmethod
    def _unb64(value: str) -> bytes:
        try:
            return base64.b64decode(value, validate=True)
        except (ValueError, TypeError) as exc:
            raise LockFileError("Lock file contains invalid encoded data.") from exc

    def _aad(self, envelope: dict) -> bytes:
        fields = {
            key: envelope[key] for key in (
                "magic", "version", "key_id", "device_id", "kdf",
                "memory_kib", "time_cost", "parallelism",
            )
        }
        return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def _create_envelope(self, password: str) -> tuple[dict, bytes]:
        if not isinstance(password, str) or not 12 <= len(password) <= 1024:
            raise SendChatKeyError("Use a password between 12 and 1024 characters.")
        salt = secrets.token_bytes(16)
        nonce = secrets.token_bytes(12)
        send_key = secrets.token_bytes(32)
        envelope = {
            "magic": self.MAGIC,
            "version": self.VERSION,
            "key_id": str(uuid.uuid4()),
            "device_id": self.device_id,
            "kdf": "Argon2id",
            "memory_kib": self.MEMORY_KIB,
            "time_cost": self.TIME_COST,
            "parallelism": self.PARALLELISM,
            "salt": self._b64(salt),
            "nonce": self._b64(nonce),
        }
        wrapping_key = self._derive(password, salt, self.MEMORY_KIB,
                                    self.TIME_COST, self.PARALLELISM)
        encrypted = AESGCM(wrapping_key).encrypt(nonce, send_key, self._aad(envelope))
        envelope["ciphertext"] = self._b64(encrypted)
        return envelope, send_key

    @staticmethod
    def _create_exclusive(path: Path, data: bytes) -> None:
        fd, temporary_name = tempfile.mkstemp(prefix=".sendchatkey-", dir=path.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except (OSError, NotImplementedError, AttributeError):
                target_fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(target_fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
        except FileExistsError as exc:
            raise LockAlreadyRegistered("A sendchatkey.lock file already exists at that location.") from exc
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _write_state(self, target: Path, key_id: str) -> None:
        state = {
            "version": 1,
            "device_id": self.device_id,
            "lock_path": str(target),
            "key_id": key_id,
        }
        data = json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".sendchatkey-state-", dir=self.state_path.parent)
        temporary = Path(name)
        try:
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.state_path)
            if os.name != "nt":
                try:
                    os.chmod(self.state_path, 0o600)
                except OSError:
                    pass
        finally:
            temporary.unlink(missing_ok=True)

    def create(self, selected_path: Path, password: str, confirm_password: str) -> Path:
        if password != confirm_password:
            raise SendChatKeyError("Passwords do not match.")
        target = self._lock_target(selected_path)
        with self._registration_guard():
            if self.state_path.exists():
                raise LockAlreadyRegistered("A SendChatKey is already registered on this device.")
            if target.exists():
                raise LockAlreadyRegistered("The selected sendchatkey.lock already exists; it will not be overwritten.")
            envelope, _ = self._create_envelope(password)
            data = (json.dumps(envelope, sort_keys=True, indent=2) + "\n").encode("utf-8")
            self._create_exclusive(target, data)
            try:
                self._write_state(target, envelope["key_id"])
            except OSError:
                target.unlink(missing_ok=True)
                raise
        return target

    @property
    def registered_lock_path(self) -> Path:
        return Path(self._read_state()["lock_path"])

    def _read_state(self) -> dict:
        try:
            if self.state_path.stat().st_size > 4096:
                raise LockFileError("SendChatKey registration state exceeds the size limit.")
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise LockFileError("No SendChatKey is registered on this device.") from exc
        except (OSError, ValueError) as exc:
            raise LockFileError("SendChatKey registration state is unreadable.") from exc
        if (
            not isinstance(state, dict)
            or type(state.get("version")) is not int
            or state.get("version") != 1
        ):
            raise LockFileError("Unsupported SendChatKey registration state.")
        device_id = state.get("device_id")
        lock_path = state.get("lock_path")
        key_id = state.get("key_id")
        if not isinstance(device_id, str) or device_id != self.device_id:
            raise LockFileError("SendChatKey registration belongs to another device.")
        if (
            not isinstance(lock_path, str) or not lock_path
            or len(lock_path) > 32768
            or not isinstance(key_id, str)
            or len(key_id) > 64
        ):
            raise LockFileError("SendChatKey registration state is incomplete.")
        return state

    def unlock(self, password: str) -> bytes:
        with self._registration_guard():
            state = self._read_state()
            path = Path(state["lock_path"])
            try:
                if path.stat().st_size > 16_384:
                    raise LockFileError("sendchatkey.lock exceeds the size limit.")
                envelope = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise LockFileError("sendchatkey.lock is missing or unreadable.") from exc
            required = {"magic", "version", "key_id", "device_id", "kdf",
                        "memory_kib", "time_cost", "parallelism", "salt", "nonce", "ciphertext"}
            if not isinstance(envelope, dict) or not required.issubset(envelope):
                raise LockFileError("sendchatkey.lock has an invalid structure.")
            if (
                envelope.get("magic") != self.MAGIC
                or type(envelope.get("version")) is not int
                or envelope.get("version") != self.VERSION
            ):
                raise LockFileError("Unsupported sendchatkey.lock format.")
            if (
                not isinstance(envelope.get("key_id"), str)
                or not isinstance(envelope.get("device_id"), str)
                or envelope["key_id"] != state["key_id"]
                or envelope["device_id"] != self.device_id
            ):
                raise LockFileError("Lock file identity does not match this device registration.")
            if envelope.get("kdf") != "Argon2id":
                raise LockFileError("Unsupported password key-derivation algorithm.")
            for field_name in ("memory_kib", "time_cost", "parallelism"):
                if type(envelope.get(field_name)) is not int:
                    raise LockFileError("Lock file contains malformed Argon2id parameters.")
            salt = self._unb64(envelope["salt"])
            nonce = self._unb64(envelope["nonce"])
            ciphertext = self._unb64(envelope["ciphertext"])
            if len(salt) != 16 or len(nonce) != 12 or len(ciphertext) != 48:
                raise LockFileError("Lock file contains invalid cryptographic field sizes.")
            if not isinstance(password, str) or len(password) > 1024:
                raise InvalidPassword("Password is invalid.")
            try:
                wrapping_key = self._derive(
                    password, salt, int(envelope["memory_kib"]),
                    int(envelope["time_cost"]), int(envelope["parallelism"]),
                )
            except (TypeError, ValueError) as exc:
                raise LockFileError("Lock file contains malformed Argon2id parameters.") from exc
            try:
                key = AESGCM(wrapping_key).decrypt(nonce, ciphertext, self._aad(envelope))
            except InvalidTag as exc:
                raise InvalidPassword("Password is incorrect or the lock file was modified.") from exc
            if len(key) != 32:
                raise LockFileError("Decrypted SendChatKey has an invalid size.")
            return key

    def reset(self, selected_path: Path, new_password: str, confirm_password: str,
              confirmation: str) -> Path:
        if confirmation != "RESET SENDCHATKEY":
            raise SendChatKeyError("Destructive reset requires the exact confirmation RESET SENDCHATKEY.")
        target = self._lock_target(selected_path)
        if new_password != confirm_password:
            raise SendChatKeyError("Passwords do not match.")
        with self._registration_guard():
            try:
                old_state = self._read_state()
            except LockFileError:
                # No recovery: a fresh identity can be created, but an unknown old lock
                # cannot be located or recovered. The user must choose a new empty folder.
                if target.exists():
                    raise LockAlreadyRegistered(
                        "The selected sendchatkey.lock already exists. Choose a new empty folder for destructive rekey."
                    )
                envelope, _ = self._create_envelope(new_password)
                data = (json.dumps(envelope, sort_keys=True, indent=2) + "\n").encode("utf-8")
                self._create_exclusive(target, data)
                self._write_state(target, envelope["key_id"])
                return target
            old_path = Path(old_state["lock_path"])
            if target.exists() and target != old_path:
                raise LockAlreadyRegistered("The new sendchatkey.lock path already exists.")
            envelope, _ = self._create_envelope(new_password)
            data = (json.dumps(envelope, sort_keys=True, indent=2) + "\n").encode("utf-8")
            if target == old_path:
                fd, name = tempfile.mkstemp(prefix=".sendchatkey-reset-", dir=target.parent)
                temp = Path(name)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp, target)
                finally:
                    temp.unlink(missing_ok=True)
            else:
                self._create_exclusive(target, data)
            self._write_state(target, envelope["key_id"])
            if old_path != target:
                old_path.unlink(missing_ok=True)
        return target
