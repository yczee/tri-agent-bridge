$ErrorActionPreference = 'Stop'
$entry = Join-Path $PSScriptRoot '..\bridge\send_from_antigravity.py'
$probe = 'import sys; sys.exit(0 if sys.version_info >= (3,10) and sys.prefix == sys.base_prefix else 1)'
function Invoke-IfSupported([string]$exe, [string[]]$prefix) {
    if ($exe -like '*\Microsoft\WindowsApps\python*.exe') { return }
    $bin = [IO.Path]::GetDirectoryName($exe)
    $parent = [IO.Path]::GetDirectoryName($bin)
    if ($parent -and [IO.File]::Exists((Join-Path $parent 'pyvenv.cfg'))) { return }
    try {
        & $exe @prefix -I -B -c $probe 2>$null
        if ($LASTEXITCODE -ne 0) { return }
    } catch { return }
    & $exe @prefix -B $entry codex-target --from-clipboard
    exit $LASTEXITCODE
}
foreach ($name in @('py.exe','python.exe')) {
    $prefix = if ($name -eq 'py.exe') { @('-3') }
    foreach ($exe in @(Get-Command $name -CommandType Application -All -ErrorAction SilentlyContinue)) {
        Invoke-IfSupported $exe.Source $prefix
    }
}
if ($env:LOCALAPPDATA) {
    $base = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    foreach ($dir in @(Get-ChildItem -LiteralPath $base -Directory -Filter 'Python*' -ErrorAction SilentlyContinue | Sort-Object Name -Descending)) {
        $exe = Join-Path $dir.FullName 'python.exe'
        if ([IO.File]::Exists($exe)) { Invoke-IfSupported $exe @() }
    }
}
[Console]::Error.WriteLine('Install system Python 3.10+ or add its directory to PATH. Then run this shortcut again.')
exit 1
