#!/usr/bin/env bash
# Codex & OpenCode Relay Castor 交互式安装与更新脚本。
# 适配验证版本：Codex CLI 0.180.0 / OpenCode CLI 1.19.6 / Python 3.11+。
# 绝不修改 ~/.codex/config.toml 或 ~/.gemini/config/config.json。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SOURCE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"
NON_INTERACTIVE=0
TARGET_DIR="$HOME/.gemini/config/plugins/codex-relay-castor-public"
STATE_DIR="$HOME/.gemini/codex-relay-castor-public"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || command -v python || true)}"

for arg in "$@"; do
  case "$arg" in
    --non-interactive|-y) NON_INTERACTIVE=1 ;;
    *) TARGET_DIR="$arg" ;;
  esac
done

if [[ -z "$PYTHON_BIN" ]]; then
  echo "未在 PATH 中找到 python3 / python，请通过 PYTHON_BIN 指定 Python 3.11+ 路径。" >&2
  exit 1
fi

prompt_default() {
  local msg="$1" def="$2" val=""
  read -r -p "$msg [默认: $def]: " val || true
  if [[ -z "${val// /}" ]]; then
    printf '%s' "$def"
  else
    printf '%s' "$val"
  fi
}

echo "====================================================="
echo "  Codex & OpenCode Relay Castor 安装向导"
echo "====================================================="
echo "适配版本参考：Codex CLI 0.180.0 | OpenCode CLI 1.19.6 | Python 3.11+"
echo "本机环境检测："
echo "  - Python   : $("$PYTHON_BIN" --version 2>&1) ($PYTHON_BIN)"
echo "  - Codex CLI: $(command -v codex >/dev/null && codex --version 2>&1 || echo '未检测到')"
echo "  - OpenCode : $(command -v opencode >/dev/null && opencode --version 2>&1 || echo '未检测到')"
echo "源目录  ：$SOURCE_ROOT"
echo "安装目标：$TARGET_DIR"
echo ""

# cloud-rules-block:sh-defaults
CLI_MODE="both"
CONTEXT_WINDOW=400000
STEER_CTX=320000
HARD_INT_CTX=368000
OC_CONTEXT_WINDOW=1000000
OC_STEER_CTX=800000
OC_HARD_INT_CTX=850000
MIN_USER_TURNS=2
MIN_ASSISTANT_TURNS=21
STEER_TURNS=104
HARD_INT_TURNS=120
HARD_MAX_TURNS=130
STEER_CALLS=112
HARD_INT_CALLS=129
HARD_MAX_CALLS=140
COMPACTION_MODE="force_off"
# /cloud-rules-block:sh-defaults
REQUIRE_PUSH="true"
CUSTOM_REQUIREMENTS=""

