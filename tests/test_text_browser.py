import unittest
from unittest.mock import Mock

from power_socket.text_browser import TextBrowserError, launch_text_browser


class TextBrowserTests(unittest.TestCase):
    def test_launches_selected_browser_without_shell(self):
        run = Mock(return_value=Mock(returncode=0))
        self.assertEqual(launch_text_browser("https://example.com", "lynx",
                                              which=lambda name: "C:/tools/lynx.exe",
                                              run=run), 0)
        run.assert_called_once_with(["C:/tools/lynx.exe", "https://example.com"], check=False)

    def test_auto_selects_first_available_text_browser(self):
        seen = []
        run = Mock(return_value=Mock(returncode=0))
        def which(name):
            seen.append(name)
            return "w3m.exe" if name == "w3m" else None
        launch_text_browser("https://example.com", which=which, run=run)
        self.assertEqual(seen, ["lynx", "w3m"])

    def test_invalid_url_and_browser_are_rejected(self):
        with self.assertRaises(TextBrowserError):
            launch_text_browser("file:///etc/passwd", which=lambda name: "browser")
        with self.assertRaises(TextBrowserError):
            launch_text_browser("https://example.com", "unknown")


if __name__ == "__main__":
    unittest.main()
