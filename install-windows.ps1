<#
.SYNOPSIS
    Installs AetherDL on Windows 10/11 using an isolated Python virtual environment and Edge WebView2.
#>
[CmdletBinding()]
param(
    [switch]$NoShortcut
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

Write-Host "=== AetherDL Windows Setup ===" -ForegroundColor Cyan

# 1. Locate Python 3.10+
$PythonCmd = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $PythonCmd = @("py", "-3")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $PythonCmd = @("python")
} else {
    Write-Error "Python 3.10+ was not found on PATH. Install Python from https://www.python.org/downloads/windows/ and re-run this script."
}

$PyVer = & $PythonCmd[0] ($PythonCmd[1..($PythonCmd.Length - 1)] + @("-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"))
Write-Host "Found Python $PyVer" -ForegroundColor Green

# 2. Check Microsoft Edge WebView2 Runtime (preinstalled on Windows 11 and updated Windows 10)
$Wv2Keys = @(
    "HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
    "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
    "HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
)
$Wv2Found = $false
foreach ($k in $Wv2Keys) {
    if (Test-Path $k) {
        $pv = (Get-ItemProperty -Path $k -Name pv -ErrorAction SilentlyContinue).pv
        if ($pv -and $pv -ne "0.0.0.0") {
            Write-Host "Found Edge WebView2 Runtime ($pv)" -ForegroundColor Green
            $Wv2Found = $true
            break
        }
    }
}
if (-not $Wv2Found) {
    Write-Warning "Microsoft Edge WebView2 Runtime was not detected in the registry."
    Write-Host "Download the Evergreen Standalone Installer if AetherDL fails to open:" -ForegroundColor Yellow
    Write-Host "  https://developer.microsoft.com/en-us/microsoft-edge/webview2/" -ForegroundColor Yellow
}

# 3. Create .venv & install Python dependencies (including pywebview)
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvPythonW = Join-Path $VenvDir "Scripts\pythonw.exe"

if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating virtual environment in .venv..." -ForegroundColor Cyan
    & $PythonCmd[0] ($PythonCmd[1..($PythonCmd.Length - 1)] + @("-m", "venv", $VenvDir))
}

Write-Host "Installing Python requirements (yt-dlp, httpx, pywebview, etc.)..." -ForegroundColor Cyan
& $VenvPython -m pip install --upgrade pip
& $VenvPython -m pip install -r (Join-Path $RepoRoot "requirements.txt")

# 4. Check optional tools
foreach ($tool in @("ffmpeg", "7z", "aria2c")) {
    if (Get-Command $tool -ErrorAction SilentlyContinue) {
        Write-Host "Optional tool available: $tool" -ForegroundColor DarkGreen
    } else {
        Write-Host "Optional tool not on PATH: $tool (install via winget/scoop if needed)" -ForegroundColor DarkGray
    }
}

# 5. Create Start Menu shortcut
if (-not $NoShortcut) {
    try {
        $StartMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
        $ShortcutPath = Join-Path $StartMenu "AetherDL.lnk"
        $WshShell = New-Object -ComObject WScript.Shell
        $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
        $Shortcut.TargetPath = $VenvPythonW
        $Shortcut.Arguments = "-m aether_dl.main"
        $Shortcut.WorkingDirectory = $RepoRoot
        $Shortcut.Description = "AetherDL Universal Download Manager"
        $Shortcut.Save()
        Write-Host "Created Start Menu shortcut: $ShortcutPath" -ForegroundColor Green
    } catch {
        Write-Warning "Could not create Start Menu shortcut: $_"
    }
}

Write-Host ""
Write-Host "Setup complete! Launch AetherDL by double-clicking run.bat or running:" -ForegroundColor Green
Write-Host "  .\run.bat" -ForegroundColor White
