[CmdletBinding()]
param(
    [ValidateSet('doctor','mute','unmute','switch-codex','demo','prompts','setup')][string]$Action,
    [string]$Member, [ValidateSet('both','inbound','outbound')][string]$Direction='both',
    [switch]$NonInteractive, [switch]$NoOpen
)
$automatic = [bool]($NonInteractive -or $Action)
$requestedNonInteractive = [bool]$NonInteractive
. (Join-Path $PSScriptRoot 'setup.ps1')
$ErrorActionPreference = 'Stop'
$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$root = Split-Path -Parent $PSScriptRoot
$manager = Join-Path $root 'bridge\cli_manage.py'
function Invoke-MenuAction($Choice) {
    switch ($Choice) {
        'demo' {
            $demoArgs = @((Join-Path $root 'sidecar\main.mjs'),'--demo')
            if ($NoOpen) { $demoArgs += '--no-open' }
            & (Find-BridgeNode) @demoArgs | Out-Host
            return $LASTEXITCODE
        }
        'setup' {
            & (Join-Path $PSScriptRoot 'setup.ps1') -NonInteractive:$requestedNonInteractive | Out-Host
            return $LASTEXITCODE
        }
        'switch-codex' {
            & (Join-Path $PSScriptRoot 'switch-codex-window.ps1') | Out-Host
            return $LASTEXITCODE
        }
        'prompts' {
            $dir = Join-Path (Split-Path -Parent (Get-BridgeConfigPath)) 'prompts'
            if (![IO.Directory]::Exists($dir)) { throw '提示词尚未生成，请先运行 setup.cmd。' }
            Write-Host $dir
            if (!$NoOpen) { Invoke-Item -LiteralPath $dir }
            return 0
        }
        default {
            $cliArgs = @('-B',$manager,$Choice)
            if ($Choice -in @('mute','unmute')) {
                $selected = $Member
                if (!$selected -and !$automatic) {
                    & (Find-BridgePython) -B $manager policy | Out-Host
                    $selected = Read-Host '输入成员英文标识或显示名称'
                }
                if (!$selected) { throw '请用 -Member 指定成员英文标识或显示名称。' }
                $cliArgs += @('--member',$selected,'--direction',$Direction)
            }
            & (Find-BridgePython) @cliArgs | Out-Host
            return $LASTEXITCODE
        }
    }
}
$code = 0
try {
    if ($Action) { $code = Invoke-MenuAction $Action }
    elseif ($automatic) { $code = Invoke-MenuAction 'doctor' }
    else {
        do {
            Write-Host 'DSH、Antigravity、Codex Desktop三代理桥 · 日常控制'
            Write-Host "1  三端体检`n2  静音 / 解除静音`n3  从剪贴板切换 Codex 窗口`n4  打开面板演示`n5  打开提示词目录`n6  重新运行安装向导`n0  退出"
            $selection = Read-Host '请选择'
            if ([string]::IsNullOrWhiteSpace($selection) -or $selection -eq '0') { break }
            $choice = switch ($selection) {
                '1' { 'doctor' }
                '2' { if (Read-Choice '将成员静音？选择 N 可解除静音' $true) { 'mute' } else { 'unmute' } }
                '3' { 'switch-codex' }
                '4' { 'demo' }
                '5' { 'prompts' }
                '6' { 'setup' }
            }
            if ($choice) {
                try { $result = Invoke-MenuAction $choice; if ($result -ne 0) { Write-Host "操作返回 $result。" } }
                catch { Write-Host $_.Exception.Message }
            }
        } while ($true)
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    $code = 1
}
exit $code
