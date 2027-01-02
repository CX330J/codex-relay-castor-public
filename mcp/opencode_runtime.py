"""Native headless OpenCode CLI (`opencode serve`) runtime driver.

Implements the exact same lifecycle & turn-execution contract as `CodexAppServerClient` so
`codex-relay-castor` can orchestrate OpenCode CLI (e.g. Gemini Neon / Gemini models) with full
closed-loop guardrails:
- Headless HTTP REST + SSE event stream (`opencode serve --hostname 127.0.0.1 --port 0`)
- Zero polling / zero sleep event streaming (`GET /event`)
- Live token-usage & assistant-turn tracking (`message.updated` -> `on_token_usage`)
- Real-time mid-turn steering (`POST /session/{id}/prompt_async`) & soft interrupt (`POST /session/{id}/abort`)
- Headless permission auto-reply (`POST /permission/{requestID}/reply`)
- Seamless session resume (`GET /session/{id}`) & Windows Job Object resource isolation
"""

from __future__ import annotations

import http.client
import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from castor_platform import WINDOWS, build_env, find_opencode
from codex_runtime import TurnResult

if WINDOWS:
    from windows_process import launch_in_job


DEFAULT_OPENCODE_MODEL: Optional[str] = os.environ.get("OPENCODE_DEFAULT_MODEL", "").strip() or None
LOCKED_OPENCODE_VARIANT = os.environ.get("OPENCODE_LOCKED_VARIANT", "high").strip() or "high"


def normalize_opencode_model(model: Optional[str]) -> Optional[str]:
    """Normalize OpenCode model string using optional env-configured native-Gemini routing.

    All provider/gateway prefixes are configurable so no personal setup is hardcoded:
    - `OPENCODE_NATIVE_GEMINI_PROVIDER`: optional native `@ai-sdk/google` providerID
      (for example `<gateway>-gemini`).
    - `OPENCODE_COMPAT_PROVIDER_PREFIX`: optional legacy OpenAI-compatible prefix
      (for example `<gateway>`); when both env vars are set and the model references
      a Gemini/Neon route (`*gemini*` / `*neon*`), it is remapped to the native provider
      to avoid OpenAI->Gemini tool-schema 400 errors.
    - When unset, the supplied `<provider>/<model>` string passes through unchanged.
    """
    if not isinstance(model, str) or not model.strip():
        return None
    raw = model.strip()
    low = raw.lower()
    native_prov = os.environ.get("OPENCODE_NATIVE_GEMINI_PROVIDER", "").strip()
    compat_prefix = os.environ.get("OPENCODE_COMPAT_PROVIDER_PREFIX", "").strip().rstrip("/")
    is_gemini_route = any(tok in low for tok in ("gemini", "neon"))
    if native_prov and is_gemini_route:
        if low.startswith(native_prov.lower() + "/"):
            return raw
        if compat_prefix and low.startswith(compat_prefix.lower() + "/"):
            return f"{native_prov}/{raw.split('/', 1)[1]}"
        return f"{native_prov}/{raw}"
    return raw


def split_opencode_model(model: Optional[str]) -> Optional[Dict[str, str]]:
    """Split `provider/model` string into OpenCode's `{providerID, modelID}` payload."""
    normalized = normalize_opencode_model(model)
    if not normalized:
        return None
    if "/" not in normalized:
        return None
    prov, mid = normalized.split("/", 1)
    prov = prov.strip()
    mid = mid.strip()
    if not prov or not mid:
        return None
    return {"providerID": prov, "modelID": mid}


