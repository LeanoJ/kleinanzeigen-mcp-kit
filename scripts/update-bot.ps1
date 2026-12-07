#Requires -Version 7
<#
.SYNOPSIS
    Aktualisiert kleinanzeigen-bot.exe auf das aktuelle "latest"-Release.

.DESCRIPTION
    1. Holt Release-Infos über die GitHub-API (inkl. SHA256-Digest des Assets).
    2. Lädt die neue EXE in eine Temp-Datei und prüft den SHA256-Digest.
    3. Prüft die neue EXE mit "version".
    4. Bricht ab, wenn die Version identisch ist (außer mit -Force).
    5. Sichert die alte EXE als kleinanzeigen-bot.exe.bak und ersetzt sie erst dann.

    Läuft gerade ein Bot-Prozess oder existiert die Lock-Datei des MCP-Servers,
    wird abgebrochen.

.PARAMETER Force
    Ersetzt die EXE auch dann, wenn die Version identisch ist.

.PARAMETER Rollback
    Stellt kleinanzeigen-bot.exe.bak wieder her.
#>
[CmdletBinding()]
param(
    [switch]$Force,
    [switch]$Rollback
)

$ErrorActionPreference = 'Stop'

$Root    = Split-Path -Parent $PSScriptRoot
$Exe     = Join-Path $Root 'kleinanzeigen-bot.exe'
$Bak     = "$Exe.bak"
$New     = Join-Path $Root 'kleinanzeigen-bot.new.exe'   # muss auf .exe enden, sonst nicht ausführbar
$Lock    = Join-Path $Root '.bot.lock'
$Repo    = 'Second-Hand-Friends/kleinanzeigen-bot'
$AssetName = 'kleinanzeigen-bot-windows-amd64.exe'   # Achtung: PS-Variablen sind case-insensitiv
$ApiUrl  = "https://api.github.com/repos/$Repo/releases/tags/latest"

function Get-BotVersion([string]$Path) {
    $out = & $Path version 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) { throw "'$Path version' endete mit Exitcode $LASTEXITCODE" }
    $v = ($out -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -Last 1).Trim()
    if (-not $v) { throw "'$Path version' lieferte keine Ausgabe" }
    return $v
}

function Assert-BotIdle {
    if (Test-Path $Lock) {
        throw "Lock-Datei $Lock existiert - läuft gerade ein Bot-Aufruf über den MCP-Server? Abbruch."
    }
    $running = Get-Process -Name 'kleinanzeigen-bot' -ErrorAction SilentlyContinue
    if ($running) {
        throw "kleinanzeigen-bot läuft gerade (PID $($running.Id -join ', ')). Abbruch."
    }
}

Assert-BotIdle

if ($Rollback) {
    if (-not (Test-Path $Bak)) { throw "Keine Sicherung $Bak vorhanden." }
    Move-Item -Force $Bak $Exe
    Write-Host "Rollback durchgeführt, aktive Version: $(Get-BotVersion $Exe)"
    return
}

$current = if (Test-Path $Exe) { Get-BotVersion $Exe } else { $null }
Write-Host "Installiert: $(if ($current) { $current } else { '(keine)' })"

Write-Host "Frage Release-Infos ab ..."
$release = Invoke-RestMethod -Uri $ApiUrl -Headers @{ 'User-Agent' = 'kleinanzeigen-update-script' }
$assetInfo = $release.assets | Where-Object name -eq $AssetName
if (-not $assetInfo) { throw "Asset $AssetName im Release nicht gefunden." }
$expected = if ($assetInfo.digest -match '^sha256:([0-9a-f]{64})$') { $Matches[1].ToUpper() } else { $null }
Write-Host "Release vom $($release.published_at), Commit $($release.target_commitish.Substring(0,7))"

Remove-Item -Force -ErrorAction SilentlyContinue $New
try {
    Write-Host "Lade $AssetName ..."
    Invoke-WebRequest -Uri $assetInfo.browser_download_url -OutFile $New -Headers @{ 'User-Agent' = 'kleinanzeigen-update-script' }

    if ($expected) {
        $actual = (Get-FileHash $New -Algorithm SHA256).Hash
        if ($actual -ne $expected) { throw "SHA256 stimmt nicht! erwartet $expected, erhalten $actual" }
        Write-Host "SHA256 ok."
    } else {
        Write-Warning "Release liefert keinen SHA256-Digest - Prüfsumme nicht verifiziert."
    }

    $newVersion = Get-BotVersion $New
    Write-Host "Neue EXE meldet Version: $newVersion"

    if ($current -and $newVersion -eq $current -and -not $Force) {
        Write-Host "Bereits aktuell - nichts zu tun."
        return
    }

    Assert-BotIdle
    if (Test-Path $Exe) { Copy-Item -Force $Exe $Bak; Write-Host "Alte EXE gesichert: $Bak" }
    Move-Item -Force $New $Exe
    Write-Host "Aktualisiert: $current -> $newVersion"
    Write-Host "Rückgängig machen: pwsh scripts/update-bot.ps1 -Rollback"
}
finally {
    Remove-Item -Force -ErrorAction SilentlyContinue $New
}
