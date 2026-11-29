"""Launch an explicitly selected local text-mode browser."""
import shutil
import subprocess
from urllib.parse import urlsplit


SUPPORTED_BROWSERS = ("lynx", "w3m", "links", "elinks")


class TextBrowserError(RuntimeError):
    pass


def launch_text_browser(url: str, browser: str | None = None,
                        which=shutil.which, run=subprocess.run) -> int:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise TextBrowserError("Only absolute HTTP and HTTPS URLs are supported.")
    if parsed.username or parsed.password:
        raise TextBrowserError("URLs containing embedded credentials are not allowed.")
    selected = (browser or "").strip().lower()
    candidates = (selected,) if selected else SUPPORTED_BROWSERS
    if any(name not in SUPPORTED_BROWSERS for name in candidates):
        raise TextBrowserError("Supported text browsers: " + ", ".join(SUPPORTED_BROWSERS))
    for name in candidates:
        executable = which(name)
        if executable:
            try:
                result = run([executable, url], check=False)
            except OSError as exc:
                raise TextBrowserError(f"Could not launch {name}: {exc}") from exc
            return int(result.returncode)
    raise TextBrowserError("No supported text browser was found. Install Lynx, w3m, Links, or ELinks.")
