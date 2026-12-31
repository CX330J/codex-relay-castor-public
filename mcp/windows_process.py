"""Windows Job Objects and clean process-tree lifecycle helpers for Codex Relay Castor."""

from __future__ import annotations

import ctypes as ct
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes as wt
from pathlib import Path
from typing import Any, Optional

if os.name == "nt":
    kernel = ct.WinDLL("kernel32", use_last_error=True)

    def _kfn(name: str, result: Any, *parameters: Any) -> Any:
        fn = getattr(kernel, name)
        fn.restype = result
        fn.argtypes = parameters
        return fn

    create_job = _kfn("CreateJobObjectW", wt.HANDLE, wt.LPVOID, wt.LPCWSTR)
    open_job = _kfn("OpenJobObjectW", wt.HANDLE, wt.DWORD, wt.BOOL, wt.LPCWSTR)
    set_job_info = _kfn("SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD)
    query_job_info = _kfn(
        "QueryInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD, ct.POINTER(wt.DWORD)
    )
    assign_job = _kfn("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
    terminate_job = _kfn("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
    open_process = _kfn("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    open_thread = _kfn("OpenThread", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    is_process_in_job = _kfn("IsProcessInJob", wt.BOOL, wt.HANDLE, wt.HANDLE, ct.POINTER(wt.BOOL))
    wait_for_handle = _kfn("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    cancel_io_ex = _kfn("CancelIoEx", wt.BOOL, wt.HANDLE, wt.LPVOID)
    cancel_synchronous_io = _kfn("CancelSynchronousIo", wt.BOOL, wt.HANDLE)
    close_handle = _kfn("CloseHandle", wt.BOOL, wt.HANDLE)
    global_memory_status_ex = _kfn("GlobalMemoryStatusEx", wt.BOOL, wt.LPVOID)

    user32 = ct.WinDLL("user32", use_last_error=True)
    get_last_input_info = user32.GetLastInputInfo
    get_last_input_info.restype = wt.BOOL
    get_last_input_info.argtypes = [wt.LPVOID]
    get_tick_count = _kfn("GetTickCount", wt.DWORD)


class LastInputInfo(ct.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


class MemoryStatusEx(ct.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD),
        ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ct.c_ulonglong),
        ("ullAvailPhys", ct.c_ulonglong),
        ("ullTotalPageFile", ct.c_ulonglong),
        ("ullAvailPageFile", ct.c_ulonglong),
        ("ullTotalVirtual", ct.c_ulonglong),
        ("ullAvailVirtual", ct.c_ulonglong),
        ("ullAvailExtendedVirtual", ct.c_ulonglong),
    ]


def get_system_activity_snapshot() -> dict[str, Any]:
    """Return zero-overhead host idle seconds (keyboard/mouse) and available physical RAM (MiB)."""
    if os.name != "nt":
        return {"idle_seconds": 0.0, "avail_mem_mb": 16384, "total_mem_mb": 32768, "mem_load_percent": 50}
    idle_sec = 0.0
    try:
        lii = LastInputInfo()
        lii.cbSize = ct.sizeof(lii)
        if get_last_input_info(ct.byref(lii)):
            now_tick = int(get_tick_count())
            elapsed_ms = (now_tick - int(lii.dwTime)) & 0xFFFFFFFF
            idle_sec = round(elapsed_ms / 1000.0, 1)
    except Exception:
        idle_sec = 0.0

    avail_mb = 16384
    total_mb = 32768
    mem_load = 50
    try:
        ms = MemoryStatusEx()
        ms.dwLength = ct.sizeof(ms)
        if global_memory_status_ex(ct.byref(ms)):
            avail_mb = int(ms.ullAvailPhys // (1024 * 1024))
            total_mb = int(ms.ullTotalPhys // (1024 * 1024))
            mem_load = int(ms.dwMemoryLoad)
    except Exception:
        pass
    return {
        "idle_seconds": idle_sec,
        "avail_mem_mb": avail_mb,
        "total_mem_mb": total_mb,
        "mem_load_percent": mem_load,
    }


def resolve_adaptive_resource_profile(
    settings: dict[str, Any],
    *,
    snapshot: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Dynamically adapt priority, CPU cap, Job memory, V8 heap, and Node concurrency to host state.

    - Foreground active (mouse/keyboard idle < idle_threshold_sec): strict office-protection caps.
    - Unattended (idle >= idle_threshold_sec and avail RAM >= 10 GiB): auto-relax for higher throughput.
    - Memory pressure (avail RAM < 5 GiB or mem load >= 85%): emergency throttle to protect desktop.
    """
    base_priority = str(settings.get("low_cpu_priority") or "idle")
    base_threads = int(settings.get("low_cpu_thread_limit", 2))
    base_job_mem = int(settings.get("job_memory_limit_mb", 3072))
    base_cpu_rate = int(settings.get("job_cpu_rate_percent", 35))
    base_node_heap = int(settings.get("node_max_old_space_mb", 2048))
    base_node_conc = int(settings.get("node_concurrency_limit", 4))

    if not settings.get("adaptive_resource_scaling", True):
        return {
            "mode": "static",
            "priority_mode": base_priority,
            "thread_limit": base_threads,
            "job_memory_limit_mb": base_job_mem,
            "job_cpu_rate_percent": base_cpu_rate,
            "node_max_old_space_mb": base_node_heap,
            "node_concurrency_limit": base_node_conc,
        }

    snap = snapshot if isinstance(snapshot, dict) else get_system_activity_snapshot()
    idle_sec = float(snap.get("idle_seconds") or 0.0)
    avail_mb = int(snap.get("avail_mem_mb") or 0)
    mem_load = int(snap.get("mem_load_percent") or 0)
    idle_threshold = max(30, int(settings.get("adaptive_idle_threshold_sec", 180)))

    # Emergency memory protection always takes precedence (still leaves enough headroom for normal tests)
    if avail_mb < 5120 or mem_load >= 85:
        return {
            "mode": "memory_pressure",
            "priority_mode": "idle",
            "thread_limit": 1,
            "job_memory_limit_mb": min(base_job_mem, 2048) if base_job_mem > 0 else 2048,
            "job_cpu_rate_percent": min(base_cpu_rate, 20) if base_cpu_rate > 0 else 20,
            "node_max_old_space_mb": min(base_node_heap, 1024) if base_node_heap > 0 else 1024,
            "node_concurrency_limit": max(1, min(base_node_conc, 2)) if base_node_conc > 0 else 0,
            "snapshot": snap,
        }

    # Unattended high-throughput boost when user is away and RAM is plentiful
    if idle_sec >= idle_threshold and avail_mb >= 10240:
        return {
            "mode": "unattended_boost",
            "priority_mode": "below_normal" if base_priority == "idle" else base_priority,
            "thread_limit": min(4, max(base_threads, base_threads + 1)),
            "job_memory_limit_mb": min(6144, max(4096, int(base_job_mem * 1.35))) if base_job_mem > 0 else 0,
            "job_cpu_rate_percent": min(65, base_cpu_rate * 2) if base_cpu_rate > 0 else 0,
            "node_max_old_space_mb": min(3072, int(base_node_heap * 1.5)) if base_node_heap > 0 else 0,
            "node_concurrency_limit": min(8, base_node_conc * 2) if base_node_conc > 0 else 0,
            "snapshot": snap,
        }

    # Default foreground-friendly office mode (fast for normal ArkTS builds, smooth for desktop)
    return {
        "mode": "foreground_office",
        "priority_mode": base_priority,
        "thread_limit": base_threads,
        "job_memory_limit_mb": base_job_mem,
        "job_cpu_rate_percent": base_cpu_rate,
        "node_max_old_space_mb": base_node_heap,
        "node_concurrency_limit": base_node_conc,
        "snapshot": snap,
    }

JOB_OBJECT_QUERY = 0x0004
JOB_OBJECT_TERMINATE = 0x0008
JOB_OBJECT_LIMIT_PRIORITY_CLASS = 0x00000020
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
IDLE_PRIORITY_CLASS = 0x00000040
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION = 15
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
THREAD_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
WAIT_TIMEOUT = 258
ERROR_ACCESS_DENIED = 5
JOB_PREFIX = "Local\\RelayCastor-"
CANCEL_EXIT_CODE = 0xC0D30001


class BasicLimitInformation(ct.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ct.c_longlong),
        ("PerJobUserTimeLimit", ct.c_longlong),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ct.c_size_t),
        ("MaximumWorkingSetSize", ct.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ct.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class BasicAccountingInformation(ct.Structure):
    _fields_ = [
        ("TotalUserTime", ct.c_longlong),
        ("TotalKernelTime", ct.c_longlong),
        ("ThisPeriodTotalUserTime", ct.c_longlong),
        ("ThisPeriodTotalKernelTime", ct.c_longlong),
        ("TotalPageFaultCount", wt.DWORD),
        ("TotalProcesses", wt.DWORD),
        ("ActiveProcesses", wt.DWORD),
        ("TotalTerminatedProcesses", wt.DWORD),
    ]


class ExtendedLimitInformation(ct.Structure):
    _fields_ = [
        ("BasicLimitInformation", BasicLimitInformation),
        ("IoCounters", ct.c_ulonglong * 6),
        ("ProcessMemoryLimit", ct.c_size_t),
        ("JobMemoryLimit", ct.c_size_t),
        ("PeakProcessMemoryUsed", ct.c_size_t),
        ("PeakJobMemoryUsed", ct.c_size_t),
    ]


class CpuRateControlInformation(ct.Structure):
    _fields_ = [
        ("ControlFlags", wt.DWORD),
        ("CpuRate", wt.DWORD),
    ]


def _resolve_priority_class(low_cpu_mode: bool, priority_mode: str = "idle") -> int:
    if not low_cpu_mode:
        return 0
    mode = (priority_mode or "idle").strip().lower()
    if mode == "normal":
        return 0
    if mode == "below_normal":
        return BELOW_NORMAL_PRIORITY_CLASS
    return IDLE_PRIORITY_CLASS


class Job:
    def __init__(
        self,
        *,
        low_cpu_mode: bool = False,
        priority_mode: str = "idle",
        memory_limit_mb: int = 0,
        cpu_rate_percent: int = 0,
    ) -> None:
        self.name = JOB_PREFIX + uuid.uuid4().hex
        self.lock = threading.Lock()
        self.handle = create_job(None, self.name)
        if not self.handle:
            raise ct.WinError(ct.get_last_error())

        priority_class = _resolve_priority_class(low_cpu_mode, priority_mode)
        mem_bytes = max(0, int(memory_limit_mb)) * 1024 * 1024 if low_cpu_mode and memory_limit_mb > 0 else 0

        flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if priority_class:
            flags |= JOB_OBJECT_LIMIT_PRIORITY_CLASS
        if mem_bytes > 0:
            flags |= JOB_OBJECT_LIMIT_JOB_MEMORY

        info = ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = flags
        if priority_class:
            info.BasicLimitInformation.PriorityClass = priority_class
        if mem_bytes > 0:
            info.JobMemoryLimit = mem_bytes

        ok = set_job_info(self.handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ct.byref(info), ct.sizeof(info))
        if not ok and (priority_class or mem_bytes > 0):
            # Retry with memory cap only if OS policy rejects priority override, else fall back to kill-on-close
            info = ExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | (
                JOB_OBJECT_LIMIT_JOB_MEMORY if mem_bytes > 0 else 0
            )
            if mem_bytes > 0:
                info.JobMemoryLimit = mem_bytes
            ok = set_job_info(self.handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ct.byref(info), ct.sizeof(info))
        if not ok:
            info = ExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = set_job_info(self.handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ct.byref(info), ct.sizeof(info))
        if not ok:
            err = ct.get_last_error()
            self.close()
            raise ct.WinError(err)

        # Optional per-job hard CPU rate cap (1..100% -> 100..10000 in 1/100th percent units)
        if low_cpu_mode and 1 <= int(cpu_rate_percent) <= 100:
            rate_info = CpuRateControlInformation()
            rate_info.ControlFlags = JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
            rate_info.CpuRate = int(cpu_rate_percent) * 100
            # Best-effort: ignore if nested job or OS edition disallows CPU rate control
            set_job_info(self.handle, JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION, ct.byref(rate_info), ct.sizeof(rate_info))

    def assign(self, pid: int) -> None:
        proc = open_process(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not proc:
            raise ct.WinError(ct.get_last_error())
        try:
            if not assign_job(self.handle, proc):
                raise ct.WinError(ct.get_last_error())
        finally:
            close_handle(proc)

    def terminate(self) -> bool:
        with self.lock:
            return bool(self.handle and terminate_job(self.handle, CANCEL_EXIT_CODE))

    def wait_until_empty(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        info = BasicAccountingInformation()
        while True:
            if not query_job_info(
                self.handle, JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION, ct.byref(info), ct.sizeof(info), None
            ):
                raise ct.WinError(ct.get_last_error())
            if info.ActiveProcesses == 0:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Windows Job Object still has active processes")
            time.sleep(0.01)

    def close(self) -> None:
        with self.lock:
            if self.handle:
                close_handle(self.handle)
                self.handle = None


def launch_in_job(
    command: list[str],
    *,
    input_path: Optional[Path] = None,
    keep_job_open: bool = False,
    low_cpu_mode: bool = False,
    priority_mode: str = "idle",
    memory_limit_mb: int = 0,
    cpu_rate_percent: int = 0,
    **options: Any,
) -> subprocess.Popen[bytes]:
    """Launch a child process inside a Windows Job Object with KILL_ON_JOB_CLOSE and optional CPU/memory caps."""
    job = Job(
        low_cpu_mode=low_cpu_mode,
        priority_mode=priority_mode,
        memory_limit_mb=memory_limit_mb,
        cpu_rate_percent=cpu_rate_percent,
    )
    process: Optional[subprocess.Popen[bytes]] = None
    priority_class = _resolve_priority_class(low_cpu_mode, priority_mode)
    creationflags = subprocess.CREATE_NO_WINDOW | priority_class
    try:
        launcher = [sys.executable, str(Path(__file__).absolute()), str(input_path or ""), *command]
        process = subprocess.Popen(
            launcher,
            stdin=subprocess.PIPE,
            creationflags=creationflags,
            **options,
        )
        job.assign(process.pid)
        setattr(process, "castor_job", job)
        assert process.stdin is not None
        process.stdin.write(b"1")
        process.stdin.flush()
        if input_path is not None:
            process.stdin.close()
    except BaseException:
        job.close()
        if process is not None:
            process.kill()
            process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        raise

    def release_job() -> None:
        assert process is not None
        process.wait()
        job.close()

    if not keep_job_open:
        threading.Thread(target=release_job, daemon=True).start()
    return process


def valid_job_name(name: Any) -> bool:
    return isinstance(name, str) and bool(re.fullmatch(re.escape(JOB_PREFIX) + r"[0-9a-f]{32}", name))


def _member(process: Any, job: Any) -> bool:
    in_job = wt.BOOL()
    return bool(is_process_in_job(process, job, ct.byref(in_job)) and in_job.value)


def process_alive(pid: int, job_name: Optional[str] = None) -> bool:
    if os.name != "nt" or pid > 0xFFFFFFFF:
        return False
    job = None
    if job_name is not None:
        if not valid_job_name(job_name):
            return False
        job = open_job(JOB_OBJECT_QUERY, False, job_name)
        if not job:
            return False
    process = open_process(SYNCHRONIZE | (PROCESS_QUERY_LIMITED_INFORMATION if job else 0), False, pid)
    try:
        if not process:
            return not job and ct.get_last_error() == ERROR_ACCESS_DENIED
        return wait_for_handle(process, 0) == WAIT_TIMEOUT and (not job or _member(process, job))
    finally:
        if process:
            close_handle(process)
        if job:
            close_handle(job)


def terminate_recorded_job(pid: int, job_name: Optional[str]) -> bool:
    if os.name != "nt" or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF or not valid_job_name(job_name):
        return False
    job = open_job(JOB_OBJECT_QUERY | JOB_OBJECT_TERMINATE, False, job_name)
    if not job:
        return False
    process = open_process(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    try:
        if not process or wait_for_handle(process, 0) != WAIT_TIMEOUT or not _member(process, job):
            return False
        return bool(terminate_job(job, CANCEL_EXIT_CODE))
    finally:
        if process:
            close_handle(process)
        close_handle(job)


def cancel_blocking_pipe_read(stream: Any, reader_thread: Optional[threading.Thread] = None) -> bool:
    """Cancel a blocking synchronous ReadFile on a Windows pipe without touching UCRT fd locks.

    When a detached grandchild (e.g. hdc.exe / adb.exe) inherits the write-end of a child
    process's stdout pipe, EOF never arrives even after the child exits. Calling
    `stream.close()` while a reader thread is blocked inside `_read(fd)` deadlocks forever on
    Windows UCRT's per-fd lock. CancelIoEx / CancelSynchronousIo aborts the pending ReadFile
    so the reader thread exits cleanly first.
    """
    if os.name != "nt":
        return False
    cancelled = False
    if stream is not None:
        try:
            import msvcrt

            fd = stream.fileno()
            handle = msvcrt.get_osfhandle(fd)
            if handle and cancel_io_ex(wt.HANDLE(handle), None):
                cancelled = True
        except Exception:
            pass
    if reader_thread is not None and reader_thread.is_alive():
        tid = getattr(reader_thread, "native_id", None)
        if isinstance(tid, int) and tid > 0:
            h_thread = open_thread(THREAD_TERMINATE, False, tid)
            if h_thread:
                try:
                    if cancel_synchronous_io(h_thread):
                        cancelled = True
                except Exception:
                    pass
                finally:
                    close_handle(h_thread)
    return cancelled


def _launcher_main() -> int:
    """Gate child launch until parent finishes assigning this process to its Job Object."""
    if len(sys.argv) < 3:
        return 2
    input_path_arg = sys.argv[1]
    cmd = sys.argv[2:]
    # Must use unbuffered os.read(0, 1) so no subsequent JSON-RPC bytes are buffered away from child stdin.
    gate = os.read(0, 1)
    if gate != b"1":
        return 1
    stdin_stream = open(input_path_arg, "rb") if input_path_arg else None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=stdin_stream if stdin_stream is not None else 0,
            stdout=1,
            stderr=2,
        )
        return proc.wait()
    finally:
        if stdin_stream is not None:
            stdin_stream.close()


if __name__ == "__main__":
    raise SystemExit(_launcher_main())
