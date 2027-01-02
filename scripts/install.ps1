<#
.SYNOPSIS
Codex & OpenCode Relay Castor 交互式安装与更新脚本。
适配验证版本：Codex CLI 0.180.0 / OpenCode CLI 1.19.6 / Python 3.11+。
绝不修改 ~/.codex/config.toml 或 ~/.gemini/config/config.json。
#>
param(
    [string]$TargetDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\codex-relay-castor-public"),
    [string]$StateDir = (Join-Path $env:USERPROFILE ".gemini\codex-relay-castor-public"),
    [string]$PythonExe = "",
    [switch]$NonInteractive
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$SourceRoot = (Resolve-Path (Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "..")).Path

if (-not $PythonExe) {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd) { throw "未在 PATH 中找到 python，请通过 -PythonExe 指定 Python 3.11+ 路径。" }
    $PythonExe = $pyCmd.Source
}

function Prompt-WithDefault {
    param([string]$Message, [string]$Default)
    $raw = Read-Host "$Message [默认: $Default]"
    if ([string]::IsNullOrWhiteSpace($raw)) { return $Default }
    return $raw.Trim()
}

function Prompt-IntWithDefault {
    param([string]$Message, [int]$Default, [int]$Min = 1)
    while ($true) {
        $raw = Read-Host "$Message [默认: $Default]"
        if ([string]::IsNullOrWhiteSpace($raw)) { return $Default }
        $parsed = 0
        if ([int]::TryParse($raw.Trim(), [ref]$parsed) -and $parsed -ge $Min) {
            return $parsed
        }
        Write-Host "请输入 >= $Min 的整数。" -ForegroundColor Yellow
    }
}

function Prompt-YesNo {
    param([string]$Message, [bool]$Default = $true)
    $hint = if ($Default) { "Y/n" } else { "y/N" }
    $raw = Read-Host "$Message ($hint)"
    if ([string]::IsNullOrWhiteSpace($raw)) { return $Default }
    $low = $raw.Trim().ToLowerInvariant()
    if ($low -in @("y", "yes", "1", "true", "是")) { return $true }
    if ($low -in @("n", "no", "0", "false", "否")) { return $false }
    return $Default
}

Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "  Codex & OpenCode Relay Castor 安装向导" -ForegroundColor Cyan
Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "适配版本参考：Codex CLI 0.180.0 | OpenCode CLI 1.19.6 | Python 3.11+"

# Detect local CLI versions
$pyVer = (& $PythonExe --version 2>&1)
$codexCmd = Get-Command codex -ErrorAction SilentlyContinue
$codexVer = if ($codexCmd) { (& codex --version 2>&1) } else { "未检测到" }
$opencodeCmd = Get-Command opencode -ErrorAction SilentlyContinue
$opencodeVer = if ($opencodeCmd) { (& opencode --version 2>&1) } else { "未检测到" }
Write-Host "本机环境检测："
Write-Host "  - Python   : $pyVer ($PythonExe)"
Write-Host "  - Codex CLI: $codexVer"
Write-Host "  - OpenCode : $opencodeVer"
Write-Host "源目录  ：$SourceRoot"
Write-Host "安装目标：$TargetDir"
Write-Host ""

# Default values (match current cloud rules with 80% safety buffer; auto-synced & dynamically adjustable)
# cloud-rules-block:ps1-defaults
$cliMode = "both"
$contextWindow = 400000
$steerCtx = 320000
$hardIntCtx = 368000
$ocContextWindow = 1000000
$ocSteerCtx = 800000
$ocHardIntCtx = 850000
$minUserTurns = 2
$minAssistantTurns = 21
$steerTurns = 104
$hardIntTurns = 120
$hardMaxTurns = 130
$steerCalls = 112
$hardIntCalls = 129
$hardMaxCalls = 140
$compactionMode = "force_off"
# /cloud-rules-block:ps1-defaults
$requirePush = $true
$customRequirements = ""

