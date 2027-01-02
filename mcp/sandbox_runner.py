"""Layered sandbox execution helpers for Codex Relay Castor:
- L1 (default): `host_isolated` — reuses host Codex CLI & CODEX_HOME untouched (zero mutation to
  ~/.codex/config.toml), strips unrelated host cloud secret env vars, and enforces workspace-write
  sandbox boundaries + approvalsReviewer="user".
- L2 (optional): `docker_sandbox` — strict Docker container mount isolation with
  dangerous-path blocking and Windows Docker Desktop >= 4.98.0 / WSL >= 3.0.3 safety check.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from castor_platform import WINDOWS, build_env, file_lock, replace_file

# Host secret env vars unrelated to building code or running Codex — stripped in L1 mode.
STRIPPED_ENV_EXACT = {
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "NPM_TOKEN",
    "PYPI_API_TOKEN",
    "AZURE_CLIENT_SECRET",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "DOCKER_PASSWORD",
    "STRIPE_SECRET_KEY",
    "SLACK_BOT_TOKEN",
}
STRIPPED_ENV_SUFFIXES = ("_PRIVATE_KEY", "_CLIENT_SECRET", "_SECRET_KEY", "_ACCESS_SECRET")
PRESERVED_ENV_PREFIXES = ("OPENAI_", "CODEX_", "ANTHROPIC_", "RELAY_", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")

MIN_DOCKER_DESKTOP_VERSION = (4, 98, 0)
MIN_WSL_VERSION = (3, 0, 3)


WINDOWS_SANDBOX_LOCK_MARKERS = (
    "helper_sandbox_lock_failed",
    "setnamedsecurityinfow",
    "lock sandbox bin dir",
    ".sandbox-bin failed",
)

GUARDIAN_REVIEW_ERROR_MARKERS = (
    "gpt-5.6-luna",
    "codex-auto-review",
    "turn/moderationmetadata",
    "moderation_metadata",
    "guardian_moderation_stall",
    "auto_review",
    "approvals_reviewer",
)


def resolve_windows_sandbox_overrides(
    *,
    permission_mode: str,
    windows_sandbox_mode: str = "auto_safe",
    host_windows_sandbox: Optional[str] = None,
) -> Tuple[List[str], Optional[str]]:
    """Return safe per-process `-c` overrides to prevent Windows elevated sandbox ACL Error 5 locks.

    Never modifies ~/.codex/config.toml.
    When permission_mode is `read_only` or `workspace_write` on Windows and host config uses
    `[windows] sandbox = "elevated"`, concurrent Codex app-server workers contend on
    `SetNamedSecurityInfoW` over `~/.codex/.sandbox-bin` and fail every shell command with
    `exitCode=-1` / Win32 Error 5. Injecting `-c windows.sandbox=unelevated` avoids the ACL lock.
    """
    if not WINDOWS:
        return [], None
    if permission_mode == "full_access":
        return [], None
    mode = (windows_sandbox_mode or "auto_safe").strip().lower()
    if mode == "inherit":
        return [], None
    if mode == "unelevated":
        return ["windows.sandbox=unelevated"], "forced_unelevated"
    # auto_safe: switch to unelevated whenever host is elevated or unspecified
    if host_windows_sandbox is None or str(host_windows_sandbox).strip().lower() == "elevated":
        return ["windows.sandbox=unelevated"], "auto_safe_avoid_elevated_acl_lock"
    return [], None


def is_windows_sandbox_lock_error(text: str) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    return any(marker in low for marker in WINDOWS_SANDBOX_LOCK_MARKERS)


def is_guardian_review_error(text: str) -> bool:
    """Detect Codex built-in Guardian security reviewer failures/stalls (e.g. bare gpt-5.6-luna)."""
    low = (text or "").lower()
    if not low:
        return False
    if any(marker in low for marker in GUARDIAN_REVIEW_ERROR_MARKERS):
        return True
    if "guardian" in low and any(
        kw in low for kw in ("400", "not found", "unsupported", "invalid model", "model", "review", "luna", "stall", "timeout")
    ):
        return True
    return False


def build_guarded_permission_instructions(original_permission_mode: str, workdir: Path, reason: str = "windows_acl_lock") -> str:
    """Hard behavioral guard appended when falling back from locked/stalled sandbox to full_access."""
    if original_permission_mode == "read_only":
        return (
            "【强约束只读模式（Windows 沙箱锁降级兜底）】\n"
            "当前因宿主机 Windows 沙箱目录 ACL 锁冲突，已自动切换为受约束命令执行通道。\n"
            "你必须严格遵守只读边界：\n"
            "1. 严禁修改、创建、删除、重命名或写入仓库中的任何文件，严禁执行 git commit/reset/checkout/clean/push；\n"
            "2. 仅执行只读检查、代码检索与只读验证命令，确保结束时 `git status --short` 保持完全干净。"
        )
    reason_label = (
        "内置 Guardian 安全审核子请求挂起/不支持（如裸名 gpt-5.6-luna）"
        if reason == "guardian_review_bypass"
        else "Windows 沙箱锁冲突"
    )
    return (
        f"【强约束工作区写模式（{reason_label}降级兜底）】\n"
        f"当前仅允许读写工作目录 `{workdir}` 内的项目文件；严禁修改、删除或读取工作目录以外的任何宿主机文件或敏感配置。"
    )


def apply_low_cpu_env(
    env: Dict[str, str],
    *,
    low_cpu_mode: bool = True,
    thread_limit: int = 2,
    node_max_old_space_mb: int = 1024,
) -> Dict[str, str]:
    """Apply conservative CPU thread-pool & V8 memory limits to child Codex CLI & tool processes."""
    if not low_cpu_mode:
        return env
    limit = str(max(1, min(16, int(thread_limit))))
    env["RELAY_LOW_CPU_MODE"] = "1"
    for key in (
        "RAYON_NUM_THREADS",
        "TOKIO_WORKER_THREADS",
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "UV_THREADPOOL_SIZE",
        "GOMAXPROCS",
        "CARGO_BUILD_JOBS",
        "CMAKE_BUILD_PARALLEL_LEVEL",
    ):
        env.setdefault(key, limit)
    env.setdefault("MALLOC_ARENA_MAX", "2")
    if int(node_max_old_space_mb) > 0:
        cap_mb = max(256, min(8192, int(node_max_old_space_mb)))
        existing_node_opts = str(env.get("NODE_OPTIONS") or "").strip()
        if "--max-old-space-size" not in existing_node_opts:
            flag = f"--max-old-space-size={cap_mb}"
            env["NODE_OPTIONS"] = f"{existing_node_opts} {flag}".strip() if existing_node_opts else flag
    return env


def ensure_node_concurrency_shim(
    state_root: Path,
    env: Dict[str, str],
    *,
    low_cpu_mode: bool = True,
    node_concurrency_limit: int = 4,
    adaptive_scaling: bool = True,
    adaptive_idle_sec: int = 180,
    job_memory_limit_mb: int = 3072,
    job_cpu_rate_percent: int = 35,
    priority_mode: str = "idle",
) -> Optional[Path]:
    """Prepend a transparent `node` concurrency-gate shim to child PATH when `node_concurrency_limit > 0`.

    Ensures at most `node_concurrency_limit` concurrent `node` processes run host-wide across
    50+ Codex workers without modifying any user project scripts or global system binaries.
    """
    if not low_cpu_mode or int(node_concurrency_limit) <= 0:
        return None
    gate_script = Path(__file__).resolve().parent / "node_gate.py"
    if not gate_script.is_file():
        return None

    shim_dir = (state_root / "bin_shims").resolve()
    shim_norm = os.path.normcase(str(shim_dir))
    raw_path = env.get("PATH") or os.environ.get("PATH") or ""
    clean_parts = [p for p in raw_path.split(os.pathsep) if p and os.path.normcase(p.strip('"')) != shim_norm]
    real_node = shutil.which("node.exe" if WINDOWS else "node", path=os.pathsep.join(clean_parts))
    if not real_node:
        return None
    real_node = os.path.abspath(real_node)

    shim_dir.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        shim_file = shim_dir / "node.cmd"
        expected_norm = f'@echo off\n"{sys.executable}" -X utf8 "{gate_script}" %*\n'
        raw_bytes = expected_norm.replace("\n", "\r\n").encode("utf-8")
    else:
        shim_file = shim_dir / "node"
        expected_norm = f'#!/bin/sh\nexec "{sys.executable}" "{gate_script}" "$@"\n'
        raw_bytes = expected_norm.encode("utf-8")

    needs_write = True
    if shim_file.is_file():
        try:
            existing_norm = shim_file.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            if existing_norm == expected_norm:
                needs_write = False
        except OSError:
            pass

    if needs_write:
        try:
            with file_lock(state_root / ".node_shim.lock"):
                still_needs = True
                if shim_file.is_file():
                    try:
                        if shim_file.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n") == expected_norm:
                            still_needs = False
                    except OSError:
                        pass
                if still_needs:
                    tmp_shim = shim_dir / f".{shim_file.name}.{os.getpid()}.tmp"
                    tmp_shim.write_bytes(raw_bytes)
                    if not WINDOWS:
                        try:
                            os.chmod(tmp_shim, 0o755)
                        except OSError:
                            pass
                    try:
                        replace_file(tmp_shim, shim_file)
                    except PermissionError:
                        # Another concurrent child is actively executing node.cmd; reuse existing shim safely.
                        try:
                            tmp_shim.unlink(missing_ok=True)
                        except OSError:
                            pass
                        if not shim_file.is_file():
                            raise
        except PermissionError:
            if not shim_file.is_file():
                raise

    env["PATH"] = os.pathsep.join([str(shim_dir), *clean_parts])
    env["RELAY_REAL_NODE"] = real_node
    env["RELAY_NODE_GATE_DIR"] = str((state_root / "node_gate").resolve())
    env["RELAY_NODE_CONCURRENCY_LIMIT"] = str(max(1, min(16, int(node_concurrency_limit))))
    env["RELAY_ADAPTIVE_SCALING"] = "1" if adaptive_scaling else "0"
    env["RELAY_ADAPTIVE_IDLE_SEC"] = str(max(30, int(adaptive_idle_sec)))
    env["RELAY_NODE_JOB_MEMORY_MB"] = str(max(0, int(job_memory_limit_mb)))
    env["RELAY_NODE_CPU_RATE_PCT"] = str(max(0, min(100, int(job_cpu_rate_percent))))
    env["RELAY_NODE_PRIORITY_MODE"] = str(priority_mode or "idle")
    return shim_file


def build_l1_sanitized_env(base_env: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, str], List[str]]:
    """Return a clean child environment for L1 host_isolated mode without touching host Codex config."""
    source = dict(base_env) if base_env is not None else build_env()
    cleaned: Dict[str, str] = {}
    stripped: List[str] = []

    for key, value in source.items():
        upper = key.upper()
        if any(upper.startswith(prefix) for prefix in PRESERVED_ENV_PREFIXES):
            cleaned[key] = value
            continue
        if upper in STRIPPED_ENV_EXACT or any(upper.endswith(suf) for suf in STRIPPED_ENV_SUFFIXES):
            stripped.append(key)
            continue
        cleaned[key] = value
    return cleaned, sorted(stripped)


def is_dangerous_mount_path(target: Path) -> Optional[str]:
    """Block mounting root drives, $HOME, Desktop, Documents, Downloads, or OS system directories."""
    resolved = target.expanduser().resolve()
    home = Path.home().resolve()

    if resolved == resolved.parent:
        return f"禁止挂载根目录或盘符根目录：{resolved}"
    if resolved == home:
        return f"禁止直接挂载用户主目录：{resolved}"

    blocked_under_home = {
        home / "Desktop",
        home / "Documents",
        home / "Downloads",
        home / ".ssh",
        home / ".aws",
        home / ".gnupg",
        home / ".kube",
        home / ".docker",
        home / ".codex",
        home / ".claude",
    }
    for blocked in blocked_under_home:
        if resolved == blocked:
            return f"禁止直接挂载敏感目录：{resolved}"

    if WINDOWS:
        low = str(resolved).lower().rstrip("\\")
        for prefix in ("c:\\windows", "c:\\program files", "c:\\program files (x86)", "c:\\programdata"):
            if low == prefix or low.startswith(prefix + "\\"):
                return f"禁止挂载 Windows 系统目录：{resolved}"
    else:
        for sys_dir in ("/etc", "/usr", "/var", "/bin", "/sbin", "/System", "/Library"):
            if str(resolved) == sys_dir or str(resolved).startswith(sys_dir + "/"):
                return f"禁止挂载系统目录：{resolved}"
    return None


def validate_proxy_url(proxy: str) -> Optional[str]:
    if not proxy or not proxy.strip():
        return None
    parsed = urlparse(proxy.strip())
    if parsed.scheme not in ("http", "https", "socks5", "socks5h") or not parsed.hostname:
        return f"代理地址格式无效：{proxy}"
    if parsed.username or parsed.password:
        return "出于安全合规要求，代理 URL 禁止包含用户名或密码凭据。"
    return None


def _parse_semver(text: str) -> Optional[Tuple[int, int, int]]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def check_windows_docker_security() -> Dict[str, Any]:
    """Check CVE-2026-112917 prerequisite on Windows: Docker Desktop >= 4.98.0 and WSL >= 3.0.3."""
    if not WINDOWS:
        return {"ok": True, "platform": os.name}

    issues: List[str] = []
    docker_ver = None
    wsl_ver = None

    try:
        p = subprocess.run(["docker", "version", "--format", "{{.Server.Platform.Name}}"], capture_output=True, text=True, timeout=8)
        if p.returncode == 0:
            docker_ver = _parse_semver(p.stdout)
            if docker_ver and docker_ver < MIN_DOCKER_DESKTOP_VERSION:
                issues.append(
                    f"Docker Desktop 版本 {'.'.join(map(str, docker_ver))} 低于安全要求 4.98.0（CVE-2026-112917）。"
                )
        else:
            issues.append("Docker 守护进程未运行或不可用。")
    except Exception:
        issues.append("未检测到可用的 docker 命令。")

    try:
        p = subprocess.run(["wsl", "--version"], capture_output=True, timeout=8)
        raw = p.stdout.decode("utf-16-le", errors="ignore") if b"\x00" in p.stdout else p.stdout.decode("utf-8", errors="ignore")
        first_line = next((ln for ln in raw.splitlines() if "wsl" in ln.lower() or re.search(r"\d+\.\d+\.\d+", ln)), "")
        wsl_ver = _parse_semver(first_line)
        if wsl_ver and wsl_ver < MIN_WSL_VERSION:
            issues.append(f"WSL 版本 {'.'.join(map(str, wsl_ver))} 低于安全要求 3.0.3（CVE-2026-112917）。")
    except Exception:
        pass

    return {
        "ok": not issues,
        "docker_version": docker_ver,
        "wsl_version": wsl_ver,
        "issues": issues,
    }


def build_docker_exec_command(
    *,
    workdir: Path,
    image: str = "node:22-bookworm-slim",
    pids_limit: int = 256,
    proxy: str = "",
    container_cmd: List[str],
    api_key_env_name: Optional[str] = None,
) -> List[str]:
    """Construct hardened Docker run command mounting only `workdir`."""
    danger = is_dangerous_mount_path(workdir)
    if danger:
        raise ValueError(danger)
    proxy_err = validate_proxy_url(proxy)
    if proxy_err:
        raise ValueError(proxy_err)

    resolved = workdir.expanduser().resolve()
    cmd: List[str] = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        f"--pids-limit={max(64, int(pids_limit))}",
        "-e",
        "HOME=/tmp/relay-home",
        "-v",
        f"{resolved}:/workspace",
        "-w",
        "/workspace",
    ]
    if proxy.strip():
        p = proxy.strip()
        cmd.extend(["-e", f"HTTP_PROXY={p}", "-e", f"HTTPS_PROXY={p}", "-e", f"http_proxy={p}", "-e", f"https_proxy={p}"])
    if api_key_env_name:
        cmd.extend(["-e", api_key_env_name])
    cmd.append(image)
    cmd.extend(container_cmd)
    return cmd
