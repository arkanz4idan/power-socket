import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from power_socket.security.authorization import SendAuthorization
from power_socket.security.payload import payload_fingerprint
from power_socket.security.privacy_inspector import inspect_payload
from power_socket.security.sendchatkey import (
    InvalidPassword, LockAlreadyRegistered, LockFileError,
    SendChatKeyError, SendChatKeyManager,
)


class SendChatKeyTests(unittest.TestCase):
    def test_create_and_unlock_password_wrapped_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            lock = manager.create(root, "correct horse battery", "correct horse battery")
            self.assertEqual(lock.name, "sendchatkey.lock")
            key = manager.unlock("correct horse battery")
            self.assertEqual(len(key), 32)
            self.assertEqual(json.loads(lock.read_text())["kdf"], "Argon2id")

    def test_create_falls_back_when_hard_links_are_unavailable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            with patch("power_socket.security.sendchatkey.os.link", side_effect=AttributeError):
                lock = manager.create(root, "correct horse battery", "correct horse battery")
            self.assertTrue(lock.is_file())
            self.assertEqual(len(manager.unlock("correct horse battery")), 32)

    def test_wrong_password_and_modified_lock_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            lock = manager.create(root, "correct horse battery", "correct horse battery")
            with self.assertRaises(InvalidPassword):
                manager.unlock("incorrect password")
            envelope = json.loads(lock.read_text())
            envelope["ciphertext"] = "A" * len(envelope["ciphertext"])
            lock.write_text(json.dumps(envelope), encoding="utf-8")
            with self.assertRaises(InvalidPassword):
                manager.unlock("correct horse battery")

    def test_only_one_registered_lock_and_existing_lock_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            manager.create(root, "correct horse battery", "correct horse battery")
            other = root / "other"
            other.mkdir()
            with self.assertRaises(LockAlreadyRegistered):
                manager.create(other, "another secure password", "another secure password")

    def test_concurrent_registration_allows_only_one_lock(self):
        import concurrent.futures
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            folders = [root / "one", root / "two"]
            for folder in folders:
                folder.mkdir()
            def create(folder):
                try:
                    return manager.create(folder, "correct horse battery", "correct horse battery")
                except LockAlreadyRegistered:
                    return None
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(create, folders))
            self.assertEqual(sum(result is not None for result in results), 1)

    def test_device_binding_rejects_another_device(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            manager.create(root, "correct horse battery", "correct horse battery")
            other = SendChatKeyManager(root / ".state.json", device_id="device-b")
            with self.assertRaises(LockFileError):
                other.unlock("correct horse battery")

    def test_reset_can_recover_from_corrupt_registration_without_recovering_old_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / ".state.json"
            manager = SendChatKeyManager(state, device_id="device-a")
            old_folder = root / "old"
            new_folder = root / "new"
            old_folder.mkdir()
            new_folder.mkdir()
            manager.create(old_folder, "correct horse battery", "correct horse battery")
            state.write_text("corrupt", encoding="utf-8")
            manager.reset(new_folder, "new secure password", "new secure password", "RESET SENDCHATKEY")
            with self.assertRaises(InvalidPassword):
                manager.unlock("correct horse battery")
            self.assertEqual(len(manager.unlock("new secure password")), 32)

    def test_reset_requires_exact_confirmation_and_rekeys(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            lock = manager.create(root, "correct horse battery", "correct horse battery")
            with self.assertRaises(SendChatKeyError):
                manager.reset(root, "new secure password", "new secure password", "reset")
            manager.reset(root, "new secure password", "new secure password", "RESET SENDCHATKEY")
            with self.assertRaises(InvalidPassword):
                manager.unlock("correct horse battery")
            self.assertEqual(len(manager.unlock("new secure password")), 32)
            self.assertTrue(lock.exists())

    def test_lock_rejects_malformed_argon2_parameter_types(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            lock = manager.create(root, "correct horse battery", "correct horse battery")
            envelope = json.loads(lock.read_text(encoding="utf-8"))
            envelope["memory_kib"] = True
            lock.write_text(json.dumps(envelope), encoding="utf-8")
            with self.assertRaises(LockFileError):
                manager.unlock("correct horse battery")

    def test_lock_rejects_invalid_base64_without_leaking_decoder_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = SendChatKeyManager(root / ".state.json", device_id="device-a")
            lock = manager.create(root, "correct horse battery", "correct horse battery")
            envelope = json.loads(lock.read_text(encoding="utf-8"))
            envelope["salt"] = "not base64!"
            lock.write_text(json.dumps(envelope), encoding="utf-8")
            with self.assertRaises(LockFileError):
                manager.unlock("correct horse battery")

    def test_payload_fingerprint_and_single_use_authorization(self):
        payload = {"messages": [{"role": "user", "content": "hello"}], "model": "tiny"}
        fingerprint = payload_fingerprint(payload)
        self.assertEqual(fingerprint, payload_fingerprint(payload))
        key = b"x" * 32
        authorization = SendAuthorization.issue(key, fingerprint)
        self.assertTrue(authorization.consume(key, fingerprint))
        self.assertFalse(authorization.consume(key, fingerprint))
        second = SendAuthorization.issue(key, fingerprint)
        self.assertFalse(second.consume(key, "0" * 64))

    def test_privacy_inspection_detects_credentials_and_personal_data(self):
        result = inspect_payload({"messages": [{"content": "email arkan@example.com api_key=sk-abcdefghijklmnop"}], "endpoint": "https://user:pass@example.com"})
        self.assertTrue(result.blocked)
        self.assertTrue(any(item.category == "email-address" for item in result.findings))
        self.assertTrue(any(item.severity == "critical" for item in result.findings))
        self.assertTrue(any(item.category == "url-embedded-credentials" for item in result.findings))
        self.assertNotIn("arkan@example.com", repr(result.findings))


if __name__ == "__main__":
    unittest.main()
