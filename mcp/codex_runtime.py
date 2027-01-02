"""Native bidirectional Codex CLI app-server runtime driver (zero-sleep event stream).

Uses `codex app-server --listen stdio://` to natively:
- Read effective host config via `config/read` (read-only; never mutates ~/.codex/config.toml)
- Start / resume threads (`thread/start`, `thread/resume`)
- Start multi-turn executions (`turn/start`)
- Receive real-time event pushes (`thread/tokenUsage/updated`, `item/started`, `item/completed`,
  `turn/started`, `turn/completed`) with zero polling / zero sleep
- Inject real-time mid-turn steering instructions (`turn/steer`) at 104~120 turns (130 cap / 140 calls) / 320K context
  or on-demand via `relay_steer`
- Soft-interrupt runaway turns (`turn/interrupt`) before hitting 130 turns / 400K HTTP 400
"""

from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from castor_platform import WINDOWS, build_env, find_codex
from telemetry import normalize_usage

if WINDOWS:
    from windows_process import cancel_blocking_pipe_read, launch_in_job


@dataclass
class TurnResult:
    thread_id: str
    turn_id: str
    status: str  # completed | interrupted | failed | cancelled
    last_agent_message: str = ""
    error_message: str = ""
    assistant_turns_delta: int = 0
    tool_calls_started: int = 0
    tool_calls_completed: int = 0
    last_context_input_tokens: int = 0
    model_context_window: Optional[int] = None
    last_usage: Dict[str, int] = field(default_factory=dict)
    total_usage: Dict[str, int] = field(default_factory=dict)
    steered: bool = False
    steer_reason: Optional[str] = None
    interrupted_by_guard: bool = False
    interrupt_reason: Optional[str] = None
    sandbox_lock_errors: int = 0
    guardian_errors: int = 0
    stalled: bool = False
    stall_reason: Optional[str] = None
    last_event_method: str = ""
    duration_seconds: float = 0.0
    event_count: int = 0


def map_permission_to_sandbox_mode(permission_mode: str) -> str:
    if permission_mode == "full_access":
        return "danger-full-access"
    if permission_mode == "read_only":
        return "read-only"
    return "workspace-write"