if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
  echo "接下来将询问你的使用需求（直接按回车保留默认值，安装后也可随时通过 relay_settings 动态修改）："
  CLI_MODE="$(prompt_default '1) 主要使用的 CLI（codex / opencode / both）' "$CLI_MODE")"
  STATE_DIR="$(prompt_default '2) 状态、工作树与日志目录' "$STATE_DIR")"
  CONTEXT_WINDOW="$(prompt_default '3) 默认上下文窗口上限（tokens，如 400000 即 400K）' "$CONTEXT_WINDOW")"
  STEER_CTX="$(prompt_default '4) Codex 软提醒交接水位（tokens，80% 安全冗余）' "$STEER_CTX")"
  HARD_INT_CTX="$(prompt_default '5) Codex 硬停交接水位（tokens，92% 红线）' "$HARD_INT_CTX")"
  if [[ "$CLI_MODE" == "opencode" || "$CLI_MODE" == "both" ]]; then
    OC_STEER_CTX="$(prompt_default '6) OpenCode/Gemini 软提醒水位（tokens）' "$OC_STEER_CTX")"
    OC_HARD_INT_CTX="$(prompt_default '7) OpenCode/Gemini 硬停水位（tokens）' "$OC_HARD_INT_CTX")"
  fi
  MIN_USER_TURNS="$(prompt_default '8) 最少用户交互轮数' "$MIN_USER_TURNS")"
  MIN_ASSISTANT_TURNS="$(prompt_default '9) 最少助手迭代轮数' "$MIN_ASSISTANT_TURNS")"
  STEER_TURNS="$(prompt_default '10) 软提醒交接轮数' "$STEER_TURNS")"
  HARD_INT_TURNS="$(prompt_default '11) 硬停交接轮数' "$HARD_INT_TURNS")"
  HARD_MAX_TURNS="$(prompt_default '12) 单段最大轮数上限' "$HARD_MAX_TURNS")"
  COMPACTION_MODE="$(prompt_default '13) 上下文压缩策略（adaptive / force_off / force_on）' "$COMPACTION_MODE")"
  push_ans="$(prompt_default '14) 清理工作树前是否校验 git push（y/n）' 'y')"
  if [[ "${push_ans,,}" == "n" || "${push_ans,,}" == "no" || "${push_ans,,}" == "0" ]]; then
    REQUIRE_PUSH="false"
  fi
  read -r -p "15) 补充自定义需求或备注（可选，直接回车跳过）: " CUSTOM_REQUIREMENTS || true

  echo ""
  echo "---------------- 配置确认 ----------------"
  echo "CLI 模式        : $CLI_MODE"
  echo "状态目录        : $STATE_DIR"
  echo "上下文窗口上限  : $CONTEXT_WINDOW (软提醒 $STEER_CTX / 硬停 $HARD_INT_CTX)"
  echo "OpenCode 水位   : 软提醒 $OC_STEER_CTX / 硬停 $OC_HARD_INT_CTX"
  echo "轮次阈值        : 用户>=$MIN_USER_TURNS, 助手>=$MIN_ASSISTANT_TURNS, 交接 $STEER_TURNS/$HARD_INT_TURNS/$HARD_MAX_TURNS"
  echo "压缩策略        : $COMPACTION_MODE"
  echo "清理前 push 校验: $REQUIRE_PUSH"
  [[ -n "$CUSTOM_REQUIREMENTS" ]] && echo "补充自定义需求  : $CUSTOM_REQUIREMENTS"
  echo "------------------------------------------"
  confirm="$(prompt_default '确认按以上配置执行安装？（y/n）' 'y')"
  if [[ "${confirm,,}" == "n" || "${confirm,,}" == "no" ]]; then
    echo "已取消安装。"
    exit 0
  fi
fi

mkdir -p "$TARGET_DIR" "$STATE_DIR"
for item in plugin.json README.md assets docs rules skills mcp scripts; do
  if [[ -e "$SOURCE_ROOT/$item" ]]; then
    rm -rf "$TARGET_DIR/$item"
    cp -R "$SOURCE_ROOT/$item" "$TARGET_DIR/$item"
  fi
done
find "$TARGET_DIR" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

"$PYTHON_BIN" - "$SOURCE_ROOT" "$TARGET_DIR" "$STATE_DIR" "$PYTHON_BIN" \
  "$CLI_MODE" "$CONTEXT_WINDOW" "$STEER_CTX" "$HARD_INT_CTX" \
  "$OC_CONTEXT_WINDOW" "$OC_STEER_CTX" "$OC_HARD_INT_CTX" \
  "$MIN_USER_TURNS" "$MIN_ASSISTANT_TURNS" "$STEER_TURNS" "$HARD_INT_TURNS" "$HARD_MAX_TURNS" \
  "$STEER_CALLS" "$HARD_INT_CALLS" "$HARD_MAX_CALLS" \
  "$COMPACTION_MODE" "$REQUIRE_PUSH" "$CUSTOM_REQUIREMENTS" <<'PY'
import json, pathlib, sys

(
    src_root_s, dst_root_s, state_dir_s, py_bin,
    cli_mode, ctx_win, steer_ctx, hard_ctx,
    oc_ctx_win, oc_steer, oc_hard,
    min_u, min_a, steer_t, hard_t, max_t,
    steer_c, hard_c, max_c,
    comp_mode, req_push, custom_req,
) = sys.argv[1:]

