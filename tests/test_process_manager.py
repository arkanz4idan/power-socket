import sys
import time
import unittest

from power_socket.process_manager import ProcessManagerError, ProviderProcessManager


class ProcessManagerTests(unittest.TestCase):
    def test_ready_external_service_is_not_started_or_owned(self):
        manager = ProviderProcessManager(lambda provider, endpoint: True, startup_timeout=0.2)
        try:
            self.assertFalse(manager.start("Default", "ollama", "http://127.0.0.1:11434", "not-a-real-command"))
            self.assertEqual(manager.snapshot(), ())
        finally:
            manager.close()

    def test_owned_process_is_started_and_closed(self):
        calls = {"count": 0}
        def ready(provider, endpoint):
            calls["count"] += 1
            return calls["count"] >= 2
        manager = ProviderProcessManager(ready, startup_timeout=2)
        command = f'"{sys.executable}" -c "import time; time.sleep(30)"'
        self.assertTrue(manager.start("Default", "test", "http://127.0.0.1:1", command))
        owned = manager.snapshot()
        self.assertEqual(len(owned), 1)
        process = owned[0].process
        manager.close()
        self.assertIsNotNone(process.poll())
        self.assertEqual(manager.snapshot(), ())

    def test_startup_timeout_cleans_owned_process(self):
        manager = ProviderProcessManager(lambda provider, endpoint: False,
                                         startup_timeout=0.2, poll_interval=0.05)
        command = f'"{sys.executable}" -c "import time; time.sleep(30)"'
        with self.assertRaises(ProcessManagerError):
            manager.start("Default", "test", "http://127.0.0.1:1", command)
        self.assertEqual(manager.snapshot(), ())
        manager.close()

    def test_remote_endpoint_is_rejected_before_readiness_or_process_start(self):
        calls = []
        manager = ProviderProcessManager(
            lambda provider, endpoint: calls.append((provider, endpoint)) or False,
            startup_timeout=0.2,
        )
        with self.assertRaises(ProcessManagerError):
            manager.start(
                "Remote", "ollama", "https://api.example.com", "not-a-real-command"
            )
        self.assertEqual(calls, [])
        self.assertEqual(manager.snapshot(), ())
        manager.close()

    def test_non_loopback_ip_endpoint_is_rejected(self):
        manager = ProviderProcessManager(lambda *_: False, startup_timeout=0.2)
        with self.assertRaises(ProcessManagerError):
            manager.start("LAN", "ollama", "http://192.168.1.10:11434", "not-a-real-command")
        self.assertEqual(manager.snapshot(), ())
        manager.close()

    def test_empty_command_is_rejected(self):
        with self.assertRaises(ProcessManagerError):
            ProviderProcessManager.parse_command("  ")

    def test_shell_metacharacters_are_not_expanded(self):
        parts = ProviderProcessManager.parse_command('python -c "print(1); import os"')
        self.assertEqual(parts[0], "python")
        self.assertIn("print(1); import os", parts)


if __name__ == "__main__":
    unittest.main()