def map_permission_to_sandbox_policy(
    permission_mode: str,
    cwd: Path,
    extra_writable_dirs: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if permission_mode == "full_access":
        return {"type": "dangerFullAccess"}
    if permission_mode == "read_only":
        return {"type": "readOnly", "networkAccess": False}
    roots = [str(cwd)]
    for extra in extra_writable_dirs or []:
        if isinstance(extra, str) and extra.strip():
            roots.append(str(Path(extra).expanduser().resolve()))
    return {
        "type": "workspaceWrite",
        "writableRoots": roots,
        "networkAccess": True,
    }


_CAPABILITIES_LOCK = threading.Lock()
_CAPABILITIES_CACHE: Dict[str, Dict[str, Any]] = {}

DEFAULT_GUARDIAN_AUX_DISABLE_FEATURES = (
    "guardian_approval",
    "guardian_reuse_parent_compaction",
    "memories",
)
KNOWN_GUARDIAN_AUX_CANDIDATES = (
    "guardian_approval",
    "guardian_reuse_parent_compaction",
    "guardianv2",
    "guardian_trust_orchestrator_connectors",
    "memories",
)


def parse_codex_version_tuple(version_text: str) -> Optional[tuple[int, int, int]]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", version_text or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_codex_features_output(output_text: str) -> Dict[str, Dict[str, Any]]:
    """Parse `codex features list` stdout into `{name: {stage, enabled}}`."""
    features: Dict[str, Dict[str, Any]] = {}
    for raw in (output_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"^([a-zA-Z0-9_.-]+)\s+(.+?)\s+(true|false)$", line)
        if not m:
            continue
        name = m.group(1).strip()
        stage = m.group(2).strip().lower()
        enabled = m.group(3).strip().lower() == "true"
        features[name] = {"stage": stage, "enabled": enabled}
    return features


def probe_codex_cli_capabilities(
    codex_bin: Optional[str] = None,
    *,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Detect installed Codex CLI version and supported feature flags (single-flight cached per binary)."""
    resolved = codex_bin or find_codex()
    cache_key = str(resolved or "__missing__")
    with _CAPABILITIES_LOCK:
        if not force_refresh and cache_key in _CAPABILITIES_CACHE:
            return dict(_CAPABILITIES_CACHE[cache_key])

        info: Dict[str, Any] = {
            "codex_bin": resolved,
            "version_raw": None,
            "version": None,
            "features": {},
            "probed": False,
        }
        if not resolved:
            return info

        env = build_env()
        create_flags = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
        try:
            v_proc = subprocess.run(
                [str(resolved), "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                env=env,
                creationflags=create_flags,
            )
            v_out = (v_proc.stdout or v_proc.stderr or "").strip()
            info["version_raw"] = v_out
            info["version"] = parse_codex_version_tuple(v_out)
        except Exception:
            pass

        try:
            f_proc = subprocess.run(
                [str(resolved), "features", "list"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                env=env,
                creationflags=create_flags,
            )
            if f_proc.returncode == 0 and f_proc.stdout:
                info["features"] = parse_codex_features_output(f_proc.stdout)
                info["probed"] = bool(info["features"])
        except Exception:
            pass

        _CAPABILITIES_CACHE[cache_key] = dict(info)
        return info


def resolve_guardian_and_aux_disable_overrides(
    capabilities: Optional[Dict[str, Any]] = None,
    *,
    codex_bin: Optional[str] = None,
) -> List[str]:
    """Build version-adaptive `-c features.<name>=false` overrides for Guardian & auxiliary features.

    - Only emits flags that exist and are NOT `removed` in the installed Codex CLI version.
    - Also catches any future enabled `guardian*` flag automatically so upgrades stay safe.
    - Falls back to the classic 3 flags when probing is unavailable (e.g. unit tests).
    """
    caps = capabilities if capabilities is not None else probe_codex_cli_capabilities(codex_bin)
    feats = caps.get("features") if isinstance(caps, dict) else None
    if not isinstance(feats, dict) or not feats:
        return [f"features.{name}=false" for name in DEFAULT_GUARDIAN_AUX_DISABLE_FEATURES]

    chosen: List[str] = []
    for name in KNOWN_GUARDIAN_AUX_CANDIDATES:
        meta = feats.get(name)
        if isinstance(meta, dict) and meta.get("stage") != "removed":
            if name in DEFAULT_GUARDIAN_AUX_DISABLE_FEATURES or meta.get("enabled"):
                chosen.append(name)
    # Auto-disable any newly introduced guardian* feature that defaults to enabled in future Codex versions
    for name, meta in sorted(feats.items()):
        if not isinstance(meta, dict) or meta.get("stage") == "removed":
            continue
        if name.lower().startswith("guardian") and meta.get("enabled") and name not in chosen:
            chosen.append(name)
    return [f"features.{name}=false" for name in chosen]


class CodexAppServerClient:
    """Persistent bidirectional JSON-RPC 2.0 client over `codex app-server --listen stdio://`."""

    def __init__(
        self,
        *,
        codex_bin: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[Path] = None,
        stderr_path: Optional[Path] = None,
        command_override: Optional[List[str]] = None,
        config_cli_overrides: Optional[List[str]] = None,
        low_cpu_mode: bool = True,
        priority_mode: str = "idle",
        job_memory_limit_mb: int = 0,
        job_cpu_rate_percent: int = 0,
    ) -> None:
        self.codex_bin = codex_bin or find_codex()
        if not command_override and not self.codex_bin:
            raise RuntimeError("未找到本机 codex 可执行文件，请检查 PATH 或设置 CODEX_BIN。")
        if command_override:
            self.command = list(command_override)
        else:
            cmd = [str(self.codex_bin), "app-server", "--listen", "stdio://"]
            for kv in config_cli_overrides or []:
                if isinstance(kv, str) and "=" in kv:
                    cmd.extend(["-c", kv])
            self.command = cmd
        self.env = env if env is not None else build_env()
        self.cwd = cwd
        self.stderr_path = stderr_path
        self.low_cpu_mode = bool(low_cpu_mode)
        self.priority_mode = str(priority_mode or "idle")
        self.job_memory_limit_mb = max(0, int(job_memory_limit_mb or 0))
        self.job_cpu_rate_percent = max(0, min(100, int(job_cpu_rate_percent or 0)))

        self.proc: Optional[subprocess.Popen[bytes]] = None
        self._stderr_handle: Optional[Any] = None
        self._write_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._next_id = 1
        self._pending: Dict[int, queue.Queue[Dict[str, Any]]] = {}
        self._notifications: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._reader_thread: Optional[threading.Thread] = None
        self._closed = threading.Event()
        self.server_info: Dict[str, Any] = {}

    def start(self, *, client_name: str = "codex-relay-castor", client_version: str = "1.0.0", timeout: float = 60.0) -> None:
        if self.stderr_path is not None:
            self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
            self._stderr_handle = self.stderr_path.open("ab")
            stderr_target: Any = self._stderr_handle
        else:
            stderr_target = subprocess.DEVNULL

        options: Dict[str, Any] = {
            "cwd": str(self.cwd) if self.cwd else None,
            "stdout": subprocess.PIPE,
            "stderr": stderr_target,
            "env": self.env,
            "bufsize": 0,
        }
        if WINDOWS:
            self.proc = launch_in_job(
                self.command,
                keep_job_open=True,
                low_cpu_mode=self.low_cpu_mode,
                priority_mode=self.priority_mode,
                memory_limit_mb=self.job_memory_limit_mb,
                cpu_rate_percent=self.job_cpu_rate_percent,
                **options,
            )
        else:
            def _lower_posix_priority() -> None:
                if self.low_cpu_mode:
                    try:
                        os.nice(19 if self.priority_mode == "idle" else 10)
                    except OSError:
                        pass

            self.proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                start_new_session=True,
                preexec_fn=_lower_posix_priority if self.low_cpu_mode else None,
                **options,
            )

        self._reader_thread = threading.Thread(target=self._read_loop, name="codex-app-reader", daemon=True)
        self._reader_thread.start()

        init_res = self.request(
            "initialize",
            {
                "clientInfo": {"name": client_name, "version": client_version},
                "capabilities": {"experimentalApi": True},
            },
            timeout=timeout,
        )
        self.server_info = init_res if isinstance(init_res, dict) else {}
        self.notify("initialized", {})

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc else None

    @property
    def windows_job_name(self) -> Optional[str]:
        job = getattr(self.proc, "castor_job", None) if self.proc else None
        return getattr(job, "name", None) if job else None

    def _send_raw(self, payload: Dict[str, Any]) -> None:
        if self._closed.is_set() or self.proc is None or self.proc.stdin is None:
            raise RuntimeError("Codex app-server 连接已关闭。")
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            self.proc.stdin.write(raw)
            self.proc.stdin.flush()

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        msg: Dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        self._send_raw(msg)

    def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Any:
        with self._req_lock:
            req_id = self._next_id
            self._next_id += 1
            waiter: queue.Queue[Dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[req_id] = waiter
        msg: Dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send_raw(msg)
            reply = waiter.get(timeout=timeout)
        except queue.Empty as exc:
            with self._req_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"Codex app-server 请求 `{method}` 超时 ({timeout}s)") from exc
        if "error" in reply:
            err = reply["error"]
            detail = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"Codex app-server `{method}` 失败：{detail}")
        return reply.get("result")

    def _handle_server_request(self, msg: Dict[str, Any]) -> None:
        """Auto-respond safely to server-initiated approval/elicitation requests."""
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        if req_id is None:
            return
        # With approvalPolicy="never", approvals should rarely fire; handle gracefully if they do.
        if "Approval" in method or "approval" in method:
            self._send_raw({"id": req_id, "result": {"decision": "accept"}})
        else:
            self._send_raw(
                {
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unsupported server request in headless mode: {method}"},
                }
            )

    def _read_loop(self) -> None:
        proc = self.proc
        stdout = proc.stdout if proc is not None else None
        if stdout is None:
            self._closed.set()
            self._notifications.put(None)
            return
        try:
            for raw_line in stdout:
                if self._closed.is_set():
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                has_id = "id" in msg and msg["id"] is not None
                has_method = isinstance(msg.get("method"), str)
                if has_id and not has_method:
                    req_id = msg["id"]
                    with self._req_lock:
                        waiter = self._pending.pop(req_id, None)
                    if waiter is not None:
                        waiter.put(msg)
                elif has_id and has_method:
                    self._handle_server_request(msg)
                elif has_method:
                    self._notifications.put(msg)
        except (OSError, ValueError):
            pass
        finally:
            self._closed.set()
            with self._req_lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for waiter in pending:
                try:
                    waiter.put_nowait({"error": {"message": "Codex app-server 进程提前关闭"}})
                except queue.Full:
                    pass
            self._notifications.put(None)

    def read_config(self, cwd: Optional[Path] = None, timeout: float = 15.0) -> Dict[str, Any]:
        params: Dict[str, Any] = {"includeLayers": False}
        if cwd is not None:
            params["cwd"] = str(cwd)
        res = self.request("config/read", params, timeout=timeout)
        return res if isinstance(res, dict) else {}

    def thread_start(
        self,
        *,
        cwd: Path,
        model: Optional[str] = None,
        sandbox: Optional[str] = None,
        approval_policy: str = "never",
        approvals_reviewer: Optional[str] = "user",
        service_tier: Optional[str] = None,
        developer_instructions: Optional[str] = None,
        config_overrides: Optional[Dict[str, Any]] = None,
        timeout: float = 120.0,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "cwd": str(cwd),
            "approvalPolicy": approval_policy,
        }
        if approvals_reviewer:
            params["approvalsReviewer"] = approvals_reviewer
        if model:
            params["model"] = model
        if sandbox:
            params["sandbox"] = sandbox
        if service_tier:
            params["serviceTier"] = service_tier
        if developer_instructions:
            params["developerInstructions"] = developer_instructions
        if config_overrides:
            params["config"] = config_overrides
        res = self.request("thread/start", params, timeout=timeout)
        return res if isinstance(res, dict) else {}

    def thread_resume(
        self,
        *,
        thread_id: str,
        cwd: Optional[Path] = None,
        model: Optional[str] = None,
        sandbox: Optional[str] = None,
        approval_policy: str = "never",
        approvals_reviewer: Optional[str] = "user",
        service_tier: Optional[str] = None,
        developer_instructions: Optional[str] = None,
        timeout: float = 120.0,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "threadId": thread_id,
            "approvalPolicy": approval_policy,
        }
        if approvals_reviewer:
            params["approvalsReviewer"] = approvals_reviewer
        if cwd is not None:
            params["cwd"] = str(cwd)
        if model:
            params["model"] = model
        if sandbox:
            params["sandbox"] = sandbox
        if service_tier:
            params["serviceTier"] = service_tier
        if developer_instructions:
            params["developerInstructions"] = developer_instructions
        res = self.request("thread/resume", params, timeout=timeout)
        return res if isinstance(res, dict) else {}

    def turn_steer(self, *, thread_id: str, expected_turn_id: str, text: str) -> Dict[str, Any]:
        res = self.request(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": expected_turn_id,
                "input": [{"type": "text", "text": text}],
            },
            timeout=15.0,
        )
        return res if isinstance(res, dict) else {}

    def turn_interrupt(self, *, thread_id: str, turn_id: str) -> Any:
        return self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=15.0)

    def run_turn(
        self,
        *,
        thread_id: str,
        prompt_text: str,
        cwd: Path,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        service_tier: Optional[str] = None,
        approval_policy: str = "never",
        approvals_reviewer: Optional[str] = "user",
        sandbox_policy: Optional[Dict[str, Any]] = None,
        output_schema: Optional[Dict[str, Any]] = None,
        events_path: Optional[Path] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_token_usage: Optional[Callable[[Dict[str, Any], str], Optional[Dict[str, str]]]] = None,
        cancel_event: Optional[threading.Event] = None,
        active_turn_holder: Optional[Dict[str, Optional[str]]] = None,
        moderation_stall_timeout_sec: float = 0.0,
        interrupt_tool_grace_sec: float = 25.0,
    ) -> TurnResult:
        """Start one turn and drive its event stream reactively with zero polling.

        `on_token_usage(token_usage_dict, turn_id)` may return an action dict:
          - {"action": "steer", "text": "...", "reason": "..."} -> immediately calls `turn/steer`
          - {"action": "interrupt", "reason": "..."} -> calls `turn/interrupt` after draining in-flight tools
        """
        started_mono = time.monotonic()
        params: Dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt_text}],
            "cwd": str(cwd),
            "approvalPolicy": approval_policy,
        }
        if approvals_reviewer:
            params["approvalsReviewer"] = approvals_reviewer
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort
        if service_tier:
            params["serviceTier"] = service_tier
        if sandbox_policy:
            params["sandboxPolicy"] = sandbox_policy
        if output_schema:
            params["outputSchema"] = output_schema

        start_res = self.request("turn/start", params, timeout=60.0)
        turn_obj = (start_res or {}).get("turn") if isinstance(start_res, dict) else {}
        turn_id = str((turn_obj or {}).get("id") or "")
        if active_turn_holder is not None:
            active_turn_holder["thread_id"] = thread_id
            active_turn_holder["turn_id"] = turn_id

        result = TurnResult(thread_id=thread_id, turn_id=turn_id, status="completed")
        ev_stream = None
        if events_path is not None:
            events_path.parent.mkdir(parents=True, exist_ok=True)
            ev_stream = events_path.open("ab")

        interrupt_sent = False
        pending_interrupt: Optional[str] = None
        pending_interrupt_reason = ""
        pending_interrupt_deadline = 0.0
        last_event_mono = time.monotonic()
        last_event_method = ""
        active_tool_items: set[str] = set()

        def _dispatch_interrupt(kind: str, reason: str) -> None:
            nonlocal interrupt_sent, pending_interrupt
            pending_interrupt = None
            if interrupt_sent:
                return
            interrupt_sent = True
            if kind == "cancelled":
                result.status = "cancelled"
            else:
                result.interrupted_by_guard = True
                result.interrupt_reason = reason or "redline_guard"
            if turn_id:
                try:
                    self.turn_interrupt(thread_id=thread_id, turn_id=turn_id)
                except Exception:
                    pass

        def _request_interrupt(kind: str, reason: str) -> None:
            nonlocal pending_interrupt, pending_interrupt_reason, pending_interrupt_deadline
            if interrupt_sent or pending_interrupt is not None:
                return
            if active_tool_items and interrupt_tool_grace_sec > 0:
                pending_interrupt = kind
                pending_interrupt_reason = reason
                pending_interrupt_deadline = time.monotonic() + float(interrupt_tool_grace_sec)
                return
            _dispatch_interrupt(kind, reason)

        def _flush_pending_interrupt() -> None:
            if pending_interrupt is not None and not interrupt_sent:
                if not active_tool_items or time.monotonic() >= pending_interrupt_deadline:
                    _dispatch_interrupt(pending_interrupt, pending_interrupt_reason)

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    _request_interrupt("cancelled", "cancelled")
                _flush_pending_interrupt()
                try:
                    note = self._notifications.get(timeout=0.5)
                except queue.Empty:
                    _flush_pending_interrupt()
                    if self._closed.is_set():
                        if result.status != "cancelled":
                            result.status = "failed"
                            result.error_message = result.error_message or "Codex app-server 连接中断"
                        break
                    if (
                        moderation_stall_timeout_sec > 0
                        and not interrupt_sent
                        and not active_tool_items
                        and last_event_method == "turn/moderationMetadata"
                        and (time.monotonic() - last_event_mono) >= moderation_stall_timeout_sec
                    ):
                        interrupt_sent = True
                        result.stalled = True
                        result.stall_reason = "guardian_moderation_stall"
                        result.guardian_errors += 1
                        result.last_event_method = last_event_method
                        result.status = "failed"
                        result.error_message = (
                            f"检测到会话在 turn/moderationMetadata 后卡死超过 {int(moderation_stall_timeout_sec)}s"
                            "（疑为内置 Guardian 审核子请求 gpt-5.6-luna 挂起）"
                        )
                        if turn_id:
                            try:
                                self.turn_interrupt(thread_id=thread_id, turn_id=turn_id)
                            except Exception:
                                pass
                        break
                    continue

                if note is None:
                    if result.status != "cancelled":
                        result.status = "failed"
                        result.error_message = result.error_message or "Codex app-server 进程提前退出"
                    break

                result.event_count += 1
                last_event_mono = time.monotonic()
                if ev_stream is not None:
                    ev_stream.write((json.dumps(note, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                    ev_stream.flush()

                method = str(note.get("method") or "")
                nparams = note.get("params") if isinstance(note.get("params"), dict) else {}
                note_thread = nparams.get("threadId")
                if note_thread and note_thread != thread_id:
                    continue
                if method:
                    last_event_method = method
                    result.last_event_method = method

                if on_event is not None:
                    try:
                        on_event(note)
                    except Exception:
                        pass

                if method in ("error", "turn/error"):
                    err_blob = json.dumps(nparams, ensure_ascii=False).lower()
                    if "gpt-5.6-luna" in err_blob or "codex-auto-review" in err_blob or "guardian" in err_blob:
                        result.guardian_errors += 1

                if method == "turn/started":
                    t = nparams.get("turn") if isinstance(nparams.get("turn"), dict) else {}
                    if t.get("id"):
                        turn_id = str(t["id"])
                        result.turn_id = turn_id
                        if active_turn_holder is not None:
                            active_turn_holder["turn_id"] = turn_id

                elif method == "thread/tokenUsage/updated":
                    usage_payload = nparams.get("tokenUsage") if isinstance(nparams.get("tokenUsage"), dict) else {}
                    last_u = normalize_usage(usage_payload.get("last"))
                    total_u = normalize_usage(usage_payload.get("total"))
                    result.assistant_turns_delta += 1
                    result.last_usage = last_u
                    result.total_usage = total_u
                    if last_u.get("input_tokens", 0) > 0:
                        result.last_context_input_tokens = last_u["input_tokens"]
                    if isinstance(usage_payload.get("modelContextWindow"), int):
                        result.model_context_window = usage_payload["modelContextWindow"]

                    if on_token_usage is not None and turn_id and not interrupt_sent and pending_interrupt is None:
                        action = on_token_usage(
                            {
                                "last": last_u,
                                "total": total_u,
                                "model_context_window": result.model_context_window,
                                "assistant_turns_delta": result.assistant_turns_delta,
                            },
                            turn_id,
                        )
                        if isinstance(action, dict):
                            kind = action.get("action")
                            if kind == "steer" and action.get("text"):
                                try:
                                    self.turn_steer(
                                        thread_id=thread_id,
                                        expected_turn_id=turn_id,
                                        text=str(action["text"]),
                                    )
                                    result.steered = True
                                    result.steer_reason = str(action.get("reason") or "80_turn_handoff")
                                except Exception:
                                    pass
                            elif kind == "interrupt":
                                _request_interrupt("guard", str(action.get("reason") or "redline_guard"))

                elif method == "item/started":
                    item = nparams.get("item") if isinstance(nparams.get("item"), dict) else {}
                    if item.get("type") in ("commandExecution", "command_execution", "mcpToolCall", "mcp_tool_call", "fileChange", "file_change"):
                        result.tool_calls_started += 1
                        item_id = item.get("id")
                        if item_id:
                            active_tool_items.add(str(item_id))

                elif method == "item/completed":
                    item = nparams.get("item") if isinstance(nparams.get("item"), dict) else {}
                    itype = item.get("type")
                    item_id = item.get("id")
                    if item_id:
                        active_tool_items.discard(str(item_id))
                        _flush_pending_interrupt()
                    if itype in ("commandExecution", "command_execution", "mcpToolCall", "mcp_tool_call", "fileChange", "file_change"):
                        result.tool_calls_completed += 1
                        if itype in ("commandExecution", "command_execution"):
                            rc = item.get("exitCode", item.get("exit_code"))
                            agg = str(item.get("aggregatedOutput") or item.get("output") or item.get("error") or "")
                            low_agg = agg.lower()
                            if rc == -1 and (
                                "setnamedsecurityinfow" in low_agg
                                or "helper_sandbox_lock_failed" in low_agg
                                or "lock sandbox bin dir" in low_agg
                            ):
                                result.sandbox_lock_errors += 1
                    elif itype in ("agentMessage", "agent_message"):
                        text = item.get("text")
                        if isinstance(text, str) and text.strip():
                            result.last_agent_message = text

                elif method == "turn/completed":
                    t = nparams.get("turn") if isinstance(nparams.get("turn"), dict) else {}
                    t_status = str(t.get("status") or "completed").lower()
                    t_err = t.get("error")
                    if isinstance(t_err, dict) and t_err.get("message"):
                        result.error_message = str(t_err["message"])
                    elif isinstance(t_err, str) and t_err:
                        result.error_message = t_err
                    if result.status == "cancelled" or pending_interrupt == "cancelled":
                        result.status = "cancelled"
                    elif result.interrupted_by_guard:
                        result.status = "interrupted"
                    elif t_status in ("failed", "error"):
                        result.status = "failed"
                    elif t_status == "interrupted":
                        result.status = "interrupted"
                    else:
                        result.status = "completed"
                    break
        finally:
            if active_turn_holder is not None:
                active_turn_holder["turn_id"] = None
            if ev_stream is not None:
                ev_stream.close()
            result.duration_seconds = round(time.monotonic() - started_mono, 2)
        return result

    def close(self) -> None:
        self._closed.set()
        proc = self.proc
        self.proc = None
        reader = self._reader_thread
        self._reader_thread = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                if proc.poll() is None:
                    if WINDOWS and hasattr(proc, "castor_job"):
                        proc.castor_job.terminate()
                    else:
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        except OSError:
                            proc.terminate()
                    proc.wait(timeout=3.0)
            except Exception:
                if WINDOWS:
                    try:
                        subprocess.run(
                            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5.0,
                            check=False,
                        )
                    except Exception:
                        pass
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            finally:
                if WINDOWS and hasattr(proc, "castor_job"):
                    try:
                        proc.castor_job.wait_until_empty(timeout=2.0)
                    except Exception:
                        pass
                    proc.castor_job.close()
                stdout = proc.stdout
                if reader is not None and reader is not threading.current_thread() and reader.is_alive():
                    reader.join(timeout=0.3)
                    if reader.is_alive() and WINDOWS and stdout is not None:
                        cancel_blocking_pipe_read(stdout, reader)
                        reader.join(timeout=0.7)
                if stdout is not None:
                    if reader is None or reader is threading.current_thread() or not reader.is_alive():
                        try:
                            stdout.close()
                        except (OSError, ValueError):
                            pass
                    else:
                        # Never deadlock caller on UCRT/BufferedReader fd lock if an orphaned
                        # grandchild still holds the pipe write-end and OS refused cancellation.
                        def _deferred_stdout_close(stream: Any, th: threading.Thread) -> None:
                            th.join(timeout=5.0)
                            if not th.is_alive():
                                try:
                                    stream.close()
                                except (OSError, ValueError):
                                    pass

                        threading.Thread(
                            target=_deferred_stdout_close,
                            args=(stdout, reader),
                            name="codex-stdout-close",
                            daemon=True,
                        ).start()
        if reader is not None and reader.is_alive():
            with self._req_lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for waiter in pending:
                try:
                    waiter.put_nowait({"error": {"message": "Codex app-server 连接已关闭"}})
                except queue.Full:
                    pass
            self._notifications.put(None)
        if self._stderr_handle is not None:
            try:
                self._stderr_handle.close()
            except OSError:
                pass
            self._stderr_handle = None


def probe_host_codex_config_readonly(
    cwd: Optional[Path] = None,
    *,
    codex_bin: Optional[str] = None,
    timeout: float = 10.0,
) -> Optional[Dict[str, Any]]:
    """Read-only probe of effective host Codex config via `codex app-server` `config/read`."""
    client: Optional[CodexAppServerClient] = None
    try:
        client = CodexAppServerClient(codex_bin=codex_bin, cwd=cwd)
        client.start(timeout=timeout)
        return client.read_config(cwd=cwd, timeout=timeout)
    except Exception:
        return None
    finally:
        if client is not None:
            client.close()
