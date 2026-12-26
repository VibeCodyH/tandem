<#
.SYNOPSIS
Installs Tandem for the current Windows user.
  .\install.ps1        asks before downloading offline speech
  .\install.ps1 -Yes   skips prompts
#>
param(
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Ask-YesNo([string]$Prompt) {
    if ($Yes) { return $true }
    $ans = Read-Host "$Prompt [Y/n]"
    return ($ans -eq "" -or $ans -match "^[yY](es)?$")
}

$pyCmd = $null
foreach ($cand in @("py -3.12", "py -3.13", "py -3.11", "python")) {
    try {
        $parts = $cand.Split(" ")
        $exe = $parts[0]
        $rest = if ($parts.Length -gt 1) { $parts[1..($parts.Length - 1)] } else { @() }
        & $exe @rest -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $pyCmd = $cand
            break
        }
    } catch {}
}

$hasUv = [bool](Get-Command uv -ErrorAction SilentlyContinue)
if (-not $pyCmd -and -not $hasUv) {
    Write-Error "Tandem needs Python 3.11 or newer. Install Python from https://python.org or run: winget install Python.Python.3.12"
    exit 1
}

Write-Host "Installing Tandem..."
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    if ($hasUv) {
        uv venv --quiet --python 3.12 .venv
    } else {
        $parts = $pyCmd.Split(" ")
        $exe = $parts[0]
        $rest = if ($parts.Length -gt 1) { $parts[1..($parts.Length - 1)] } else { @() }
        & $exe @rest -m venv .venv
    }
}

if ($hasUv) {
    uv pip install --quiet --python .venv\Scripts\python.exe -e ".[dev,ui,voice]"
} else {
    & .venv\Scripts\python.exe -m pip install --quiet --disable-pip-version-check -e ".[dev,ui,voice]"
}

if (Ask-YesNo "Download offline speech recognition (480 MB)? Your voice then never leaves this computer.") {
    try {
        & .venv\Scripts\tandem.exe voice-setup
    } catch {
        Write-Warning "Offline speech download failed. Try again later with: .venv\Scripts\tandem.exe voice-setup"
    }
}

Write-Host ""
Write-Host "Tandem is installed. Check setup and start it with:"
Write-Host "  .\.venv\Scripts\tandem.exe doctor"
Write-Host "  .\.venv\Scripts\tandem.exe app"
