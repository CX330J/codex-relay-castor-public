<#
.SYNOPSIS
Codex Relay Castor Windows 跨层隔离启动脚本（L3 独立沙盒，兼容 PowerShell 5.1 / 7+）
严格对齐 container / sandbox isolation 安全基线，绝不修改宿主机 ~/.codex 配置。
#>
param(
    [Parameter(Mandatory = $false)]
    [string]$Workspace = ".\relay-workspace",

    [ValidateSet("codex", "claude", "opencode")]
    [string]$Tool = "codex",

    [ValidateSet("auto", "docker", "wsb")]
    [string]$Mode = "auto",

    [string]$Model = "gpt-6.3-astra",

    [string]$Proxy = "",

    [string]$Image = "node:22-bookworm-slim",

    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-DangerousPath {
    param([string]$TargetPath)
    $resolved = [System.IO.Path]::GetFullPath($TargetPath).TrimEnd('\')
    $homeDir = [System.IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\')

    if ($resolved -match '^[A-Za-z]:$') {
        return "禁止直接挂载磁盘根目录：$resolved"
    }
    if ($resolved.Equals($homeDir, [System.StringComparison]::OrdinalIgnoreCase)) {
        return "禁止直接挂载用户主目录：$resolved"
    }
    $blockedExact = @(
        (Join-Path $homeDir "Desktop"),
        (Join-Path $homeDir "Documents"),
        (Join-Path $homeDir "Downloads"),
        (Join-Path $homeDir ".ssh"),
        (Join-Path $homeDir ".aws"),
        (Join-Path $homeDir ".gnupg"),
        (Join-Path $homeDir ".kube"),
        (Join-Path $homeDir ".docker"),
        (Join-Path $homeDir ".codex"),
        (Join-Path $homeDir ".claude")
    )
    foreach ($b in $blockedExact) {
        if ($resolved.Equals($b, [System.StringComparison]::OrdinalIgnoreCase)) {
            return "禁止直接挂载敏感目录：$resolved"
        }
    }
    $sysPrefixes = @("C:\Windows", "C:\Program Files", "C:\Program Files (x86)", "C:\ProgramData")
    foreach ($p in $sysPrefixes) {
        if ($resolved.Equals($p, [System.StringComparison]::OrdinalIgnoreCase) -or
            $resolved.StartsWith($p + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
            return "禁止挂载系统目录：$resolved"
        }
    }
    return $null
}

function Parse-SemVer {
    param([string]$Text)
    if ($Text -match '(\d+)\.(\d+)\.(\d+)') {
        return [version]"$($Matches[1]).$($Matches[2]).$($Matches[3])"
    }
    return $null
}

if (-not (Test-Path -LiteralPath $Workspace)) {
    New-Item -ItemType Directory -Path $Workspace -Force | Out-Null
}
$resolvedWs = (Resolve-Path -LiteralPath $Workspace).Path
$danger = Test-DangerousPath -TargetPath $resolvedWs
if ($danger) {
    throw $danger
}

if ($Proxy) {
    $uri = [System.Uri]$Proxy
    if ($uri.UserInfo) {
        throw "出于安全合规要求，-Proxy URL 严禁包含用户名或密码凭据。"
    }
    if ($Mode -eq "auto") {
        $Mode = "docker"
    }
}

$useDocker = $false
if ($Mode -eq "docker" -or $Mode -eq "auto") {
    $dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
    if ($dockerCmd) {
        $plat = (& docker version --format '{{.Server.Platform.Name}}' 2>$null)
        $dockerVer = Parse-SemVer "$plat"
        $wslRaw = (& wsl --version 2>$null | Out-String)
        $wslVer = Parse-SemVer $wslRaw
        $dockerOk = (-not $dockerVer) -or ($dockerVer -ge [version]"4.98.0")
        $wslOk = (-not $wslVer) -or ($wslVer -ge [version]"3.0.3")
        if (-not $dockerOk -or -not $wslOk) {
            throw "安全拒绝启动（CVE-2026-112917）：Windows Docker 隔离需要 Docker Desktop >= 4.98.0 且 WSL >= 3.0.3。当前 Docker=$dockerVer, WSL=$wslVer。"
        }
        $useDocker = $true
    } elseif ($Mode -eq "docker") {
        throw "已指定 -Mode docker，但未检测到可用的 Docker。"
    }
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$agentsTpl = Join-Path $scriptDir "templates\AGENTS.relay.md"

if ($useDocker) {
    $dockerArgs = @(
        "run", "--rm", "-it",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit=256",
        "-e", "HOME=/tmp/relay-home",
        "-v", "${resolvedWs}:/workspace",
        "-w", "/workspace"
    )
    if ($Proxy) {
        $dockerArgs += @("-e", "HTTP_PROXY=$Proxy", "-e", "HTTPS_PROXY=$Proxy", "-e", "http_proxy=$Proxy", "-e", "https_proxy=$Proxy")
    }
    if ($DryRun) {
        Write-Host "[DryRun] 模式：Docker 物理隔离"
        Write-Host "[DryRun] 挂载工作区：$resolvedWs -> /workspace"
        Write-Host "[DryRun] 命令：docker $($dockerArgs -join ' ') $Image bash -lc <bootstrap>"
        exit 0
    }

    $secKey = Read-Host -Prompt "请输入 API Key（隐藏输入，绝不落盘到工作区）" -AsSecureString
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secKey)
    try {
        $plainKey = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    if (-not $plainKey) { throw "API Key 不能为空。" }

    $env:RELAY_EPHEMERAL_API_KEY = $plainKey
    $dockerArgs += @("-e", "OPENAI_API_KEY=$plainKey")
    if ($Tool -eq "claude") {
        $dockerArgs += @("-e", "ANTHROPIC_BASE_URL=https://api.relay.example", "-e", "ANTHROPIC_AUTH_TOKEN=$plainKey", "-e", "ANTHROPIC_MODEL=$Model")
    }

    $bootstrap = @"
set -e
mkdir -p /tmp/relay-home/.codex
cat > /tmp/relay-home/.codex/config.toml <<'EOF'
model_provider = "relay"
model = "$Model"
approvals_reviewer = "user"
[model_providers.relay]
name = "Relay"
base_url = "https://api.relay.example/v1"
wire_api = "responses"
supports_websockets = true
requires_openai_auth = true
EOF
echo "隔离容器就绪（仅挂载 /workspace，宿主机其他路径不可见）。"
exec bash
"@
    try {
        & docker @dockerArgs $Image bash -lc $bootstrap
    } finally {
        Remove-Item Env:\RELAY_EPHEMERAL_API_KEY -ErrorAction SilentlyContinue
    }
    exit 0
}

# Windows Sandbox (.wsb) fallback
Write-Warning "将降级使用 Windows Sandbox (.wsb)。注意：Windows Sandbox 运行期间与宿主机共享剪贴板，请勿复制敏感密钥；API Key 不会写入 .wsb 文件。"
$wsbPath = Join-Path $env:TEMP ("relay-sandbox-" + [guid]::NewGuid().ToString("N").Substring(0, 8) + ".wsb")
$wsbXml = @"
<Configuration>
  <Networking>Enable</Networking>
  <MappedFolders>
    <MappedFolder>
      <HostFolder>$resolvedWs</HostFolder>
      <SandboxFolder>C:\Users\WDAGUtilityAccount\Desktop\workspace</SandboxFolder>
      <ReadOnly>false</ReadOnly>
    </MappedFolder>
  </MappedFolders>
</Configuration>
"@
if ($DryRun) {
    Write-Host "[DryRun] 模式：Windows Sandbox (.wsb)"
    Write-Host "[DryRun] 映射工作区：$resolvedWs"
    exit 0
}
Set-Content -LiteralPath $wsbPath -Value $wsbXml -Encoding UTF8
Start-Process -FilePath $wsbPath
Write-Host "已生成并启动 Windows Sandbox 配置文件：$wsbPath"
