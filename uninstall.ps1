$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$regBase = 'HKCU:\Software\Classes\potplayer'
$regCmd  = Join-Path $regBase 'shell\open\command'
$backupPath = Join-Path $root 'backup.json'

if (Test-Path $backupPath) {
    $data = Get-Content $backupPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($data.previous_command) {
        New-Item -Path $regCmd -Force | Out-Null
        Set-ItemProperty -Path $regCmd -Name '(default)' -Value $data.previous_command
        Write-Host "Restored previous potplayer:// handler: $($data.previous_command)"
    } else {
        Remove-Item -Path $regBase -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host 'Removed user-level potplayer:// protocol handler.'
    }
} else {
    Remove-Item -Path $regBase -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host 'Removed user-level potplayer:// protocol handler.'
}
