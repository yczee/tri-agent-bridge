[CmdletBinding()]
param([string]$StateDir,[string]$DshBridgeDir,[string]$AntigravityName,[string]$CodexName,[string]$DshName,
      [switch]$InstallAntigravityPlugin,[switch]$DryRun,[switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$profileDir = [Environment]::GetFolderPath('UserProfile')
if ($env:USERPROFILE) { $profileDir = $env:USERPROFILE }
function FullPath([string]$value) {
    if ($value -match '^~(?:[\\/]|$)') { $value = Join-Path $profileDir ($value.Substring(1).TrimStart('/','\')) }
    [IO.Path]::GetFullPath($value)
}
function FileDigest([string]$path) {
    $stream = [IO.File]::OpenRead($path)
    $hash = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($hash.ComputeHash($stream)).Replace('-','') }
    finally { $hash.Dispose(); $stream.Dispose() }
}
function ReadJson($path) { [IO.File]::ReadAllText($path) | ConvertFrom-Json }
function JsonText($obj) { (ConvertTo-Json -InputObject $obj -Depth 12) + [Environment]::NewLine }
function SaveText($path,[string]$content) {
    if ([IO.File]::Exists($path) -and [IO.File]::ReadAllText($path) -ceq $content) { return }
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path))
    $tmp = "$path.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        [System.IO.File]::WriteAllText($tmp,$content,[System.Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($path)) { [IO.File]::Replace($tmp,$path,[System.Management.Automation.Language.NullString]::Value) } else { [IO.File]::Move($tmp,$path) }
    } finally { if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) } }
}
function Choose($explicit,$environment,$configured) {
    if ($explicit) { return $explicit }
    if ($environment) { return $environment }
    return $configured
}
function YamlString([string]$value) { return "'" + $value.Replace("'","''") + "'" }

$configPath = FullPath (Choose $env:TRI_BRIDGE_CONFIG $null '~/.tri-agent-bridge/tri-bridge.json')
$configDir = [IO.Path]::GetDirectoryName($configPath)
$pluginDest = Join-Path $profileDir '.gemini\config\plugins\tri-chat-panel'
$manifestPath = Join-Path $configDir 'antigravity-install.json'
$managedFiles = @('plugin.json','sidecars\board\sidecar.json')
if ($Uninstall) {
    if (!(Test-Path -LiteralPath $manifestPath)) { Write-Output 'No managed panel installation.'; return }
    $manifest = ReadJson $manifestPath
    foreach ($leaf in $managedFiles) {
        $path = Join-Path $pluginDest $leaf
        if ([IO.File]::Exists($path) -and (FileDigest $path) -ne $manifest.$leaf) {
            throw "Locally modified panel file: $path"
        }
    }
    Write-Output "Remove installer-owned panel manifests under $pluginDest. Preserve configuration and message history."
    if (!$DryRun) {
        foreach ($leaf in $managedFiles) { [IO.File]::Delete((Join-Path $pluginDest $leaf)) }
        [IO.File]::Delete($manifestPath)
    }
    return
}
$example = Join-Path $root 'config\tri-bridge.example.json'
$config = if ([IO.File]::Exists($configPath)) { ReadJson $configPath } else { ReadJson $example }
$config.state_dir = FullPath (Choose $StateDir $env:TRI_BRIDGE_STATE_DIR $config.state_dir)
$config.dsh_bridge_dir = FullPath (Choose $DshBridgeDir $env:TRI_BRIDGE_DSH_DIR $config.dsh_bridge_dir)
$names = @{antigravity=$AntigravityName;codex=$CodexName;dsh=$DshName}
$aliases = @{antigravity='antigravity';agy='antigravity';codex='codex';dsh='dsh'}
foreach ($key in $names.Keys) {
    if ($names[$key]) { $config.members.$key = $names[$key] }
    $name = $config.members.$key
    if (!$name -or $name -ne $name.Trim() -or $name -match '[\x00-\x1f\[\],:\u2192]' -or
        ($aliases.ContainsKey($name) -and $aliases[$name] -ne $key)) { throw "Invalid member display name for $key" }
    $aliases[$name] = $key
}
$route = $config.dsh.route_path
if ($route -cnotmatch '^/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+$') { throw 'Invalid DSH route_path' }
$dsh = $config.dsh_bridge_dir
$stage = Join-Path $dsh 'dsh-tri-bridge'
$settingsFile = Join-Path $dsh 'bridge.config.json'
$policyPath = Join-Path $config.state_dir 'routing_policy.json'
Write-Output "Configuration: $configPath"
Write-Output "Routing policy: $policyPath"
Write-Output "DSH bundle: $stage"
if ($InstallAntigravityPlugin) { Write-Output "Panel: $pluginDest" }
if ($InstallAntigravityPlugin) {
    $old = if ([IO.File]::Exists($manifestPath)) { ReadJson $manifestPath }
    $hashes = [ordered]@{}
    foreach ($leaf in $managedFiles) {
        $dest = Join-Path $pluginDest $leaf
        if ([IO.File]::Exists($dest) -and (!$old -or (FileDigest $dest) -ne $old.$leaf)) {
            throw "Existing panel belongs to another installation or has local changes: $dest"
        }
    }
}
if ([IO.File]::Exists($settingsFile)) {
    $settings = ReadJson $settingsFile
} else {
    $random = [byte[]]::new(32)
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($random) } finally { $rng.Dispose() }
    $settings = [pscustomobject]@{token=[Convert]::ToBase64String($random); auditFile=(Join-Path $dsh 'bridge.log.jsonl')}
}
if ([string]::IsNullOrWhiteSpace($settings.token)) { throw "Missing DSH token in $settingsFile" }
if ($DryRun) { Write-Output 'Dry run complete. No files written.'; return }

