"""Global OS-level concurrency gate shim for `node` child processes across concurrent Codex workers.

Allows 50+ Codex CLI tasks to think/edit concurrently while bounding the number of simultaneous
heavy `node` processes (e.g. ArkTS/TS test runners, tsc, hvigor) to `RELAY_NODE_CONCURRENCY_LIMIT`
(default 3). Uses non-blocking OS file locks (`msvcrt.locking` on Windows / `fcntl.flock` on POSIX)
so crashed or OOM-killed workers release their slot automatically with zero deadlock risk.
Nested child `node` spawns inside an already-admitted parent bypass re-acquiring a slot.
"""

from __future__ import annotations

import errno
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, TextIO

WINDOWS = os.name == "nt"


def _try_lock_slot(slot_path: Path) -> tuple[Optional[TextIO], bool]:
    """Return `(handle, contended)`. If `contended` is False and `handle` is None, a fatal I/O error occurred."""
    try:
        slot_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(slot_path, "a+b")
    except OSError:
        return None, False
    try:
        if WINDOWS:
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh, False  # type: ignore[return-value]
    except OSError as exc:
        fh.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return None, True
        return None, False


def _release_slot(fh: Optional[TextIO]) -> None:
    if fh is None:
        return
    try:
        if WINDOWS:
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        pass


_MCP_DIR = str(Path(__file__).resolve().parent)
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

LIGHTWEIGHT_BYPASS_FLAGS = frozenset(("--version", "-v", "--check", "-c", "--help", "-h"))


def _is_lightweight_command(argv: list[str]) -> bool:
    """Fast-path zero-queue bypass for tiny syntax checks / version probes (`node --check`, `node -v`)."""
    for arg in argv[:3]:
        if arg in LIGHTWEIGHT_BYPASS_FLAGS:
            return True
    return False


def _dynamic_slot_limit(base_limit: int) -> tuple[int, int]:
    """Return `(effective_slot_limit, avail_mem_mb)` based on foreground activity & free RAM."""
    if not WINDOWS or os.environ.get("RELAY_ADAPTIVE_SCALING", "0") != "1":
        return max(1, base_limit), 16384
    try:
        from windows_process import get_system_activity_snapshot

        snap = get_system_activity_snapshot()
        idle_sec = float(snap.get("idle_seconds") or 0.0)
        avail_mb = int(snap.get("avail_mem_mb") or 0)
        mem_load = int(snap.get("mem_load_percent") or 0)
        try:
            idle_th = max(30, int(os.environ.get("RELAY_ADAPTIVE_IDLE_SEC") or "180"))
        except ValueError:
            idle_th = 180
        if avail_mb < 5120 or mem_load >= 85:
            return max(1, min(base_limit, 2)), avail_mb
        if idle_sec >= idle_th and avail_mb >= 10240:
            return min(8, base_limit * 2), avail_mb
        return max(1, base_limit), avail_mb
    except Exception:
        return max(1, base_limit), 16384


def acquire_slot(gate_dir: Path, limit: int, *, max_wait_sec: float = 90.0) -> Optional[TextIO]:
    started = time.monotonic()
    last_probe_mono = 0.0
    eff_limit, avail_mb = max(1, limit), 16384
    while True:
        now = time.monotonic()
        if now - last_probe_mono >= 1.0 or last_probe_mono == 0.0:
            eff_limit, avail_mb = _dynamic_slot_limit(limit)
            last_probe_mono = now
        slots = [gate_dir / f"slot-{i}.lock" for i in range(max(1, eff_limit))]
        order = list(slots)
        random.shuffle(order)
        any_contended = False
        for sp in order:
            fh, contended = _try_lock_slot(sp)
            if fh is not None:
                return fh
            if contended:
                any_contended = True
        if not any_contended:
            # Gate directory is unwritable or locking is unsupported; degrade gracefully instead of spinning forever
            return None
        # Anti-starvation safeguard: if a worker waited >90s and RAM is still safe (>=4GiB), let it run
        if max_wait_sec > 0 and (now - started) >= max_wait_sec and avail_mb >= 4096:
            return None
        time.sleep(0.08 + random.random() * 0.07)


def _run_node_with_job_cap(args: list[str], child_env: dict[str, str]) -> int:
    """Launch real `node.exe` inside a direct Windows Job Object so Store pwsh.exe Job-escape cannot bypass caps."""
    if not WINDOWS:
        completed = subprocess.run(args, env=child_env)
        return int(completed.returncode)

    try:
        mem_mb = int(child_env.get("RELAY_NODE_JOB_MEMORY_MB") or "3072")
    except ValueError:
        mem_mb = 3072
    try:
        cpu_pct = int(child_env.get("RELAY_NODE_CPU_RATE_PCT") or "35")
    except ValueError:
        cpu_pct = 35
    prio_mode = str(child_env.get("RELAY_NODE_PRIORITY_MODE") or "idle")
    low_cpu = child_env.get("RELAY_LOW_CPU_MODE", "1") == "1"

    job = None
    creationflags = 0
    if low_cpu and (mem_mb > 0 or cpu_pct > 0 or prio_mode != "normal"):
        try:
            from windows_process import Job, _resolve_priority_class

            job = Job(
                low_cpu_mode=True,
                priority_mode=prio_mode,
                memory_limit_mb=max(0, mem_mb),
                cpu_rate_percent=max(0, min(100, cpu_pct)),
            )
            creationflags = _resolve_priority_class(True, prio_mode)
        except Exception:
            job = None

    proc = subprocess.Popen(args, env=child_env, creationflags=creationflags)
    if job is not None:
        try:
            job.assign(proc.pid)
        except Exception:
            pass
    try:
        return int(proc.wait())
    finally:
        if job is not None:
            try:
                job.close()
            except Exception:
                pass


def main() -> int:
    real_node = os.environ.get("RELAY_REAL_NODE", "").strip()
    if not real_node or not os.path.isfile(real_node):
        sys.stderr.write("codex-relay-castor node_gate: RELAY_REAL_NODE is missing or invalid.\n")
        return 127

    args = [real_node, *sys.argv[1:]]
    child_env = os.environ.copy()

    try:
        depth = int(child_env.get("RELAY_NODE_GATE_DEPTH") or "0")
    except ValueError:
        depth = 0
    try:
        limit = int(child_env.get("RELAY_NODE_CONCURRENCY_LIMIT") or "4")
    except ValueError:
        limit = 4

    gate_dir_raw = child_env.get("RELAY_NODE_GATE_DIR", "").strip()
    if depth >= 1 or limit <= 0 or not gate_dir_raw or _is_lightweight_command(sys.argv[1:]):
        return _run_node_with_job_cap(args, child_env)

    slot_fh = acquire_slot(Path(gate_dir_raw), limit)
    child_env["RELAY_NODE_GATE_DEPTH"] = str(depth + 1)
    try:
        return _run_node_with_job_cap(args, child_env)
    finally:
        _release_slot(slot_fh)


if __name__ == "__main__":
    raise SystemExit(main())
