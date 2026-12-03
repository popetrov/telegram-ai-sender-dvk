$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONUTF8 = '1'
$env:PYTHONUNBUFFERED = '1'
$adapter = Get-NetIPAddress -InterfaceAlias 'Ethernet' -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notlike '169.254.*' } |
    Select-Object -First 1
if ($adapter) { $env:DVK_BITRIX_LOCAL_ADDRESS = $adapter.IPAddress }
$log = Join-Path $PSScriptRoot 'data\windows-center.log'
$python = Join-Path $PSScriptRoot 'runtime-python311\python.exe'
$entry = Join-Path $PSScriptRoot 'access_server.py'
try {
    . (Join-Path $PSScriptRoot 'Enter-DVKLifetimeJob.ps1')
    Add-Content -LiteralPath $log -Encoding Unicode -Value 'Center lifetime job attached.'
} catch {
    Add-Content -LiteralPath $log -Encoding Unicode -Value ('Center lifetime job unavailable (' + $_.Exception.GetType().Name + ').')
}
Add-Content -LiteralPath $log -Encoding Unicode -Value ("[{0:yyyy-MM-dd HH:mm:ss zzz}] Starting center" -f (Get-Date))
$ErrorActionPreference = 'Continue'
& $python -X utf8 -u $entry 2>&1 | Out-File -LiteralPath $log -Encoding Unicode -Append -Width 4096
Add-Content -LiteralPath $log -Encoding Unicode -Value ("[{0:yyyy-MM-dd HH:mm:ss zzz}] Center exited ({1})" -f (Get-Date), $LASTEXITCODE)
exit 1
