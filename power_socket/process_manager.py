"""Safe lifecycle management for provider processes started by Power Socket."""
from __future__ import annotations

import os
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable


class ProcessManagerError(RuntimeError):
    """Raised when a managed provider process cannot be started safely."""


@dataclass
class ManagedProcess:
    profile_name: str
    provider: str
    endpoint: str
    command: tuple[str, ...]
    process: subprocess.Popen
    started_at: float
    job_handle: int | None = None


class ProviderProcessManager:
    """Own only processes launched by this instance; never stop external services."""

    def __init__(self, readiness_check: Callable[[str, str], bool],
                 startup_timeout: float = 12.0, poll_interval: float = 0.25):
        self._readiness_check = readiness_check
        self.startup_timeout = max(0.1, startup_timeout)
        self.poll_interval = max(0.05, poll_interval)
        self._lock = threading.RLock()
        self._owned: dict[tuple[str, str], ManagedProcess] = {}
        self._closed = False

    @staticmethod
    def parse_command(command: str) -> tuple[str, ...]:
        if not isinstance(command, str) or not command.strip():
            raise ProcessManagerError("Service command cannot be empty.")
        try:
            parsed = shlex.split(command, posix=True)
        except ValueError as exc:
            raise ProcessManagerError(f"Invalid service command: {exc}") from exc
        if not parsed or any("\x00" in part for part in parsed):
            raise ProcessManagerError("Invalid service command.")
        return tuple(parsed)

    @staticmethod
    def _assign_windows_job(process: subprocess.Popen) -> int | None:
        if os.name != "nt":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            class BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class IoCounters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_ulonglong) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class ExtendedLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", BasicLimit),
                    ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return None
            info = ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle, 9, ctypes.byref(info), ctypes.sizeof(info)
            )
            if not ok or not kernel32.AssignProcessToJobObject(
                handle, wintypes.HANDLE(int(process._handle))
            ):
                kernel32.CloseHandle(handle)
                return None
            return int(handle.value if hasattr(handle, "value") else handle)
        except (AttributeError, OSError, TypeError, ValueError):
            return None

    @staticmethod
    def _close_windows_job(handle: int) -> None:
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(wintypes.HANDLE(handle))
        except (AttributeError, OSError, TypeError, ValueError):
            pass

    @staticmethod
    def _key(profile_name: str, endpoint: str) -> tuple[str, str]:
        return profile_name.casefold(), endpoint.rstrip("/").casefold()

    @staticmethod
    def _validate_local_endpoint(endpoint: str) -> None:
        from urllib.parse import urlsplit
        import ipaddress

        if not isinstance(endpoint, str) or len(endpoint) > 2048:
            raise ProcessManagerError("Automatic Start Service requires a valid local endpoint.")
        try:
            parsed = urlsplit(endpoint.strip())
            host = parsed.hostname
            if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
                raise ValueError("invalid endpoint")
            try:
                address = ipaddress.ip_address(host)
                local = address.is_loopback
            except ValueError:
                local = host.casefold() == "localhost"
            if not local:
                raise ProcessManagerError(
                    "Automatic Start Service is restricted to localhost/loopback provider endpoints."
                )
        except ValueError as exc:
            raise ProcessManagerError("Automatic Start Service requires a valid local HTTP(S) endpoint.") from exc

    def is_owned(self, profile_name: str, endpoint: str) -> bool:
        with self._lock:
            item = self._owned.get(self._key(profile_name, endpoint))
            return bool(item and item.process.poll() is None)

    def start(self, profile_name: str, provider: str, endpoint: str,
              command: str) -> bool:
        """Start only when not already ready. False means an external service is ready."""
        self._validate_local_endpoint(endpoint)
        key = self._key(profile_name, endpoint)
        with self._lock:
            if self._closed:
                raise ProcessManagerError("Process manager is closed.")
            existing = self._owned.get(key)
            if existing and existing.process.poll() is None:
                return True
            if self._readiness_check(provider, endpoint):
                return False
            argv = self.parse_command(command)
            kwargs = {
                "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL, "shell": False, "close_fds": True,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True
            try:
                process = subprocess.Popen(argv, **kwargs)
            except OSError as exc:
                raise ProcessManagerError(f"Could not start provider service: {exc}") from exc
            job_handle = self._assign_windows_job(process)
            managed = ManagedProcess(profile_name, provider, endpoint, argv, process,
                                     time.monotonic(), job_handle)
            self._owned[key] = managed

        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                if managed.job_handle is not None:
                    self._close_windows_job(managed.job_handle)
                    managed.job_handle = None
                self._forget_if_same(key, process)
                raise ProcessManagerError(
                    f"Provider service exited during startup (exit code {process.returncode})."
                )
            try:
                if self._readiness_check(provider, endpoint):
                    return True
            except Exception:
                pass
            time.sleep(self.poll_interval)

        self._stop_one(key, managed)
        raise ProcessManagerError("Provider service did not become ready before the startup timeout.")

    def _forget_if_same(self, key, process) -> None:
        with self._lock:
            current = self._owned.get(key)
            if current and current.process is process:
                self._owned.pop(key, None)

    def _stop_one(self, key, managed: ManagedProcess) -> None:
        process = managed.process
        if process.poll() is not None:
            if managed.job_handle is not None:
                self._close_windows_job(managed.job_handle)
                managed.job_handle = None
            self._forget_if_same(key, process)
            return
        if os.name == "nt":
            if managed.job_handle is not None:
                try:
                    process.send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
                except (OSError, ValueError):
                    process.terminate()
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
                # Closing a KILL_ON_JOB_CLOSE job terminates any remaining child processes.
                self._close_windows_job(managed.job_handle)
                managed.job_handle = None
            else:
                taskkill = os.path.join(
                    os.environ.get("SystemRoot", "C:" + os.sep + "Windows"),
                    "System32", "taskkill.exe",
                )
                if os.path.isfile(taskkill):
                    try:
                        subprocess.run([taskkill, "/PID", str(process.pid), "/T", "/F"],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=3.0, check=False)
                    except (OSError, subprocess.TimeoutExpired):
                        process.kill()
                else:
                    process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                process.terminate()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    process.kill()
            else:
                process.kill()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        self._forget_if_same(key, process)

    def stop_profile(self, profile_name: str) -> None:
        with self._lock:
            matches = [(key, item) for key, item in self._owned.items()
                       if key[0] == profile_name.casefold()]
        for key, item in matches:
            self._stop_one(key, item)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            owned = list(self._owned.items())
        for key, item in owned:
            self._stop_one(key, item)

    def snapshot(self) -> tuple[ManagedProcess, ...]:
        with self._lock:
            return tuple(item for item in self._owned.values() if item.process.poll() is None)