SaveText $configPath (JsonText $config)
if (![IO.File]::Exists($policyPath)) {
    $rules = [ordered]@{}
    foreach ($key in @('antigravity','codex','dsh')) { $rules[$key]=@{muted=$false} }
    SaveText $policyPath (JsonText ([ordered]@{version=1;strict_wire_reserve=$true;default_auto_forward=$false;inbound=$rules;outbound=$rules}))
}
$updates = @{defaultTargetMode=$config.dsh.default_target_mode; autoBlankPolicy=$config.dsh.auto_blank_policy;
             autoMaxIdleHours=$config.dsh.auto_max_idle_hours; waitMs=$config.dsh.wait_ms}
foreach ($key in $updates.Keys) { $settings | Add-Member -Force -NotePropertyName $key -NotePropertyValue $updates[$key] }
SaveText $settingsFile (JsonText $settings)
$source = Join-Path $root 'plugins\dsh-bridge'
foreach ($leaf in @('index.js','client.js','auto-target.js','package.json','icon.svg','locale\en.json','locale\zh.json')) {
    SaveText (Join-Path $stage $leaf) ([IO.File]::ReadAllText((Join-Path $source $leaf)))
}
$patch = [IO.File]::ReadAllText((Join-Path $source 'cordis.patch.yml.template'))
$patch = $patch.Replace('{{ROUTE_PATH}}',(YamlString $route)).Replace('{{CONFIG_FILE}}',(YamlString $settingsFile)).Replace('{{URL_FILE}}',(YamlString (Join-Path $dsh 'bridge.url')))
SaveText (Join-Path $stage 'cordis.patch.yml') $patch
$panel = Join-Path $root 'plugins\antigravity-tri-chat-panel'
$spec = ReadJson (Join-Path $panel 'sidecars\board\sidecar.json.template')
$spec.args = @((Join-Path $root 'sidecar\main.mjs'),'--config',$configPath)
SaveText (Join-Path $configDir 'sidecar.json') (JsonText $spec)
if ($InstallAntigravityPlugin) {
    SaveText (Join-Path $pluginDest 'plugin.json') ([IO.File]::ReadAllText((Join-Path $panel 'plugin.json')))
    SaveText (Join-Path $pluginDest 'sidecars\board\sidecar.json') (JsonText $spec)
    foreach ($leaf in $managedFiles) { $hashes[$leaf] = (FileDigest (Join-Path $pluginDest $leaf)) }
    SaveText $manifestPath (JsonText $hashes)
}
Write-Output "Import and enable the local bundle in DSH: $stage"
Write-Output 'For the panel, run with -InstallAntigravityPlugin and enable Tri-agent messages in Antigravity.'