src_root = pathlib.Path(src_root_s).resolve()
dst_root = pathlib.Path(dst_root_s).resolve()
state_dir = pathlib.Path(state_dir_s).expanduser().resolve()
state_dir.mkdir(parents=True, exist_ok=True)

settings = {
    "default_cli_mode": cli_mode if cli_mode in ("codex", "opencode", "both") else "both",
    "compaction_mode": comp_mode if comp_mode in ("adaptive", "force_off", "force_on") else "force_off",
    "require_git_push_before_cleanup": req_push.lower() == "true",
    "custom_requirements": custom_req.strip(),
    "thresholds": {
        "min_user_turns": int(min_u),
        "min_assistant_turns": int(min_a),
        "steer_handoff_turns": int(steer_t),
        "hard_interrupt_turns": int(hard_t),
        "hard_max_turns": int(max_t),
        "steer_handoff_calls": int(steer_c),
        "hard_interrupt_calls": int(hard_c),
        "hard_max_calls": int(max_c),
        "steer_context_tokens": int(steer_ctx),
        "hard_interrupt_context_tokens": int(hard_ctx),
        "hard_max_context_tokens": int(ctx_win),
        "max_min_turn_followups": 4,
    },
    "cloud_rules": {
        "enabled": True,
        "apply_mode": "overlay",
        "poll_interval_sec": 300,
        "timeout_sec": 8,
        "urls": [
            "https://raw.githubusercontent.com/CX330J/codex-relay-castor-public/main/rules/cloud_rules.json",
            "https://cdn.jsdelivr.net/gh/CX330J/codex-relay-castor-public@main/rules/cloud_rules.json",
        ],
    },
    "provider_compaction_profiles": {
        "relay_strict": {
            "supports_compaction": False,
            "context_window": int(ctx_win),
            "steer_context_tokens": int(steer_ctx),
            "hard_interrupt_context_tokens": int(hard_ctx),
            "steer_handoff_turns": int(steer_t),
            "hard_interrupt_turns": int(hard_t),
            "hard_max_turns": int(max_t),
            "steer_handoff_calls": int(steer_c),
            "hard_interrupt_calls": int(hard_c),
            "hard_max_calls": int(max_c),
        },
        "gemini": {
            "supports_compaction": False,
            "context_window": int(oc_ctx_win),
            "steer_context_tokens": int(oc_steer),
            "hard_interrupt_context_tokens": int(oc_hard),
        },
        "neon": {
            "supports_compaction": False,
            "context_window": int(oc_ctx_win),
            "steer_context_tokens": int(oc_steer),
            "hard_interrupt_context_tokens": int(oc_hard),
        },
    },
}
(state_dir / "settings.json").write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

server_py = str((dst_root / "mcp" / "mcp_bootstrap.py").resolve())
hook_py = str((dst_root / "mcp" / "hook.py").resolve())

mcp_cfg = json.loads((src_root / "mcp_config.json").read_text(encoding="utf-8"))
mcp_cfg["mcpServers"]["relay"]["command"] = py_bin
mcp_cfg["mcpServers"]["relay"]["args"] = [server_py]
mcp_cfg["mcpServers"]["relay"].setdefault("env", {})["RELAY_CASTOR_STATE_DIR"] = str(state_dir)
(dst_root / "mcp_config.json").write_text(json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

hooks_cfg = {
    "codex-relay-castor-wakeup": {
        "PreInvocation": [
            {
                "type": "command",
                "command": f'if [ -f "{hook_py}" ]; then "{py_bin}" -X utf8 "{hook_py}"; fi',
                "timeout": 10,
            }
        ]
    }
}
(dst_root / "hooks.json").write_text(json.dumps(hooks_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

echo ""
echo "安装完成！独立插件已部署到：$TARGET_DIR"
echo "动态配置文件已写入：$STATE_DIR/settings.json"
echo "提示：本安装脚本未触碰 ~/.codex/config.toml 与 ~/.gemini/config/config.json。"
echo "后续可随时调用 relay_settings 或编辑 settings.json 动态调整上下文上限与轮次阈值。"
