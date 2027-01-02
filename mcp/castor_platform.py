"""Cross-platform helpers for Codex Relay Castor MCP server, hook, and CLI tools."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

WINDOWS = os.name == "nt"
POSIX_BIN_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin")


def configure_stdio() -> None:
    if WINDOWS:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")


def default_state_root() -> Path:
    override = os.environ.get("RELAY_CASTOR_STATE_DIR")
    if override and override.strip():
        return Path(override.strip()).expanduser().resolve()
    if os.environ.get("RELAY_CASTOR_USE_ISOLATED_PLUGIN_DATA") == "1":
        plugin_data = os.environ.get("PLUGIN_DATA")
        if plugin_data and plugin_data.strip():
            return Path(plugin_data.strip()).expanduser().resolve()
    # Always prefer a single shared state root across AGY Desktop and AGY CLI so both
    # monitor views display identical tasks, worktrees, degradation alerts, and settings.
    if WINDOWS and Path("D:/castor-logs").is_dir():
        return Path("D:/castor-logs/codex-relay-castor").resolve()
    return (Path.home() / ".gemini" / "codex-relay-castor").resolve()


def discover_legacy_state_roots(primary_root: Path) -> list[Path]:
    """Discover legacy split AGY Desktop / AGY CLI plugin_data roots for unified monitoring & cleanup.

    Returns an empty list when `RELAY_CASTOR_STATE_DIR` is explicitly set or when running under a
    temporary test directory.
    """
    if os.environ.get("RELAY_CASTOR_STATE_DIR"):
        return []
    import tempfile

    primary_resolved = primary_root.expanduser().resolve()
    try:
        tmp_resolved = Path(tempfile.gettempdir()).expanduser().resolve()
        if os.path.normcase(str(primary_resolved)).startswith(os.path.normcase(str(tmp_resolved))):
            return []
    except OSError:
        pass
    candidates: list[Path] = []
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data and plugin_data.strip():
        candidates.append(Path(plugin_data.strip()))
    if WINDOWS:
        candidates.extend(
            [
                Path("D:/Antigravity/cli/config/plugin_data/codex-relay-castor"),
                Path("D:/Antigravity/gemini/antigravity/plugin_data/codex-relay-castor"),
                Path.home() / ".gemini" / "antigravity" / "plugin_data" / "codex-relay-castor",
            ]
        )
    else:
        candidates.extend(
            [
                Path.home() / ".gemini" / "antigravity" / "plugin_data" / "codex-relay-castor",
                Path.home() / ".gemini" / "cli" / "plugin_data" / "codex-relay-castor",
            ]
        )

    seen = {os.path.normcase(str(primary_resolved))}
    found: list[Path] = []
    for raw in candidates:
        try:
            resolved = raw.expanduser().resolve()
        except OSError:
            continue
        key = os.path.normcase(str(resolved))
        if key in seen or not resolved.is_dir():
            continue
        if (resolved / "tasks").is_dir() or (resolved / "worktrees").is_dir():
            seen.add(key)
            found.append(resolved)
    return found


def codex_home_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


def executable_path(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    value = os.path.expanduser(value)
    if WINDOWS:
        suffix = Path(value).suffix.lower()
        if suffix not in ("", ".exe"):
            if os.path.isfile(value):
                return os.path.abspath(value)
            return None
        candidate = value if suffix == ".exe" else value + ".exe"
        if os.path.dirname(candidate):
            return os.path.abspath(candidate) if os.path.isfile(candidate) else None
        for directory in os.get_exec_path():
            cleaned = directory.strip('"')
            if not cleaned:
                continue
            path = os.path.join(cleaned, candidate)
            if os.path.isfile(path):
                return os.path.abspath(path)
        return None
    found = shutil.which(value)
    return os.path.abspath(found) if found else None


def build_env() -> dict[str, str]:
    env = os.environ.copy()
    if not WINDOWS:
        home = Path.home()
        extra_paths = (*POSIX_BIN_DIRS, str(home / ".local" / "bin"), str(home / ".cargo" / "bin"))
        parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        for p in extra_paths:
            if os.path.isdir(p) and p not in parts:
                parts.insert(0, p)
        env["PATH"] = os.pathsep.join(parts)
    return env


def find_codex(fallback_path: Optional[str] = None) -> Optional[str]:
    override = os.environ.get("CODEX_BIN")
    if override:
        resolved = executable_path(override)
        if resolved:
            return resolved
    if WINDOWS:
        candidates = ["codex.exe"]
        appdata = os.environ.get("APPDATA")
        if appdata:
            npm_openai = Path(appdata) / "npm" / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai"
            for arch_pkg, target_triple in (
                ("codex-win32-x64", "x86_64-pc-windows-msvc"),
                ("codex-win32-arm64", "aarch64-pc-windows-msvc"),
            ):
                base_vendor = npm_openai / arch_pkg / "vendor" / target_triple
                candidates.append(str(base_vendor / "codex" / "codex.exe"))
                candidates.append(str(base_vendor / "bin" / "codex.exe"))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(str(Path(local) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"))
        for candidate in candidates:
            if resolved := executable_path(candidate):
                return resolved
        found = shutil.which("codex.cmd") or shutil.which("codex")
        return os.path.abspath(found) if found else None

    home = Path.home()
    search_path = fallback_path or build_env().get("PATH")
    candidates = [
        shutil.which("codex", path=search_path),
        "/opt/homebrew/bin/codex",
        "/usr/local/bin/codex",
        str(home / ".local" / "bin" / "codex"),
        str(home / ".npm-global" / "bin" / "codex"),
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return os.path.abspath(path)
    return None


def find_opencode(fallback_path: Optional[str] = None) -> Optional[str]:
    """Locate the native `opencode` executable (preferring native binary over .ps1/.cmd shims on Windows)."""
    override = os.environ.get("OPENCODE_BIN")
    if override:
        resolved = executable_path(override)
        if resolved:
            return resolved
    if WINDOWS:
        candidates = ["opencode.exe"]
        appdata = os.environ.get("APPDATA")
        if appdata:
            npm_root = Path(appdata) / "npm" / "node_modules"
            candidates.extend(
                [
                    str(npm_root / "opencode-ai" / "node_modules" / "opencode-windows-x64" / "bin" / "opencode.exe"),
                    str(npm_root / "opencode-ai" / "node_modules" / "opencode-windows-x64-baseline" / "bin" / "opencode.exe"),
                    str(npm_root / "opencode-ai" / "bin" / "opencode.exe"),
                ]
            )
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(str(Path(local) / "Programs" / "opencode" / "opencode.exe"))
        for candidate in candidates:
            if resolved := executable_path(candidate):
                return resolved
        found = shutil.which("opencode.cmd") or shutil.which("opencode")
        return os.path.abspath(found) if found else None

    home = Path.home()
    search_path = fallback_path or build_env().get("PATH")
    candidates = [
        shutil.which("opencode", path=search_path),
        "/opt/homebrew/bin/opencode",
        "/usr/local/bin/opencode",
        str(home / ".opencode" / "bin" / "opencode"),
        str(home / ".local" / "bin" / "opencode"),
        str(home / ".npm-global" / "bin" / "opencode"),
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return os.path.abspath(path)
    return None


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as stream:
        if not WINDOWS:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
            return

        import msvcrt

        stream.seek(0)
        while True:
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass


def retry_file_access(operation: Any, *args: Any, **kwargs: Any) -> Any:
    if not WINDOWS:
        return operation(*args, **kwargs)
    deadline = time.monotonic() + 0.75
    while True:
        try:
            return operation(*args, **kwargs)
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            sharing = winerror in (5, 32, 33) or (winerror is None and exc.errno == errno.EACCES)
            if not sharing or time.monotonic() >= deadline:
                raise
            time.sleep(0.025)


def replace_file(source: Path, target: Path) -> None:
    retry_file_access(os.replace, source, target)


def read_json_file(path: Path) -> Any:
    return json.loads(retry_file_access(Path(path).read_text, encoding="utf-8"))


def atomic_write_json(path: Path, data: Any, *, indent: int = 2, retries: int = 5) -> None:
    """Atomically write JSON with Windows PermissionError/sharing backoff retry."""
    import tempfile

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
        last_exc: Optional[BaseException] = None
        for attempt in range(max(1, int(retries))):
            try:
                os.replace(tmp_path, target)
                return
            except OSError as exc:
                last_exc = exc
                winerror = getattr(exc, "winerror", None)
                is_retryable = isinstance(exc, PermissionError) or winerror in (5, 32, 33) or exc.errno == errno.EACCES
                if not is_retryable or attempt >= max(1, int(retries)) - 1:
                    raise
                time.sleep(0.04 * (2 ** attempt))
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def pid_alive(pid: Any, job_name: Optional[str] = None) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if WINDOWS:
        from windows_process import process_alive

        return process_alive(pid, job_name)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def is_regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except OSError:
        return False