def _extract_opencode_usage(tokens_obj: Any) -> Dict[str, int]:
    """Normalize OpenCode message `tokens` object into standard relay usage dict."""
    if not isinstance(tokens_obj, dict):
        return {}
    raw_in = int(tokens_obj.get("input") or 0)
    raw_out = int(tokens_obj.get("output") or 0)
    raw_reasoning = int(tokens_obj.get("reasoning") or 0)
    cache = tokens_obj.get("cache") if isinstance(tokens_obj.get("cache"), dict) else {}
    cache_read = int(cache.get("read") or 0)
    cache_write = int(cache.get("write") or 0)
    # Total context input tokens includes cached prompt tokens
    context_in = raw_in + cache_read + cache_write
    total = int(tokens_obj.get("total") or (context_in + raw_out + raw_reasoning))
    return {
        "input_tokens": context_in,
        "cached_input_tokens": cache_read,
        "cache_write_input_tokens": cache_write,
        "output_tokens": raw_out,
        "reasoning_output_tokens": raw_reasoning,
        "total_tokens": total,
    }


class OpenCodeAppServerClient:
    """Headless HTTP + SSE client over `opencode serve --hostname 127.0.0.1 --port 0`."""

    def __init__(
        self,
        *,
        opencode_bin: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[Path] = None,
        stderr_path: Optional[Path] = None,
        command_override: Optional[List[str]] = None,
        low_cpu_mode: bool = True,
        priority_mode: str = "idle",
        job_memory_limit_mb: int = 0,
        job_cpu_rate_percent: int = 0,
        disable_auto_compact: bool = False,
        lock_thinking_variant: bool = True,
        model_name: Optional[str] = None,
        context_window: Optional[int] = None,
    ) -> None:
        self.opencode_bin = opencode_bin or find_opencode()
        self.lock_thinking_variant = bool(lock_thinking_variant)
        self.configured_context_window: Optional[int] = (
            int(context_window) if isinstance(context_window, int) and context_window > 0 else None
        )
        if not command_override and not self.opencode_bin:
            raise RuntimeError("未找到本机 opencode 可执行文件，请检查 PATH 或设置 OPENCODE_BIN。")
        if command_override:
            self.command = list(command_override)
        else:
            self.command = [str(self.opencode_bin), "serve", "--hostname", "127.0.0.1", "--port", "0"]
        self.env = dict(env if env is not None else build_env())
        # For headless coding tasks, build a per-process OPENCODE_CONFIG_CONTENT override
        # (never mutates user's opencode.json):
        # 1) Disable external MCPs so incompatible MCP schemas don't trigger Gemini 400 or bloat tokens.
        # 2) Disable OpenCode's internal tool-less auto-compaction for non-compacting providers (e.g. *gemini*/*neon*)
        #    so the relay HANDOFF.md closed loop takes over cleanly.
        # 3) Dynamically inject the active model's adaptive `limit.context` (from cloud_rules / settings)
        #    preserving existing `limit.output`, so stale opencode.json context limits never throttle new tasks.
        if not command_override and "OPENCODE_CONFIG_CONTENT" not in self.env:
            override_obj: Dict[str, Any] = {}
            if disable_auto_compact:
                override_obj["compaction"] = {"auto": False, "prune": False}
            loaded_user_cfg: Dict[str, Any] = {}
            try:
                user_oc_cfg = Path.home() / ".config" / "opencode" / "opencode.json"
                if user_oc_cfg.is_file():
                    raw_loaded = json.loads(user_oc_cfg.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(raw_loaded, dict):
                        loaded_user_cfg = raw_loaded
                    mcps = loaded_user_cfg.get("mcp")
                    if isinstance(mcps, dict) and mcps:
                        disable_map = {str(k): {"enabled": False} for k in mcps.keys() if isinstance(k, str)}
                        if disable_map:
                            override_obj["mcp"] = disable_map
            except Exception:
                pass
            if self.configured_context_window and model_name:
                parsed_model = split_opencode_model(model_name)
                prov_id = parsed_model.get("providerID") if isinstance(parsed_model, dict) else None
                mod_id = parsed_model.get("modelID") if isinstance(parsed_model, dict) else None
                if prov_id and mod_id:
                    existing_limit = (
                        (((loaded_user_cfg.get("provider") or {}).get(prov_id) or {}).get("models") or {})
                        .get(mod_id, {})
                        .get("limit")
                    )
                    limit_obj: Dict[str, Any] = dict(existing_limit) if isinstance(existing_limit, dict) else {}
                    limit_obj["context"] = self.configured_context_window
                    if "output" not in limit_obj:
                        limit_obj["output"] = 65536
                    override_obj["provider"] = {
                        prov_id: {
                            "models": {
                                mod_id: {
                                    "limit": limit_obj,
                                }
                            }
                        }
                    }
            if override_obj:
                self.env["OPENCODE_CONFIG_CONTENT"] = json.dumps(override_obj, ensure_ascii=False)
        self.cwd = cwd
        self.stderr_path = stderr_path
        self.low_cpu_mode = bool(low_cpu_mode)
        self.priority_mode = str(priority_mode or "idle")
        self.job_memory_limit_mb = max(0, int(job_memory_limit_mb or 0))
        self.job_cpu_rate_percent = max(0, min(100, int(job_cpu_rate_percent or 0)))

        self.proc: Optional[subprocess.Popen[bytes]] = None
        self._stderr_handle: Optional[Any] = None
        self._closed = threading.Event()
        self.base_url: str = ""
        self._host: str = "127.0.0.1"
        self._port: int = 0
        self.server_info: Dict[str, Any] = {}
        self._session_system_prompts: Dict[str, str] = {}
        self._session_dirs: Dict[str, str] = {}
        self._session_models: Dict[str, str] = {}
        self._stdout_drain_thread: Optional[threading.Thread] = None

    def start(self, *, client_name: str = "codex-relay-castor", client_version: str = "1.0.0", timeout: float = 60.0) -> None:
        _ = (client_name, client_version)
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
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                preexec_fn=_lower_posix_priority if self.low_cpu_mode else None,
                **options,
            )

        # Read startup banner from stdout until `http://127.0.0.1:<port>` appears
        found_url: List[str] = []
        ready_ev = threading.Event()

        def _read_stdout() -> None:
            stdout = self.proc.stdout if self.proc is not None else None
            if stdout is None:
                ready_ev.set()
                return
            try:
                for raw in stdout:
                    if self._closed.is_set():
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not found_url:
                        m = re.search(r"http://(?:127\.0\.0\.1|localhost):(\d+)", line)
                        if m:
                            found_url.append(m.group(0))
                            ready_ev.set()
            except OSError:
                pass
            finally:
                ready_ev.set()

        self._stdout_drain_thread = threading.Thread(target=_read_stdout, name="opencode-stdout", daemon=True)
        self._stdout_drain_thread.start()

        if not ready_ev.wait(timeout=timeout) or not found_url:
            rc = self.proc.poll() if self.proc else None
            self.close()
            raise RuntimeError(f"OpenCode serve 启动超时或提前退出 (exit={rc})。")

        self.base_url = found_url[0].rstrip("/")
        parsed = urllib.parse.urlsplit(self.base_url)
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or 4096
        self.server_info = {"backend": "opencode", "base_url": self.base_url}

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc else None

    @property
    def windows_job_name(self) -> Optional[str]:
        job = getattr(self.proc, "castor_job", None) if self.proc else None
        return getattr(job, "name", None) if job else None

    def _http_json(
        self,
        method: str,
        path: str,
        *,
        body: Optional[Dict[str, Any]] = None,
        directory: Optional[Path] = None,
        timeout: float = 30.0,
    ) -> Any:
        if self._closed.is_set() or not self._port:
            raise RuntimeError("OpenCode serve 连接已关闭。")
        full_path = path
        if directory is not None:
            sep = "&" if "?" in full_path else "?"
            full_path = f"{full_path}{sep}directory={urllib.parse.quote(str(directory), safe='')}"
        conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
        try:
            headers: Dict[str, str] = {"Accept": "application/json"}
            raw_body: Optional[bytes] = None
            if body is not None:
                raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, full_path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            if resp.status >= 400:
                detail = data.decode("utf-8", errors="replace").strip()[:400]
                raise RuntimeError(f"OpenCode `{method} {path}` HTTP {resp.status}: {detail}")
            if not data:
                return None
            try:
                return json.loads(data.decode("utf-8", errors="replace"))
            except ValueError:
                return data.decode("utf-8", errors="replace")
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def read_config(self, *, cwd: Optional[Path] = None, timeout: float = 15.0) -> Dict[str, Any]:
        try:
            cfg = self._http_json("GET", "/config", directory=cwd or self.cwd, timeout=timeout)
            return {"config": cfg if isinstance(cfg, dict) else {}, "backend": "opencode"}
        except Exception:
            return {"config": {}, "backend": "opencode"}

    def thread_start(
        self,
        *,
        cwd: Path,
        model: Optional[str] = None,
        sandbox: Optional[str] = None,
        sandbox_mode: Optional[str] = None,
        approval_policy: str = "never",
        approvals_reviewer: Optional[str] = None,
        service_tier: Optional[str] = None,
        developer_instructions: Optional[str] = None,
        config_overrides: Optional[Dict[str, Any]] = None,
        timeout: float = 120.0,
        **_extra: Any,
    ) -> Dict[str, Any]:
        _ = (sandbox, sandbox_mode, service_tier, approval_policy, approvals_reviewer, config_overrides, _extra)
        eff_model = normalize_opencode_model(model or DEFAULT_OPENCODE_MODEL)
        payload: Dict[str, Any] = {}
        m_obj = split_opencode_model(eff_model)
        if m_obj:
            payload["model"] = {"providerID": m_obj["providerID"], "id": m_obj["modelID"]}
        res = self._http_json("POST", "/session", body=payload, directory=cwd, timeout=timeout)
        sid = str((res or {}).get("id") or "") if isinstance(res, dict) else ""
        if not sid:
            raise RuntimeError(f"OpenCode 创建会话失败：{res}")
        if developer_instructions:
            self._session_system_prompts[sid] = developer_instructions
        if eff_model:
            self._session_models[sid] = eff_model
        self._session_dirs[sid] = str(cwd)
        return {
            "thread": {"id": sid},
            "model": eff_model,
            "reasoningEffort": LOCKED_OPENCODE_VARIANT if self.lock_thinking_variant else None,
            "serviceTier": None,
            "backend": "opencode",
        }

    # Backward-compatible alias
    start_thread = thread_start

    def thread_resume(
        self,
        *,
        thread_id: str,
        cwd: Optional[Path] = None,
        model: Optional[str] = None,
        sandbox: Optional[str] = None,
        sandbox_mode: Optional[str] = None,
        approval_policy: str = "never",
        approvals_reviewer: Optional[str] = None,
        service_tier: Optional[str] = None,
        developer_instructions: Optional[str] = None,
        timeout: float = 120.0,
        **_extra: Any,
    ) -> Dict[str, Any]:
        _ = (sandbox, sandbox_mode, service_tier, approval_policy, approvals_reviewer, _extra)
        eff_cwd = cwd or self.cwd
        eff_model = normalize_opencode_model(model or DEFAULT_OPENCODE_MODEL)
        self._http_json("GET", f"/session/{urllib.parse.quote(thread_id, safe='')}", directory=eff_cwd, timeout=timeout)
        if developer_instructions:
            self._session_system_prompts[thread_id] = developer_instructions
        if eff_model:
            self._session_models[thread_id] = eff_model
        if eff_cwd is not None:
            self._session_dirs[thread_id] = str(eff_cwd)
        return {
            "thread": {"id": thread_id},
            "model": eff_model,
            "reasoningEffort": LOCKED_OPENCODE_VARIANT if self.lock_thinking_variant else None,
            "serviceTier": None,
            "backend": "opencode",
        }

    # Backward-compatible alias
    resume_thread = thread_resume

    def turn_steer(self, *, thread_id: str, expected_turn_id: str, text: str, timeout: float = 15.0) -> Any:
        _ = expected_turn_id
        d = Path(self._session_dirs[thread_id]) if thread_id in self._session_dirs else self.cwd
        steer_body: Dict[str, Any] = {"parts": [{"type": "text", "text": text}]}
        m_obj = split_opencode_model(self._session_models.get(thread_id) or DEFAULT_OPENCODE_MODEL)
        if m_obj:
            steer_body["model"] = m_obj
        if self.lock_thinking_variant:
            steer_body["variant"] = LOCKED_OPENCODE_VARIANT
        sys_prompt = self._session_system_prompts.get(thread_id)
        if sys_prompt:
            steer_body["system"] = sys_prompt
        return self._http_json(
            "POST",
            f"/session/{urllib.parse.quote(thread_id, safe='')}/prompt_async",
            body=steer_body,
            directory=d,
            timeout=timeout,
        )

    def turn_interrupt(self, *, thread_id: str, turn_id: str, timeout: float = 15.0) -> Any:
        _ = turn_id
        d = Path(self._session_dirs[thread_id]) if thread_id in self._session_dirs else self.cwd
        return self._http_json(
            "POST",
            f"/session/{urllib.parse.quote(thread_id, safe='')}/abort",
            body={},
            directory=d,
            timeout=timeout,
        )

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
        approvals_reviewer: Optional[str] = None,
        sandbox_policy: Optional[Dict[str, Any]] = None,
        output_schema: Optional[Dict[str, Any]] = None,
        events_path: Optional[Path] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_token_usage: Optional[Callable[[Dict[str, Any], str], Optional[Dict[str, Any]]]] = None,
        cancel_event: Optional[threading.Event] = None,
        active_turn_holder: Optional[Dict[str, Optional[str]]] = None,
        moderation_stall_timeout_sec: float = 120.0,
        interrupt_tool_grace_sec: float = 25.0,
    ) -> TurnResult:
        _ = (service_tier, approval_policy, approvals_reviewer, output_schema, moderation_stall_timeout_sec, interrupt_tool_grace_sec)
        started = time.monotonic()
        turn_id = f"oc-turn-{int(time.time() * 1000)}"
        result = TurnResult(thread_id=thread_id, turn_id=turn_id, status="failed")
        if active_turn_holder is not None:
            active_turn_holder["thread_id"] = thread_id
            active_turn_holder["turn_id"] = turn_id

        is_read_only = isinstance(sandbox_policy, dict) and sandbox_policy.get("type") == "readOnly"
        self._session_dirs[thread_id] = str(cwd)

        # Open SSE stream BEFORE sending prompt_async so zero events are missed
        sse_path = f"/event?directory={urllib.parse.quote(str(cwd), safe='')}"
        sse_conn = http.client.HTTPConnection(self._host, self._port, timeout=30.0)
        sse_resp: Optional[http.client.HTTPResponse] = None
        events_fh = None
        turn_done = threading.Event()
        if events_path is not None:
            events_path.parent.mkdir(parents=True, exist_ok=True)
            events_fh = events_path.open("a", encoding="utf-8", newline="\n")

        def _emit_local_event(method: str, params: Dict[str, Any]) -> None:
            ev = {"method": method, "params": params}
            result.event_count += 1
            result.last_event_method = method
            if events_fh is not None:
                try:
                    events_fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
                    events_fh.flush()
                except OSError:
                    pass
            if on_event is not None:
                try:
                    on_event(ev)
                except Exception:
                    pass

        try:
            sse_conn.request("GET", sse_path, headers={"Accept": "text/event-stream"})
            sse_resp = sse_conn.getresponse()
            if sse_resp.status >= 400:
                raise RuntimeError(f"OpenCode SSE `/event` 连接失败: HTTP {sse_resp.status}")
            # Keep socket blocking and use select() so long model reasoning never corrupts HTTPResponse buffer
            if sse_conn.sock is not None:
                sse_conn.sock.settimeout(None)

            prompt_body: Dict[str, Any] = {"parts": [{"type": "text", "text": prompt_text}]}
            eff_turn_model = normalize_opencode_model(model or self._session_models.get(thread_id) or DEFAULT_OPENCODE_MODEL)
            if eff_turn_model:
                self._session_models[thread_id] = eff_turn_model
            m_obj = split_opencode_model(eff_turn_model)
            if m_obj:
                prompt_body["model"] = m_obj
            if self.lock_thinking_variant:
                # Default: lock thinking variant to `high` to match verified working Gemini Neon config
                # and prevent 400 errors from low/medium/off thinking effort changes.
                prompt_body["variant"] = LOCKED_OPENCODE_VARIANT
            elif isinstance(effort, str) and effort.strip():
                prompt_body["variant"] = effort.strip()
            sys_prompt = self._session_system_prompts.get(thread_id)
            if sys_prompt:
                prompt_body["system"] = sys_prompt

            _emit_local_event("turn/started", {"turn": {"id": turn_id}})
            self._http_json(
                "POST",
                f"/session/{urllib.parse.quote(thread_id, safe='')}/prompt_async",
                body=prompt_body,
                directory=cwd,
                timeout=30.0,
            )

            seen_assistant_steps: Dict[str, Dict[str, int]] = {}
            assistant_msg_ids: set[str] = set()
            user_msg_ids: set[str] = set()
            seen_tool_starts: set[str] = set()
            seen_tool_completes: set[str] = set()
            part_texts: Dict[str, str] = {}
            interrupt_sent = False
            saw_busy = False
            had_assistant_error = False

            # Dedicated SSE reader thread avoids Python 3 BufferedReader + select() deadlock
            # when multiple SSE events arrive in the same TCP packet (e.g. final text + session.idle).
            line_q: "queue.Queue[Optional[bytes]]" = queue.Queue()
            sse_reader_error: List[str] = []

            def _read_sse_lines() -> None:
                try:
                    while not self._closed.is_set() and not turn_done.is_set():
                        raw_ln = sse_resp.readline()
                        if not raw_ln:
                            break
                        line_q.put(raw_ln)
                except (OSError, AttributeError, ValueError) as exc:
                    if not self._closed.is_set() and not turn_done.is_set():
                        sse_reader_error.append(str(exc))
                finally:
                    line_q.put(None)

            sse_thread = threading.Thread(target=_read_sse_lines, name="opencode-sse", daemon=True)
            sse_thread.start()

            data_lines: List[str] = []
            while not self._closed.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        self.turn_interrupt(thread_id=thread_id, turn_id=turn_id, timeout=5.0)
                    except Exception:
                        pass
                    result.status = "cancelled"
                    result.error_message = "任务已由用户取消。"
                    break

                try:
                    raw_line = line_q.get(timeout=0.5)
                except queue.Empty:
                    if self.proc is not None and self.proc.poll() is not None:
                        result.status = "failed"
                        result.error_message = f"OpenCode serve 进程提前退出 (code={self.proc.returncode})。"
                        break
                    continue

                if raw_line is None:
                    if sse_reader_error and not result.error_message:
                        result.error_message = f"OpenCode SSE 连接异常中断：{sse_reader_error[0]}"
                    if self.proc is not None and self.proc.poll() is not None and result.status not in ("completed", "interrupted", "cancelled"):
                        result.status = "failed"
                        if not result.error_message:
                            result.error_message = f"OpenCode serve 连接断开 (code={self.proc.returncode})。"
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                    continue
                if line != "":
                    continue
                if not data_lines:
                    continue
                payload_str = "\n".join(data_lines)
                data_lines.clear()
                try:
                    ev_obj = json.loads(payload_str)
                except ValueError:
                    continue
                if not isinstance(ev_obj, dict):
                    continue

                ev_type = str(ev_obj.get("type") or "")
                props = ev_obj.get("properties") if isinstance(ev_obj.get("properties"), dict) else {}

                # Filter to this session (when sessionID is present)
                ev_sid = (
                    props.get("sessionID")
                    or (props.get("info") or {}).get("sessionID")
                    or (props.get("part") or {}).get("sessionID")
                )
                if ev_sid and str(ev_sid) != thread_id:
                    continue

                # Auto-respond to permission requests in headless mode (with dual-endpoint compatibility)
                if ev_type in ("permission.asked", "permission.updated"):
                    req_id = props.get("id") or (props.get("permission") or {}).get("id")
                    if isinstance(req_id, str) and req_id.strip():
                        reply_val = "reject" if is_read_only else "always"
                        try:
                            self._http_json(
                                "POST",
                                f"/permission/{urllib.parse.quote(req_id, safe='')}/reply",
                                body={"reply": reply_val},
                                directory=cwd,
                                timeout=10.0,
                            )
                        except Exception:
                            try:
                                self._http_json(
                                    "POST",
                                    f"/session/{urllib.parse.quote(thread_id, safe='')}/permissions/{urllib.parse.quote(req_id, safe='')}",
                                    body={"response": reply_val},
                                    directory=cwd,
                                    timeout=10.0,
                                )
                            except Exception:
                                pass
                    continue

                if ev_type == "session.status":
                    st = props.get("status") if isinstance(props.get("status"), dict) else {}
                    stype = str(st.get("type") or "")
                    if stype == "busy":
                        saw_busy = True
                    elif stype == "idle" and (saw_busy or result.assistant_turns_delta > 0 or part_texts or had_assistant_error):
                        if result.interrupted_by_guard:
                            result.status = "interrupted"
                        elif had_assistant_error:
                            result.status = "failed"
                        else:
                            result.status = "completed"
                        _emit_local_event("turn/completed", {"turn": {"id": turn_id, "status": result.status}})
                        break

                elif ev_type == "session.idle":
                    if saw_busy or result.assistant_turns_delta > 0 or part_texts or had_assistant_error:
                        if result.interrupted_by_guard:
                            result.status = "interrupted"
                        elif had_assistant_error:
                            result.status = "failed"
                        else:
                            result.status = "completed"
                        _emit_local_event("turn/completed", {"turn": {"id": turn_id, "status": result.status}})
                        break

                elif ev_type == "session.error":
                    err_obj = props.get("error")
                    if isinstance(err_obj, dict):
                        err_msg = str(
                            (err_obj.get("data") or {}).get("message")
                            or err_obj.get("message")
                            or err_obj.get("name")
                            or err_obj
                        )
                    else:
                        err_msg = str(err_obj or "OpenCode session error")
                    result.status = "interrupted" if result.interrupted_by_guard else "failed"
                    result.error_message = err_msg
                    _emit_local_event("turn/error", {"error": {"message": err_msg}})
                    break

                elif ev_type == "message.part.updated":
                    part = props.get("part") if isinstance(props.get("part"), dict) else {}
                    ptype = str(part.get("type") or "")
                    pid = str(part.get("id") or "")
                    part_mid = str(part.get("messageID") or "")
                    if ptype == "text" and isinstance(part.get("text"), str):
                        if not part_mid or part_mid not in user_msg_ids:
                            if pid:
                                part_texts[pid] = part["text"]
                            result.last_agent_message = part["text"]
                    elif ptype == "tool":
                        state = part.get("state") if isinstance(part.get("state"), dict) else {}
                        t_status = str(state.get("status") or "")
                        t_name = str(part.get("tool") or "tool")
                        if pid and pid not in seen_tool_starts:
                            seen_tool_starts.add(pid)
                            result.tool_calls_started += 1
                            _emit_local_event("item/started", {"item": {"id": pid, "type": "mcpToolCall", "tool": t_name}})
                        if t_status in ("completed", "error") and pid and pid not in seen_tool_completes:
                            seen_tool_completes.add(pid)
                            result.tool_calls_completed += 1
                            _emit_local_event("item/completed", {"item": {"id": pid, "type": "mcpToolCall", "tool": t_name}})

                elif ev_type == "message.updated":
                    info = props.get("info") if isinstance(props.get("info"), dict) else {}
                    role = info.get("role")
                    msg_id = str(info.get("id") or "")
                    if role == "user":
                        if msg_id:
                            user_msg_ids.add(msg_id)
                        continue
                    if role != "assistant":
                        continue
                    if msg_id:
                        assistant_msg_ids.add(msg_id)
                    if info.get("error"):
                        had_assistant_error = True
                        err_obj = info["error"]
                        if isinstance(err_obj, dict):
                            err_msg = str(
                                (err_obj.get("data") or {}).get("message")
                                or err_obj.get("message")
                                or err_obj.get("name")
                                or err_obj
                            )
                        else:
                            err_msg = str(err_obj)
                        result.error_message = err_msg
                        _emit_local_event("turn/error", {"error": {"message": err_msg}})
                    elif (info.get("time") or {}).get("completed") if isinstance(info.get("time"), dict) else None:
                        had_assistant_error = False
                    tokens = info.get("tokens")
                    last_u = _extract_opencode_usage(tokens)
                    # Trigger turn/usage callback once a step finishes or reports non-zero output/tokens
                    completed_ts = (info.get("time") or {}).get("completed") if isinstance(info.get("time"), dict) else None
                    if msg_id and last_u.get("input_tokens", 0) > 0 and (completed_ts or last_u.get("output_tokens", 0) > 0):
                        prev_u = seen_assistant_steps.get(msg_id)
                        if prev_u != last_u:
                            is_new_step = prev_u is None
                            seen_assistant_steps[msg_id] = last_u
                            if is_new_step:
                                result.assistant_turns_delta += 1
                            result.last_usage = last_u
                            result.last_context_input_tokens = last_u["input_tokens"]
                            # Aggregate total usage across steps in this turn
                            agg = {k: 0 for k in last_u}
                            for step_u in seen_assistant_steps.values():
                                for k, v in step_u.items():
                                    agg[k] = agg.get(k, 0) + int(v or 0)
                            result.total_usage = agg
                            if is_new_step and on_token_usage is not None and not interrupt_sent:
                                action = on_token_usage(
                                    {
                                        "last": last_u,
                                        "total": agg,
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
                                        interrupt_sent = True
                                        result.interrupted_by_guard = True
                                        result.interrupt_reason = str(action.get("reason") or "redline_guard")
                                        try:
                                            self.turn_interrupt(thread_id=thread_id, turn_id=turn_id)
                                        except Exception:
                                            pass

            # Backfill final assistant text from GET /session/{id}/message if SSE text was fragmented
            if result.status == "completed" and not result.last_agent_message:
                try:
                    msgs = self._http_json(
                        "GET",
                        f"/session/{urllib.parse.quote(thread_id, safe='')}/message?limit=5",
                        directory=cwd,
                        timeout=10.0,
                    )
                    if isinstance(msgs, list):
                        for item in reversed(msgs):
                            if isinstance(item, dict) and (item.get("info") or {}).get("role") == "assistant":
                                texts = [
                                    p.get("text", "")
                                    for p in (item.get("parts") or [])
                                    if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
                                ]
                                if texts:
                                    result.last_agent_message = "\n".join(texts).strip()
                                    break
                except Exception:
                    pass
        except Exception as exc:
            if not result.error_message:
                result.error_message = str(exc)
            if result.status not in ("cancelled", "interrupted"):
                result.status = "failed"
        finally:
            turn_done.set()
            if active_turn_holder is not None:
                active_turn_holder["turn_id"] = None
            try:
                if sse_resp is not None:
                    sse_resp.close()
                sse_conn.close()
            except OSError:
                pass
            if events_fh is not None:
                try:
                    events_fh.close()
                except OSError:
                    pass
            result.duration_seconds = round(time.monotonic() - started, 2)
        return result

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        proc = self.proc
        self.proc = None
        if proc is not None:
            job = getattr(proc, "castor_job", None) if WINDOWS else None
            try:
                if proc.poll() is None:
                    if WINDOWS and job is not None:
                        try:
                            job.terminate()
                        except Exception:
                            proc.terminate()
                    elif WINDOWS:
                        proc.terminate()
                    else:
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        except OSError:
                            proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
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
            except OSError:
                pass
            finally:
                if WINDOWS and job is not None:
                    try:
                        job.wait_until_empty(timeout=2.0)
                    except Exception:
                        pass
                    try:
                        job.close()
                    except Exception:
                        pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except (OSError, ValueError):
                        pass
        if self._stderr_handle is not None:
            try:
                self._stderr_handle.close()
            except OSError:
                pass
            self._stderr_handle = None