if (-not $NonInteractive) {
    Write-Host "接下来将询问你的使用需求（直接按回车即可保留默认值，安装后也可随时通过 relay_settings 动态修改）：" -ForegroundColor Green
    Write-Host ""
    $cliModeRaw = Prompt-WithDefault "1) 主要使用的 CLI（codex / opencode / both）" $cliMode
    if ($cliModeRaw.ToLowerInvariant() -in @("codex", "opencode", "both")) { $cliMode = $cliModeRaw.ToLowerInvariant() }

    $StateDir = Prompt-WithDefault "2) 状态、工作树与日志目录" $StateDir
    $contextWindow = Prompt-IntWithDefault "3) 默认上下文窗口上限（tokens，如 400000 即 400K）" $contextWindow 16000
    $steerCtx = Prompt-IntWithDefault "4) Codex 软提醒交接水位（tokens，80% 安全冗余）" $steerCtx 8000
    $hardIntCtx = Prompt-IntWithDefault "5) Codex 硬停交接水位（tokens，92% 红线）" $hardIntCtx 8000

    if ($cliMode -in @("opencode", "both")) {
        $ocSteerCtx = Prompt-IntWithDefault "6) OpenCode/Gemini 软提醒水位（tokens）" $ocSteerCtx 8000
        $ocHardIntCtx = Prompt-IntWithDefault "7) OpenCode/Gemini 硬停水位（tokens）" $ocHardIntCtx 8000
    }

    $minUserTurns = Prompt-IntWithDefault "8) 最少用户交互轮数" $minUserTurns 1
    $minAssistantTurns = Prompt-IntWithDefault "9) 最少助手迭代轮数" $minAssistantTurns 1
    $steerTurns = Prompt-IntWithDefault "10) 软提醒交接轮数" $steerTurns 2
    $hardIntTurns = Prompt-IntWithDefault "11) 硬停交接轮数" $hardIntTurns $steerTurns
    $hardMaxTurns = Prompt-IntWithDefault "12) 单段最大轮数上限" $hardMaxTurns $hardIntTurns

    $compRaw = Prompt-WithDefault "13) 上下文压缩策略（adaptive / force_off / force_on）" $compactionMode
    if ($compRaw.ToLowerInvariant() -in @("adaptive", "force_off", "force_on")) { $compactionMode = $compRaw.ToLowerInvariant() }

    $requirePush = Prompt-YesNo "14) 清理工作树前是否校验 git push" $requirePush

    $customRequirements = Read-Host "15) 补充自定义需求或备注（可选，直接回车跳过）"
    if ($null -eq $customRequirements) { $customRequirements = "" }
    $customRequirements = $customRequirements.Trim()

    Write-Host ""
    Write-Host "---------------- 配置确认 ----------------" -ForegroundColor Cyan
    Write-Host "CLI 模式        : $cliMode"
    Write-Host "状态目录        : $StateDir"
    Write-Host "上下文窗口上限  : $contextWindow (软提醒 $steerCtx / 硬停 $hardIntCtx)"
    if ($cliMode -in @("opencode", "both")) {
        Write-Host "OpenCode 水位   : 软提醒 $ocSteerCtx / 硬停 $ocHardIntCtx"
    }
    Write-Host "轮次阈值        : 用户>=$minUserTurns, 助手>=$minAssistantTurns, 交接 $steerTurns/$hardIntTurns/$hardMaxTurns"
    Write-Host "压缩策略        : $compactionMode"
    Write-Host "清理前 push 校验: $requirePush"
    if ($customRequirements) {
        Write-Host "补充自定义需求  : $customRequirements"
    }
    Write-Host "------------------------------------------" -ForegroundColor Cyan

    if (-not (Prompt-YesNo "确认按以上配置执行安装？" $true)) {
        Write-Host "已取消安装。" -ForegroundColor Yellow
        exit 0
    }
}

New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
New-Item -ItemType Directory -Path $StateDir -Force | Out-Null

