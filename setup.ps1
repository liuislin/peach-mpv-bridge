$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1')

$root = $PSScriptRoot

# 1. Peach server origin
$defaultOrigin = 'http://192.168.1.100:8900'
$cfgPath = Join-Path $root 'config.json'
if (Test-Path $cfgPath) {
    try {
        $existing = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($existing.peach_origin) { $defaultOrigin = $existing.peach_origin }
    } catch {}
}
$originInput = Read-Host "Peach server URL [$defaultOrigin]"
$origin = if ([string]::IsNullOrWhiteSpace($originInput)) { $defaultOrigin } else { $originInput.Trim().TrimEnd('/') }

# 2. Detect mpv.net / mpv
$defaultPlayer = Join-Path $env:LOCALAPPDATA 'Programs\mpv.net\mpvnet.exe'
if (-not (Test-Path $defaultPlayer)) {
    $pf = Join-Path $env:ProgramFiles 'mpv.net\mpvnet.exe'
    if (Test-Path $pf) { $defaultPlayer = $pf }
    else {
        $cmd = Get-Command mpvnet, mpv -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { $defaultPlayer = $cmd.Source }
    }
}
$playerInput = Read-Host "Path to mpvnet.exe or mpv.exe [$defaultPlayer]"
$playerPath = if ([string]::IsNullOrWhiteSpace($playerInput)) { $defaultPlayer } else { $playerInput.Trim().Trim('"') }
if (-not (Test-Path $playerPath)) { throw "Player executable not found: $playerPath" }

# 3. Detect python / pythonw
$pyCmd = Get-Command pythonw, python -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $pyCmd) { throw 'Python 3 was not found in PATH. Please install Python 3 first.' }
$pyExe = $pyCmd.Source
$pywExe = Join-Path (Split-Path $pyExe -Parent) 'pythonw.exe'
if (-not (Test-Path $pywExe)) { $pywExe = $pyExe }
$pyConsole = Join-Path (Split-Path $pyExe -Parent) 'python.exe'
if (-not (Test-Path $pyConsole)) { $pyConsole = $pyExe }

# 4. Save config.json
$cfgObj = [ordered]@{
    peach_origin = $origin
    player_path  = $playerPath
}
[IO.File]::WriteAllText($cfgPath, ($cfgObj | ConvertTo-Json -Depth 3), [Text.UTF8Encoding]::new($false))

# 5. Save DPAPI-encrypted Peach API token
Write-Host ''
Write-Host 'On your Peach server, run: docker exec peach peach token'
Write-Host 'Paste the API token below (encrypted locally with Windows DPAPI):'
$secret = Read-Host 'Peach API token (hidden)' -AsSecureString
if ($secret.Length -eq 0) { throw 'Token cannot be empty.' }
$tokenPath = Join-Path $root 'token.dpapi'
$oldToken = if ([IO.File]::Exists($tokenPath)) { [IO.File]::ReadAllText($tokenPath) } else { $null }
[IO.File]::WriteAllText($tokenPath, ($secret | ConvertFrom-SecureString), [Text.Encoding]::ASCII)

# 6. Verify authentication
& $pyConsole (Join-Path $root 'tracking.py')
if ($LASTEXITCODE -ne 0) {
    if ($null -ne $oldToken) { [IO.File]::WriteAllText($tokenPath, $oldToken) }
    else { [IO.File]::Delete($tokenPath) }
    throw 'Peach API authentication check failed. Previous token restored.'
}

# 7. Backup existing HKCU potplayer:// handler and register launcher.py
$regBase = 'HKCU:\Software\Classes\potplayer'
$regCmd  = Join-Path $regBase 'shell\open\command'
$backupPath = Join-Path $root 'backup.json'
if (-not (Test-Path $backupPath)) {
    $prev = $null
    if (Test-Path $regCmd) {
        $prev = (Get-ItemProperty -Path $regCmd -Name '(default)' -ErrorAction SilentlyContinue).'(default)'
    }
    [IO.File]::WriteAllText($backupPath, (@{ previous_command = $prev } | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
}

New-Item -Path $regCmd -Force | Out-Null
Set-ItemProperty -Path $regBase -Name '(default)' -Value 'URL:Peach MPV Bridge Protocol'
Set-ItemProperty -Path $regBase -Name 'URL Protocol' -Value ''
$launcherPath = Join-Path $root 'launcher.py'
$handler = "`"$pywExe`" `"$launcherPath`" `"%1`""
Set-ItemProperty -Path $regCmd -Name '(default)' -Value $handler

Write-Host ''
Write-Host 'Setup complete!'
Write-Host 'Next step: install peach-mpv-sync.user.js into Tampermonkey (Firefox / Chrome) and refresh Peach.'
