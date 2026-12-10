# Bounds the memory of the simplification worker (`simplify.run_worker`) on
# the platforms where it cannot lower its own limit (#5866, the follow-up to
# GHSA-3xw7-4r9f-3qf8).
#
# On Linux the worker lowers its own address-space limit (RLIMIT_AS) before it
# reads the page, and the kernel enforces it. The other two platforms need the
# parent's help:
#
# - macOS refuses every lowered memory rlimit (RLIMIT_AS, RLIMIT_DATA and
#   RLIMIT_RSS alike), so the parent watches the child instead: while it waits,
#   `readability_js._run` reads the child's physical footprint (the figure
#   Activity Monitor shows as its memory) every POLL_INTERVAL_SECONDS through
#   libproc's `proc_pid_rusage`, and kills it once that is over the limit.
#   Between two reads the child can grow by what it allocates in that time, so
#   the limit is enforced to within one poll.
# - Windows has no rlimits, but a job object can cap each process's committed
#   memory, and the kernel enforces it: an allocation past it fails, and the
#   worker exits with a MemoryError as it does on Linux. The child is put in a
#   job right after it starts, before it has read the page.
#
# Each platform's half is only reachable there: the macOS reader is exercised
# by the test suite on macOS, the job object on the Windows test leg.

from __future__ import annotations

import sys
from collections.abc import Callable

# How often the parent reads a watched child's memory.
POLL_INTERVAL_SECONDS = 0.05

# A child's memory in bytes, or None when it cannot be read (it has exited).
Reader = Callable[[int], "int | None"]


def watcher() -> Reader | None:
    """How to read a child's memory where the parent must watch it (macOS),
    or None where the kernel enforces the limit itself."""
    if sys.platform == "darwin":  # pragma: no cover  # macOS only
        return _darwin_footprint
    return None  # pragma: no cover  # Linux and Windows only


if sys.platform == "darwin":  # pragma: no cover  # macOS only
    import ctypes
    import ctypes.util

    class _RUsageInfoV0(ctypes.Structure):
        # `struct rusage_info_v0` in <sys/resource.h>.
        _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
            (name, ctypes.c_uint64)
            for name in (
                "ri_user_time",
                "ri_system_time",
                "ri_pkg_idle_wkups",
                "ri_interrupt_wkups",
                "ri_pageins",
                "ri_wired_size",
                "ri_resident_size",
                "ri_phys_footprint",
                "ri_proc_start_abstime",
                "ri_proc_exit_abstime",
            )
        ]

    _libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "libproc.dylib")
    _libproc.proc_pid_rusage.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(_RUsageInfoV0),
    ]
    _libproc.proc_pid_rusage.restype = ctypes.c_int
    _RUSAGE_INFO_V0 = 0

    def _darwin_footprint(pid: int) -> int | None:
        info = _RUsageInfoV0()
        if _libproc.proc_pid_rusage(pid, _RUSAGE_INFO_V0, ctypes.byref(info)) != 0:
            return None
        return int(info.ri_phys_footprint)


def limit_child(pid: int, limit: int) -> Callable[[], None]:
    """Cap the committed memory of the process ``pid`` at ``limit`` bytes
    where the platform has a kernel limit a parent can set (Windows); returns
    the function that releases it once the process has exited."""
    if sys.platform == "win32":  # pragma: no cover  # Windows only
        return _windows_job(pid, limit)
    return lambda: None


if sys.platform == "win32":  # pragma: no cover  # Windows only
    import ctypes
    from ctypes import wintypes

    class _BasicLimits(ctypes.Structure):
        # JOBOBJECT_BASIC_LIMIT_INFORMATION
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
            (name, ctypes.c_uint64)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class _ExtendedLimits(ctypes.Structure):
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    def _windows_job(pid: int, limit: int) -> Callable[[], None]:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        try:
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            limits.ProcessMemoryLimit = limit
            if not _kernel32.SetInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")
            process = _kernel32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid
            )
            if not process:
                raise OSError(ctypes.get_last_error(), "OpenProcess failed")
            try:
                if not _kernel32.AssignProcessToJobObject(job, process):
                    raise OSError(
                        ctypes.get_last_error(), "AssignProcessToJobObject failed"
                    )
            finally:
                _kernel32.CloseHandle(process)
        except BaseException:
            _kernel32.CloseHandle(job)
            raise
        return lambda: _kernel32.CloseHandle(job)
