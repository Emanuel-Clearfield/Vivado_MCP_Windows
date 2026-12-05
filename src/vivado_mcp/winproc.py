"""Windows process-tree control with Job Objects (no pywin32 needed).

`vitis -s` starts a Java "Vitis server" (RigelApp) that outlives the script and keeps the
workspace locked ("The workspace ... is already in use"). Starting the job SUSPENDED, putting it
in a Job Object and only then resuming it means every descendant is in the job, so
terminate() removes the whole tree. On non-Windows systems these helpers do nothing.
"""

from __future__ import annotations

import ctypes
import os
import subprocess

CREATE_SUSPENDED = 0x00000004
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_KILL_ON_JOB_CLOSE = 0x00002000
_EXTENDED_LIMIT_INFO = 9


if os.name == "nt":
    from ctypes import wintypes

    class _BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (n, ctypes.c_uint64)
            for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )
        ]  # fmt: skip

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimit),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]


def pid_alive(pid: int) -> bool:
    """True if a process with this id is running (Windows: OpenProcess + exit code)."""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        ok = _k32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    finally:
        _k32.CloseHandle(handle)


def open_log_window(path, title: str, intro: str, tail: int = 50) -> str:
    """Open a PowerShell window that follows a log file (Get-Content -Wait), once per file.

    The window only READS the file: whatever happens in it (closed, frozen by a click that
    starts console "Select" mode, mode changed by another program) never blocks the program
    writing the log. Its pid is kept in <log>.viewer so a restarted MCP server does not open a
    second one. Returns opened | already_open | unsupported | failed: <reason>.
    """
    from pathlib import Path  # noqa: PLC0415

    path = Path(path)
    if os.name != "nt":
        return "unsupported"  # no reliable way to open a terminal window on every desktop
    pid_file = path.with_suffix(".viewer")
    try:
        if pid_alive(int(pid_file.read_text().strip())):
            return "already_open"
    except (OSError, ValueError):
        pass
    if any("'" in x for x in (str(path), title, intro)):
        return "failed: quote in the path or title"
    script = (
        f"$host.UI.RawUI.WindowTitle = '{title}'; "
        f"Write-Host '{intro}' -ForegroundColor Cyan; "
        f"Get-Content -Wait -Tail {int(tail)} -Encoding UTF8 '{path}'"
    )
    cmd = ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit",
           "-Command", script]  # fmt: skip
    base = subprocess.CREATE_NEW_CONSOLE  # type: ignore[attr-defined]
    proc = None
    err: Exception | None = None
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):  # survive MCP server restarts if allowed
        try:
            proc = subprocess.Popen(cmd, creationflags=flags, close_fds=True)
            break
        except OSError as exc:
            err = exc
    if proc is None:
        return f"failed: {err}"
    try:
        pid_file.write_text(str(proc.pid))
    except OSError:
        pass
    return "opened"


class ProcessTree:
    """Popen wrapper whose whole descendant tree can be terminated (Windows Job Object)."""

    def __init__(self, cmd: list[str], **popen_kwargs) -> None:
        self._job = None
        if os.name != "nt":
            self.proc = subprocess.Popen(cmd, start_new_session=True, **popen_kwargs)
            return
        flags = popen_kwargs.pop("creationflags", 0)
        self.proc = subprocess.Popen(cmd, creationflags=flags | CREATE_SUSPENDED, **popen_kwargs)
        try:
            job = _k32.CreateJobObjectW(None, None)
            if job:
                info = _ExtendedLimit()
                info.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
                _k32.SetInformationJobObject(
                    job, _EXTENDED_LIMIT_INFO, ctypes.byref(info), ctypes.sizeof(info)
                )
                if _k32.AssignProcessToJobObject(job, int(self.proc._handle)):  # type: ignore[attr-defined]
                    self._job = job
                else:
                    _k32.CloseHandle(job)
        finally:
            _ntdll.NtResumeProcess(int(self.proc._handle))  # type: ignore[attr-defined]

    def terminate_tree(self) -> None:
        """Kill the process and everything it started (including detached servers)."""
        if os.name != "nt":
            import signal  # noqa: PLC0415

            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
            return
        if self._job:
            _k32.TerminateJobObject(self._job, 1)
            _k32.CloseHandle(self._job)
            self._job = None
        elif self.proc.poll() is None:
            self.proc.kill()
