[CmdletBinding()]
param(
    [switch]$NonInteractive, [string]$StateDir, [string]$DshBridgeDir,
    [string]$AntigravityName, [string]$CodexName, [string]$DshName,
    [switch]$InstallAntigravityPlugin, [switch]$NoInstallAntigravityPlugin,
    [switch]$AutoMuteMissing, [switch]$DryRun, [switch]$Uninstall, [switch]$SkipDoctor
)

function Get-BridgeConfigPath {
    if ($env:TRI_BRIDGE_CONFIG) {
        return Get-BridgeFullPath $env:TRI_BRIDGE_CONFIG
    }
    return Join-Path $env:USERPROFILE '.tri-agent-bridge\tri-bridge.json'
}
function Get-BridgeFullPath([string]$Value) {
    if ($Value -match '^~([\\/]|$)') {
        $Value = Join-Path $env:USERPROFILE $Value.Substring(1).TrimStart('/','\')
    }
    if ($configFile -and ![IO.Path]::IsPathRooted($Value)) { $Value = Join-Path (Split-Path -Parent $configFile) $Value }
    return [IO.Path]::GetFullPath($Value)
}
function Find-BridgePython {
    $candidates = @(
        (Get-Command py.exe,python.exe -All -CommandType Application -ErrorAction SilentlyContinue).Source
        if ($env:LOCALAPPDATA) {
            $base = Join-Path $env:LOCALAPPDATA 'Programs\Python'
            Get-ChildItem -LiteralPath $base -Directory -Filter 'Python*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName 'python.exe' }
        }
    )
    foreach ($exe in $candidates) {
        if (!$exe -or $exe -like '*\Microsoft\WindowsApps\python*.exe' -or ![IO.File]::Exists($exe)) { continue }
        $parent = [IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($exe))
        if ($parent -and [IO.File]::Exists((Join-Path $parent 'pyvenv.cfg'))) { continue }
        $prefix = @()
        if ([IO.Path]::GetFileName($exe) -eq 'py.exe') { $prefix = @('-3') }
        try {
            $probe = & $exe @prefix -I -X utf8 -B -c 'import sys; print(sys.executable) if sys.version_info >= (3,10) and sys.prefix == sys.base_prefix else sys.exit(1)' 2>$null
            if ($LASTEXITCODE -eq 0 -and $probe -and [IO.File]::Exists([string]$probe)) { return [string]$probe }
        } catch { continue }
    }
    throw '需要系统 Python 3.10 或更新版本。请从 https://www.python.org/downloads/windows/ 安装，重新打开向导。'
}
function Find-BridgeNode {
    foreach ($cmd in @(Get-Command node.exe -All -CommandType Application -ErrorAction SilentlyContinue)) {
        try {
            $version = & $cmd.Source --version 2>$null
            if ($LASTEXITCODE -eq 0 -and $version -match '^v(\d+)\.' -and [int]$Matches[1] -ge 18) { return $cmd.Source }
        } catch { continue }
    }
    throw '需要 Node.js 18 或更新版本。请从 https://nodejs.org/ 安装，重新打开向导。'
}
function Read-Default([string]$Label,[string]$Default) {
    $value = Read-Host "$Label [$Default]"
    if ([string]::IsNullOrWhiteSpace($value)) { return $Default }
    return $value.Trim()
}
function Read-Choice([string]$Label,[bool]$Default) {
    $hint = if ($Default) { 'Y/n' } else { 'y/N' }
    while ($true) {
        $reply = Read-Host "$Label [$hint]"
        if ([string]::IsNullOrWhiteSpace($reply)) { return $Default }
        if ($reply -match '^(y|yes|是)$') { return $true }
        if ($reply -match '^(n|no|否)$') { return $false }
        Write-Host '请输入 Y 或 N。'
    }
}
function Wait-BridgeWindow {
    if ($env:TRI_WIZARD_PAUSE -eq '1' -and ![Console]::IsInputRedirected) {
        Write-Host '按任意键关闭。'
        [void][Console]::ReadKey($true)
    }
}

# The management menu imports these helpers without running the installer.
if ($MyInvocation.InvocationName -eq '.') { return }
$ErrorActionPreference = 'Stop'
$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$root = Split-Path -Parent $PSScriptRoot
$manager = Join-Path $root 'bridge\cli_manage.py'
$code = 0
try {
    if ($InstallAntigravityPlugin -and $NoInstallAntigravityPlugin) { throw '安装面板和跳过面板只能选其一。' }
    if ($Uninstall) {
        & (Join-Path $PSScriptRoot 'install.ps1') -Uninstall -DryRun:$DryRun
    } else {
        Write-Host 'DSH、Antigravity、Codex Desktop三代理桥 · 安装向导'
        $python = Find-BridgePython
        $node = Find-BridgeNode
        Write-Host "Python  $python"
        Write-Host "Node    $node"
        $configFile = Get-BridgeConfigPath
        $source = if ([IO.File]::Exists($configFile)) { $configFile } else { Join-Path $root 'config\tri-bridge.example.json' }
        $config = [IO.File]::ReadAllText($source) | ConvertFrom-Json
        $agyDir = if ($env:ANTIGRAVITY_APP_DATA_DIR) { $env:ANTIGRAVITY_APP_DATA_DIR } else { $config.antigravity_app_data }
        $agyExe = if ($env:ANTIGRAVITY_AGENTAPI_EXE) { $env:ANTIGRAVITY_AGENTAPI_EXE } else { $config.antigravity_agentapi_exe }
        if (!$agyExe) { $agyExe = Join-Path $env:LOCALAPPDATA 'Programs\antigravity\resources\bin\language_server.exe' }
        $codexDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { $config.codex_home }
        $present = [ordered]@{
            antigravity = ([IO.Directory]::Exists((Get-BridgeFullPath $agyDir)) -or [IO.File]::Exists((Get-BridgeFullPath $agyExe)))
            codex = ([IO.Directory]::Exists((Get-BridgeFullPath $codexDir)) -or [bool](Get-Command codex.exe -CommandType Application -ErrorAction SilentlyContinue))
            dsh = [IO.Directory]::Exists((Join-Path $env:USERPROFILE '.dsh'))
        }
        if (!$StateDir) { $StateDir = if ($env:TRI_BRIDGE_STATE_DIR) { $env:TRI_BRIDGE_STATE_DIR } else { $config.state_dir } }
        if (!$DshBridgeDir) { $DshBridgeDir = if ($env:TRI_BRIDGE_DSH_DIR) { $env:TRI_BRIDGE_DSH_DIR } else { $config.dsh_bridge_dir } }
        $names = [ordered]@{antigravity=$AntigravityName; codex=$CodexName; dsh=$DshName}
        $mute = @()
        foreach ($key in $present.Keys) {
            if (!$names[$key]) { $names[$key] = $config.members.$key }
            $found = if ($present[$key]) { '已探测到' } else { '未探测到' }
            Write-Host "$($names[$key])  $found"
            if (!$present[$key] -and ($AutoMuteMissing -or (!$NonInteractive -and (Read-Choice "将未探测到的 $($names[$key]) 暂时静音？" $true)))) { $mute += $key }
        }
        $panel = [bool]$InstallAntigravityPlugin
        if (!$NonInteractive) {
            $StateDir = Read-Default '消息状态目录' $StateDir
            $DshBridgeDir = Read-Default 'DSH 插件目录' $DshBridgeDir
            foreach ($key in $present.Keys) { $names[$key] = Read-Default "$key 显示名称" $names[$key] }
            if (!$InstallAntigravityPlugin -and !$NoInstallAntigravityPlugin) {
                $panel = Read-Choice '安装 Antigravity 只读面板清单？' $present.antigravity
            }
        }
        $options = @{StateDir=$StateDir; DshBridgeDir=$DshBridgeDir; AntigravityName=$names.antigravity; CodexName=$names.codex
            DshName=$names.dsh; InstallAntigravityPlugin=$panel; DryRun=$DryRun}
        & (Join-Path $PSScriptRoot 'install.ps1') @options
        $promptDir = Join-Path (Split-Path -Parent $configFile) 'prompts'
        if ($DryRun) {
            $muteText = if ($mute.Count) { $mute -join ', ' } else { '无' }
            Write-Host "演练完成。拟静音：$muteText；提示词目录：$promptDir"
        } else {
            $cli = @('-B',$manager,'--config',$configFile,'--state-dir',(Get-BridgeFullPath $StateDir),'--dsh-bridge-dir',(Get-BridgeFullPath $DshBridgeDir))
            foreach ($key in $mute) {
                & $python @cli mute --member $key
                if ($LASTEXITCODE -ne 0) { throw "静音 $key 失败，请检查策略文件后重试。" }
            }
            & $python @cli prompts --out-dir $promptDir
            if ($LASTEXITCODE -ne 0) { throw '提示词生成失败，请检查目录权限后重试。' }
            Write-Host '仅剩最后一步'
            if ($panel) { Write-Host '在 Antigravity 的 Customizations / Plugins 中启用 tri-chat-panel。' }
            $policyJson = & $python @cli policy --json
            if ($LASTEXITCODE -ne 0) { throw '静音策略读取失败，请核对状态目录。' }
            $dsh = ($policyJson | ConvertFrom-Json).members.dsh
            if (!($dsh.inbound -and $dsh.outbound)) {
                $bundle = Join-Path (Get-BridgeFullPath $DshBridgeDir) 'dsh-tri-bridge'
                Write-Host "在 DSH 中导入本地插件包：$bundle"
                if (!$NonInteractive -and (Read-Choice '复制插件目录路径到剪贴板？' $false)) { Set-Clipboard -Value $bundle }
            }
            Write-Host "按需将 $promptDir 中对应的提示词复制进各端的 AGENTS.md。"
            if (!$SkipDoctor) {
                & $python @cli doctor
                if ($LASTEXITCODE -ne 0) { Write-Host '安装已完成。按体检提示启用客户端后，可用 manage.cmd 再次体检。' }
            }
        }
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    $code = 1
} finally {
    if (!$NonInteractive) { Wait-BridgeWindow }
}
exit $code
