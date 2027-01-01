# Save the long-lived Claude token for MarketMind's unattended runs (docs/LLM_PROVIDER.md).
#   1. claude setup-token        (authorize in the browser, copy the token)
#   2. powershell -ExecutionPolicy Bypass -File marketmind\scripts\set_claude_token.ps1
#   Remove it again: add -Clear
# The input is hidden, the token is tested first and saved only when the test passes.
param([switch]$Clear)
$name = "MARKETMIND_CLAUDE_OAUTH_TOKEN"

if ($Clear) {
    [Environment]::SetEnvironmentVariable($name, $null, "User")
    Write-Output "Token removed; MarketMind uses the normal Claude login again."
    exit 0
}

$secure = Read-Host "Paste the token from 'claude setup-token'" -AsSecureString
$token = (New-Object System.Net.NetworkCredential("", $secure)).Password -replace '\s', ''
if ($token -notmatch '^sk-ant-oat') {
    Write-Output "That does not look like a setup-token value (sk-ant-oat...). Nothing saved."
    exit 1
}

$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Item "env:$name" $token
Push-Location $root
$probe = python -c "import asyncio; from marketmind.gateway import claude_cli; r = asyncio.run(claude_cli.call('Reply with the single word OK.', 'Say OK.', 'flash')); print('PROBE_OK' if r.get('content') else 'PROBE_FAIL ' + str(r.get('error')))" 2>&1 | Out-String
Pop-Location
if ($probe -notmatch 'PROBE_OK') {
    Write-Output "Test call failed, nothing saved. $($probe.Trim().Replace($token, '***'))"
    exit 1
}
[Environment]::SetEnvironmentVariable($name, $token, "User")
Write-Output "Test call OK. Token saved; the next scheduled run uses it."
