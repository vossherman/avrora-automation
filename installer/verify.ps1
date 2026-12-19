# Run in Windows PowerShell 5.1. No installation into the user's profile.
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$base = Join-Path $root ('build\check ' + [guid]::NewGuid().ToString('N').Substring(0,8))
$desktop = Join-Path $base 'Desktop'
$apps = Join-Path $base 'Programs'
New-Item -ItemType Directory -Path $desktop | Out-Null
$assembly = [Reflection.Assembly]::LoadFile((Join-Path $root 'dist\setup.exe'))
$installer = $assembly.GetType('Setup')
$app = $installer::Install($apps, $desktop)
if ($installer::Install($apps, $desktop) -ne $app) { throw 'Duplicate installation' }
$links = @(Get-ChildItem -LiteralPath $desktop -Filter '*.lnk')
if ($links.Count -ne 1) { throw 'Expected one desktop shortcut' }
$shell = New-Object -ComObject Shell.Application
$link = $shell.Namespace($desktop).ParseName($links[0].Name).GetLink
if ($link.Path -ne (Join-Path $app 'runtime\pythonw.exe') -or
    $link.Arguments -ne ('-B "' + (Join-Path $app 'launch.pyw') + '"') -or
    $link.WorkingDirectory -ne $app) { throw 'Shortcut does not start the installed application' }
$icon = Join-Path $app 'assistant.ico'
$original = Join-Path $app 'runtime\Lib\site-packages\customtkinter\assets\icons\CustomTkinter_icon_Windows.ico'
if ((Get-FileHash -LiteralPath $icon).Hash -ne (Get-FileHash -LiteralPath $original).Hash) {
    throw 'The installed shortcut icon differs from the window icon'
}
Write-Output "Shortcut OK: $app"
$other = Join-Path $base 'Other'
New-Item -ItemType Directory -Path $other | Out-Null
$foreign = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $other 'test.lnk'))
$foreign.TargetPath = Join-Path $env:SystemRoot 'explorer.exe'
$foreign.Save()
Copy-Item -LiteralPath (Join-Path $other 'test.lnk') -Destination (Join-Path $other $links[0].Name)
$refused = $false
try { $installer::Install($apps, $other) | Out-Null }
catch { $refused = $true }
if (-not $refused -or $shell.Namespace($other).ParseName($links[0].Name).GetLink.Path -ne $foreign.TargetPath) {
    throw 'Unexpected replacement of a different desktop shortcut'
}
& (Join-Path $app 'runtime\python.exe') -B (Join-Path $PSScriptRoot 'verify.py')
if ($LASTEXITCODE -ne 0) { throw 'Runtime verification failed' }
& (Join-Path $app 'runtime\python.exe') -B (Join-Path $app 'tools\check.py') validate (Join-Path $app 'fixtures\full-coverage.json') | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'CLI verification failed' }
Write-Output 'All installer checks passed.'
