<#
.SYNOPSIS
  Send an HMAC-signed Meta WhatsApp webhook replay and inspect latest SQLite rows.
.DESCRIPTION
  Windows PowerShell 5.1-compatible local smoke harness (v2).
  Reads META_APP_SECRET from .env without printing it, signs the exact UTF-8 raw
  payload bytes with HMAC-SHA256, posts via curl.exe --data-binary "@file", waits
  briefly, and prints recent tenant health, webhook_events, outbox_events, and
  messages rows (never printing tokens or secrets).
#>
[CmdletBinding()]
param(
    [string]$TargetUrl = "https://ziva-dev.kushlav.tech/webhook",
    [string]$PhoneNumberId = "1541592675705139",
    [string]$FromWaId = "919999999999",
    [string]$MessageText = "hi",
    [int]$WaitSeconds = 3,
    [string]$DbPath = "ziva_dev.db",
    [string]$EnvFile = ".env",
    [int]$Limit = 5,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Get-EnvValueFromFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Key
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Env file not found: $Path"
    }
    foreach ($line in Get-Content -LiteralPath $Path) {
        $trimmed = $line.Trim()
        if ($trimmed -eq "" -or $trimmed.StartsWith("#")) {
            continue
        }
        if ($trimmed -match ("^" + [regex]::Escape($Key) + "=(.*)$")) {
            $val = $Matches[1].Trim()
            if (
                ($val.StartsWith('"') -and $val.EndsWith('"') -and $val.Length -ge 2) -or
                ($val.StartsWith("'") -and $val.EndsWith("'") -and $val.Length -ge 2)
            ) {
                $val = $val.Substring(1, $val.Length - 2)
            }
            return $val
        }
    }
    return ""
}

$secret = Get-EnvValueFromFile -Path $EnvFile -Key "META_APP_SECRET"
if ([string]::IsNullOrWhiteSpace($secret)) {
    throw "META_APP_SECRET is missing or empty in $EnvFile"
}

$nowUnix = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
$nowMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
$waMessageId = "wamid.SMOKE.$nowMs"

$payloadObj = @{
    object = "whatsapp_business_account"
    entry  = @(
        @{
            id      = "WABA_SMOKE"
            changes = @(
                @{
                    field = "messages"
                    value = @{
                        messaging_product = "whatsapp"
                        metadata          = @{
                            phone_number_id = $PhoneNumberId
                        }
                        contacts          = @(
                            @{
                                wa_id   = $FromWaId
                                profile = @{ name = "Smoke Test" }
                            }
                        )
                        messages          = @(
                            @{
                                id        = $waMessageId
                                from      = $FromWaId
                                timestamp = "$nowUnix"
                                type      = "text"
                                text      = @{ body = $MessageText }
                            }
                        )
                    }
                }
            )
        }
    )
}

$json = $payloadObj | ConvertTo-Json -Depth 10 -Compress
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$rawBytes = $utf8NoBom.GetBytes($json)

$hmac = New-Object System.Security.Cryptography.HMACSHA256
$hmac.Key = $utf8NoBom.GetBytes($secret)
try {
    $hashBytes = $hmac.ComputeHash($rawBytes)
    $hexSig = -join ($hashBytes | ForEach-Object { $_.ToString("x2") })
}
finally {
    $hmac.Dispose()
}

$sigHeader = "X-Hub-Signature-256: sha256=$hexSig"
Write-Output "Prepared signed webhook replay: wa_message_id=$waMessageId phone_number_id=$PhoneNumberId bytes=$($rawBytes.Length)"

if ($DryRun) {
    Write-Output "DryRun enabled: skipping HTTP POST to $TargetUrl and DB inspection."
    exit 0
}

$tmpFile = Join-Path ([System.IO.Path]::GetTempPath()) ("ziva_smoke_" + [guid]::NewGuid().ToString("N") + ".json")
try {
    [System.IO.File]::WriteAllBytes($tmpFile, $rawBytes)
    Write-Output "POST $TargetUrl"
    $httpOut = & curl.exe --silent --show-error --write-out "`nHTTP_STATUS:%{http_code}" `
        -X POST "$TargetUrl" `
        -H "Content-Type: application/json" `
        -H "$sigHeader" `
        --data-binary "@$tmpFile"
    $curlExit = $LASTEXITCODE
    Write-Output $httpOut
    if ($curlExit -ne 0) {
        throw "curl.exe failed with exit code $curlExit"
    }
}
finally {
    if (Test-Path -LiteralPath $tmpFile) {
        Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue
    }
}

if ($WaitSeconds -gt 0) {
    Write-Output "Waiting $WaitSeconds second(s) for worker processing..."
    Start-Sleep -Seconds $WaitSeconds
}

if (-not (Test-Path -LiteralPath $DbPath)) {
    Write-Output "SQLite DB not found at $DbPath; skipping DB summary."
    exit 0
}

$pythonExe = Join-Path (Get-Location) ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) {
    $pythonExe = "python"
}

$pyQuery = @'
import json
import sqlite3
import sys

db_path = sys.argv[1]
phone_number_id = sys.argv[2]
limit = int(sys.argv[3])

con = sqlite3.connect(db_path)
con.row_factory = sqlite3.Row
try:
    def dump(title, sql, params=()):
        print(f"=== {title} ===")
        rows = [dict(r) for r in con.execute(sql, params).fetchall()]
        print(json.dumps(rows, indent=2, default=str))

    dump(
        "TENANT_HEALTH",
        "SELECT id, slug, phone_number_id, waba_id, token_health_status, "
        "outbound_paused_reason, is_active FROM tenants WHERE phone_number_id = ?",
        (phone_number_id,),
    )
    dump(
        "WEBHOOK_EVENTS",
        "SELECT id, provider, status, attempt_count, last_error, created_at, processed_at "
        "FROM webhook_events ORDER BY created_at DESC LIMIT ?",
        (limit,),
    )
    dump(
        "OUTBOX_EVENTS",
        "SELECT id, tenant_id, event_type, status, attempt_count, last_error, created_at, processed_at "
        "FROM outbox_events ORDER BY created_at DESC LIMIT ?",
        (limit,),
    )
    dump(
        "MESSAGES",
        "SELECT id, wa_message_id, direction, sender_type, msg_type, delivery_status, "
        "error_code, error_detail, created_at FROM messages ORDER BY created_at DESC LIMIT ?",
        (limit,),
    )
finally:
    con.close()
'@

& $pythonExe -c $pyQuery "$DbPath" "$PhoneNumberId" "$Limit"
if ($LASTEXITCODE -ne 0) {
    throw "SQLite inspection failed with exit code $LASTEXITCODE"
}
