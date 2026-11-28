[CmdletBinding()]
param([string]$StateDir,[string]$DshBridgeDir,[string]$AntigravityName,[string]$CodexName,[string]$DshName,
      [switch]$InstallAntigravityPlugin,[switch]$DryRun,[switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$profileDir = [Environment]::GetFolderPath('UserProfile')
if ($env:USERPROFILE) { $profileDir = $env:USERPROFILE }
function FullPath([string]$value) {
    if ($value -match '^~(?:[\\/]|$)') { $value = Join-Path $profileDir ($value.Substring(1).TrimStart('/','\')) }
    if ($configDir -and ![IO.Path]::IsPathRooted($value)) { $value = Join-Path $configDir $value }
    [IO.Path]::GetFullPath($value)
}
function TextDigest([string]$text) {
    $hash = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($text))).Replace('-','') }
    finally { $hash.Dispose() }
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
    if ([IO.File]::Exists($path) -and (FileDigest $path) -eq (TextDigest $content)) { return }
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

function AcquireDestination([string]$directory) {
    if ($DryRun) { return }
    $full = [IO.Path]::GetFullPath($directory).ToUpperInvariant()
    $mutex = [Threading.Mutex]::new($false, ('Local\tri-bridge-install-' + (TextDigest $full)))
    try {
        try { $acquired = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $acquired = $true }
        if (!$acquired) { throw "Another installer is using $directory. Retry after it finishes." }
        $destinationLocks.Add($mutex)
    } catch { $mutex.Dispose(); throw }
}
$configPath = FullPath (Choose $env:TRI_BRIDGE_CONFIG $null '~/.tri-agent-bridge/tri-bridge.json')
$configDir = [IO.Path]::GetDirectoryName($configPath)
$pluginDest = Join-Path $profileDir '.gemini\config\plugins\tri-chat-panel'
$manifestPath = Join-Path $configDir 'antigravity-install.json'
$managedFiles = @('plugin.json','sidecars\board\sidecar.json')
$journalPath = Join-Path $configDir 'plugin-upgrade.json'
$installLock = $null
$destinationLocks = [Collections.Generic.List[Threading.Mutex]]::new()
try {
if (!$DryRun -and (!$Uninstall -or [IO.Directory]::Exists($configDir))) {
    [void][IO.Directory]::CreateDirectory($configDir)
    $installLock = [IO.FileStream]::new((Join-Path $configDir 'install.lock'),[IO.FileMode]::OpenOrCreate,
        [IO.FileAccess]::ReadWrite,[IO.FileShare]::None,4096,[IO.FileOptions]::DeleteOnClose)
}
if ($InstallAntigravityPlugin -or $Uninstall) { AcquireDestination $pluginDest }
if ($Uninstall) {
    if ([IO.File]::Exists($journalPath)) { throw 'Finish the interrupted install using its original options before uninstalling.' }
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
AcquireDestination $stage
$settingsFile = Join-Path $dsh 'bridge.config.json'
$policyPath = Join-Path $config.state_dir 'routing_policy.json'
Write-Output "Configuration: $configPath"
Write-Output "Routing policy: $policyPath"
Write-Output "DSH bundle: $stage"
if ($InstallAntigravityPlugin) { Write-Output "Panel: $pluginDest" }
function VerifyPlan($items) {
    $seen = @{}
    foreach ($item in $items) {
        if (!$targets.Contains($item.key) -or $seen.ContainsKey($item.key) -or (TextDigest $item.content) -ne $item.next) {
            throw 'Invalid staged plugin transaction; preserve the journal and review the installation.'
        }
        $seen[$item.key] = $true
        $dest = $targets[$item.key]
        $actual = if ([IO.File]::Exists($dest)) { FileDigest $dest }
        if ($actual -ne $item.old -and $actual -ne $item.next) { throw "Locally modified plugin file: $dest" }
    }
}
function FinishPlan($items) {
    VerifyPlan $items
    if ($DryRun) { return }
    foreach ($item in $items) {
        VerifyPlan @($item)
        SaveText $targets[$item.key] $item.content
        if ((FileDigest $targets[$item.key]) -ne $item.next) { throw 'Plugin content digest mismatch.' }
    }
    [IO.File]::Delete($journalPath)
}
$source = Join-Path $root 'plugins\dsh-bridge'
$panel = Join-Path $root 'plugins\antigravity-tri-chat-panel'
$spec = ReadJson (Join-Path $panel 'sidecars\board\sidecar.json.template')
$spec.args = @((Join-Path $root 'sidecar\main.mjs'),'--host-config',$configPath)
$contents = [ordered]@{}
$targets = [ordered]@{}
$owners = @{}
$dshManifest = Join-Path $dsh 'dsh-install.json'
foreach ($group in @('dsh','panel')) {
    if ($group -eq 'panel' -and !$InstallAntigravityPlugin) { continue }
    if ($group -eq 'dsh') {
        $leaves = @('index.js','client.js','auto-target.js','package.json','icon.svg','locale\en.json','locale\zh.json','cordis.patch.yml')
        $manifest = $dshManifest
        $destRoot = $stage
    } else {
        $leaves = $managedFiles
        $manifest = $manifestPath
        $destRoot = $pluginDest
    }
    $ownership = if ([IO.File]::Exists($manifest)) { ReadJson $manifest }
    $nextHashes = [ordered]@{}
    foreach ($leaf in $leaves) {
        $key = "$group/$leaf"
        $targets[$key] = Join-Path $destRoot $leaf
        if ($group -eq 'panel') {
            $content = if ($leaf -eq 'plugin.json') { [IO.File]::ReadAllText((Join-Path $panel $leaf)) } else { JsonText $spec }
        } elseif ($leaf -eq 'cordis.patch.yml') {
            $template = [IO.File]::ReadAllText((Join-Path $source 'cordis.patch.yml.template'))
            $content = $template.Replace('{{ROUTE_PATH}}',(YamlString $route)).Replace('{{CONFIG_FILE}}',(YamlString $settingsFile)).Replace('{{URL_FILE}}',(YamlString (Join-Path $dsh 'bridge.url')))
        } else { $content = [IO.File]::ReadAllText((Join-Path $source $leaf)) }
        $contents[$key] = $content
        $nextHashes[$leaf] = TextDigest $content
        if ($ownership) { $owners[$key] = $ownership.$leaf }
    }
    $key = "$group/@ownership"
    $targets[$key] = $manifest
    $contents[$key] = JsonText $nextHashes
    if ([IO.File]::Exists($manifest)) { $owners[$key] = FileDigest $manifest }
}
if ([IO.File]::Exists($journalPath)) {
    $prior = ReadJson $journalPath
    if ($prior.dsh -ne $dsh -or $prior.panel -ne [bool]$InstallAntigravityPlugin -or
        @($prior.items).Count -ne $targets.Count) { throw 'Resume the previous plugin install with the same directories and panel option.' }
    FinishPlan $prior.items
    if (!$DryRun) { foreach ($item in $prior.items) { $owners[$item.key] = $item.next } }
}
$plan = foreach ($key in $contents.Keys) {
    $next = TextDigest $contents[$key]
    $old = if ([IO.File]::Exists($targets[$key])) { FileDigest $targets[$key] }
    if ($old -and $old -ne $owners[$key]) {
        throw "Existing plugin has unmanaged or modified files: $($targets[$key]). Preserve the existing bundle and choose an empty destination."
    }
    [pscustomobject]@{key=$key;old=$old;next=$next;content=$contents[$key]}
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
SaveText (Join-Path $configDir 'sidecar.json') (JsonText $spec)
SaveText $journalPath (JsonText ([ordered]@{dsh=$dsh;panel=[bool]$InstallAntigravityPlugin;items=@($plan)}))
FinishPlan $plan
Write-Output "Import and enable the local bundle in DSH: $stage"
Write-Output 'For the panel, run with -InstallAntigravityPlugin and enable tri-chat-panel in Antigravity.'
} finally {
    foreach ($mutex in $destinationLocks) {
        try { $mutex.ReleaseMutex() } finally { $mutex.Dispose() }
    }
    if ($installLock) { $installLock.Dispose() }
}
