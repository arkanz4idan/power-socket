"""Best-effort OS device binding identifier (never stores the raw OS identifier)."""
import hashlib
import os
import platform
import uuid


def device_fingerprint() -> str:
    raw = ""
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
                raw = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        except (OSError, ImportError):
            raw = ""
    else:
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                with open(path, "r", encoding="ascii") as handle:
                    raw = handle.read().strip()
                if raw:
                    break
            except OSError:
                pass
    if not raw:
        raw = f"{platform.node()}:{uuid.getnode()}:{platform.system()}:{platform.machine()}"
    return hashlib.sha256(("PowerSocketDevice:v1:" + raw).encode("utf-8")).hexdigest()