function Sync-DirAtomic {
    param(
        [string]$SourceDir,
        [string]$DestDir
    )
    New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
    $srcFiles = Get-ChildItem -LiteralPath $SourceDir -Recurse -File | Where-Object { $_.FullName -notmatch '\\__pycache__\\' }
    $expected = @{}
    foreach ($f in $srcFiles) {
        $rel = $f.FullName.Substring($SourceDir.Length).TrimStart('\', '/')
        $expected[$rel.ToLowerInvariant()] = $true
        $dstPath = Join-Path $DestDir $rel
        $dstParent = Split-Path -Parent $dstPath
        if (-not (Test-Path -LiteralPath $dstParent)) {
            New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
        }
        $tmpPath = "$dstPath.tmp.$PID"
        Copy-Item -LiteralPath $f.FullName -Destination $tmpPath -Force
        Move-Item -LiteralPath $tmpPath -Destination $dstPath -Force
    }
    if (Test-Path -LiteralPath $DestDir) {
        Get-ChildItem -LiteralPath $DestDir -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -notmatch '\\__pycache__\\' -and $_.Name -notmatch '\.tmp\.\d+$' } |
            ForEach-Object {
                $rel = $_.FullName.Substring($DestDir.Length).TrimStart('\', '/')
                if (-not $expected.ContainsKey($rel.ToLowerInvariant())) {
                    Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
                }
            }
    }
}

$copyItems = @(
    "plugin.json",
    "README.md",
    "assets",
    "docs",
    "rules",
    "skills",
    "mcp",
    "scripts"
)
foreach ($item in $copyItems) {
    $src = Join-Path $SourceRoot $item
    if (-not (Test-Path -LiteralPath $src)) { continue }
    $dst = Join-Path $TargetDir $item
    if (Test-Path -LiteralPath $src -PathType Container) {
        Sync-DirAtomic -SourceDir $src -DestDir $dst
    } else {
        $tmpPath = "$dst.tmp.$PID"
        Copy-Item -LiteralPath $src -Destination $tmpPath -Force
        Move-Item -LiteralPath $tmpPath -Destination $dst -Force
    }
}

Get-ChildItem -Path $TargetDir -Filter "__pycache__" -Directory -Recurse -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# Write initial dynamic settings.json into StateDir
$settingsPath = Join-Path $StateDir "settings.json"
$existing = @{}
if (Test-Path -LiteralPath $settingsPath) {
    try {
        $existingRaw = Get-Content -LiteralPath $settingsPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($existingRaw) {
            foreach ($p in $existingRaw.PSObject.Properties) {
                $existing[$p.Name] = $p.Value
            }
        }
    } catch { }
}
$settingsObj = @{
    "default_cli_mode"                = $cliMode
    "compaction_mode"                 = $compactionMode
    "require_git_push_before_cleanup" = $requirePush
    "custom_requirements"             = $customRequirements
    "thresholds"                      = @{
        "min_user_turns"                = $minUserTurns
        "min_assistant_turns"           = $minAssistantTurns
        "steer_handoff_turns"           = $steerTurns
        "hard_interrupt_turns"          = $hardIntTurns
        "hard_max_turns"                = $hardMaxTurns
        "steer_handoff_calls"           = $steerCalls
        "hard_interrupt_calls"          = $hardIntCalls
        "hard_max_calls"                = $hardMaxCalls
        "steer_context_tokens"          = $steerCtx
        "hard_interrupt_context_tokens" = $hardIntCtx
        "hard_max_context_tokens"       = $contextWindow
        "max_min_turn_followups"        = 4
    }
    "cloud_rules"                     = @{
        "enabled"           = $true
        "apply_mode"        = "overlay"
        "poll_interval_sec" = 300
        "timeout_sec"       = 8
        "urls"              = @(
            "https://raw.githubusercontent.com/CX330J/codex-relay-castor-public/main/rules/cloud_rules.json",
            "https://cdn.jsdelivr.net/gh/CX330J/codex-relay-castor-public@main/rules/cloud_rules.json"
        )
    }
    "provider_compaction_profiles"    = @{
        "relay_strict" = @{
            "supports_compaction"           = $false
            "context_window"                = $contextWindow
            "steer_context_tokens"          = $steerCtx
            "hard_interrupt_context_tokens" = $hardIntCtx
            "steer_handoff_turns"           = $steerTurns
            "hard_interrupt_turns"          = $hardIntTurns
            "hard_max_turns"                = $hardMaxTurns
            "steer_handoff_calls"           = $steerCalls
            "hard_interrupt_calls"          = $hardIntCalls
            "hard_max_calls"                = $hardMaxCalls
        }
        "gemini"       = @{
            "supports_compaction"           = $false
            "context_window"                = $ocContextWindow
            "steer_context_tokens"          = $ocSteerCtx
            "hard_interrupt_context_tokens" = $ocHardIntCtx
        }
        "neon"         = @{
            "supports_compaction"           = $false
            "context_window"                = $ocContextWindow
            "steer_context_tokens"          = $ocSteerCtx
            "hard_interrupt_context_tokens" = $ocHardIntCtx
        }
    }
}
$settingsJson = $settingsObj | ConvertTo-Json -Depth 10
[System.IO.File]::WriteAllText($settingsPath, $settingsJson + "`n", [System.Text.UTF8Encoding]::new($false))

# Generate installed mcp_config.json with absolute paths pointing to hot-reload bootstrapper
$bootstrapPy = (Resolve-Path (Join-Path $TargetDir "mcp\mcp_bootstrap.py")).Path
$hookPy = (Resolve-Path (Join-Path $TargetDir "mcp\hook.py")).Path
$srcMcp = Get-Content -LiteralPath (Join-Path $SourceRoot "mcp_config.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$srcMcp.mcpServers.relay.command = $PythonExe
$srcMcp.mcpServers.relay.args = @($bootstrapPy)
if (-not $srcMcp.mcpServers.relay.env) {
    $srcMcp.mcpServers.relay | Add-Member -MemberType NoteProperty -Name "env" -Value @{}
}
$srcMcp.mcpServers.relay.env | Add-Member -MemberType NoteProperty -Name "RELAY_CASTOR_STATE_DIR" -Value $StateDir -Force
$mcpJson = $srcMcp | ConvertTo-Json -Depth 10
[System.IO.File]::WriteAllText((Join-Path $TargetDir "mcp_config.json"), $mcpJson + "`n", [System.Text.UTF8Encoding]::new($false))

# Generate installed hooks.json with exact python & hook path
$hooksObj = @{
    "codex-relay-castor-wakeup" = @{
        "PreInvocation" = @(
            @{
                "type"    = "command"
                "command" = "if exist `"$hookPy`" `"$PythonExe`" -X utf8 `"$hookPy`""
                "timeout" = 10
            }
        )
    }
}
$hooksJson = $hooksObj | ConvertTo-Json -Depth 10
[System.IO.File]::WriteAllText((Join-Path $TargetDir "hooks.json"), $hooksJson + "`n", [System.Text.UTF8Encoding]::new($false))

Write-Host ""
Write-Host "安装完成！独立插件已部署到：$TargetDir" -ForegroundColor Green
Write-Host "动态配置文件已写入：$settingsPath"
Write-Host "提示：本安装脚本未触碰 ~/.codex/config.toml 与 ~/.gemini/config/config.json。"
Write-Host "后续可随时调用 relay_settings 或编辑 settings.json 动态调整上下文上限与轮次阈值。"
