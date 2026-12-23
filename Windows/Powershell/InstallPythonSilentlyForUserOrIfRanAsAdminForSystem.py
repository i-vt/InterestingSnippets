#Requires -Version 5.1
<#
.SYNOPSIS
    Downloads and silently installs the latest stable Python for Windows.

.DESCRIPTION
    - Run WITH administrator rights  -> Python is installed for ALL users (system-wide).
    - Run WITHOUT administrator rights -> Python is installed for the CURRENT user only
      (under %LocalAppData%\Programs\Python, no elevation required).

    All installer defaults are kept and the installation is fully silent (/quiet).
    After a successful install the script adds the install directory to PATH for the
    current session only (with default options the installer itself does not touch PATH).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\Install-Python.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\Install-Python.ps1 -Version 3.13.9
#>
[CmdletBinding()]
param(
    # Pin a specific version, e.g. '3.13.9'. Defaults to the newest stable release on python.org.
    [string]$Version,

    # Keep the downloaded installer instead of deleting it afterwards.
    [switch]$KeepInstaller
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Write-Host '=== Python silent installer ===' -ForegroundColor Cyan

# ---------------------------------------------------------------
# 1. Detect administrator rights
# ---------------------------------------------------------------
$currentPrincipal = New-Object Security.Principal.WindowsPrincipal(
    [Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $currentPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if ($isAdmin) {
    Write-Host 'Administrator rights detected -> installing for ALL users.' -ForegroundColor Green
} else {
    Write-Host 'No administrator rights -> installing for the CURRENT user only.' -ForegroundColor Yellow
}

# ---------------------------------------------------------------
# 2. Resolve the version to download
# ---------------------------------------------------------------
function Get-LatestPythonVersion {
    $ProgressPreference = 'SilentlyContinue'
    $listing  = Invoke-RestMethod -Uri 'https://www.python.org/ftp/python/' -UseBasicParsing
    $versions = [regex]::Matches($listing, 'href="(\d+\.\d+\.\d+)/"') |
                ForEach-Object { [version]$_.Groups[1].Value }
    if (-not $versions) { throw 'Could not determine the latest Python version from python.org.' }
    return ($versions | Sort-Object -Descending | Select-Object -First 1).ToString()
}

if (-not $PSBoundParameters.ContainsKey('Version')) {
    Write-Host 'Looking up the latest stable Python release on python.org ...'
    $Version = Get-LatestPythonVersion
}
Write-Host "Python version : $Version"

if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'A 64-bit version of Windows is required.'
}

$installerName = "python-$Version-amd64.exe"
$downloadUrl   = "https://www.python.org/ftp/python/$Version/$installerName"
$installerPath = Join-Path $env:TEMP $installerName

# ---------------------------------------------------------------
# 3. Download the official installer
# ---------------------------------------------------------------
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

if (Test-Path $installerPath) {
    Write-Host "Reusing already-downloaded installer: $installerPath"
} else {
    Write-Host "Downloading $downloadUrl ..."
    $ProgressPreference = 'SilentlyContinue'   # massive speedup on Windows PowerShell 5.1
    Invoke-WebRequest -Uri $downloadUrl -OutFile $installerPath -UseBasicParsing
    $ProgressPreference = 'Continue'
    Write-Host "Saved to $installerPath"
}

# ---------------------------------------------------------------
# 4. Install silently, keeping all default options
#    (per-user by default; /allusers requires elevation)
# ---------------------------------------------------------------
$logFile = Join-Path $env:TEMP 'python-silent-install.log'
$arguments = @('/quiet', '/log', "`"$logFile`"")
if ($isAdmin) { $arguments += '/allusers' }

Write-Host "Starting silent installation (log: $logFile) ..."
$process = Start-Process -FilePath $installerPath -ArgumentList $arguments -Wait -PassThru
if ($process.ExitCode -notin 0, 3010) {   # 3010 = success, a reboot is required
    throw "The Python installer exited with code $($process.ExitCode). See log: $logFile"
}
Write-Host "Installation finished (exit code $($process.ExitCode))." -ForegroundColor Green

# ---------------------------------------------------------------
# 5. Make the new Python usable in THIS session
# ---------------------------------------------------------------
$v          = [version]$Version
$subDir     = "Python$($v.Major)$($v.Minor)"   # e.g. Python313
$installDir = if ($isAdmin) { Join-Path $env:ProgramFiles $subDir }
              else          { Join-Path "$env:LocalAppData\Programs\Python" $subDir }

$pythonExe = Join-Path $installDir 'python.exe'
if (Test-Path $pythonExe) {
    if ($env:Path -notlike "*$installDir*") {
        $env:Path = "$installDir;$env:Path"
    }
    & $pythonExe --version
    Write-Host "Installed to: $installDir" -ForegroundColor Green

    # Optional: persist PATH permanently (uncomment if desired).
    # Per-user install -> use 'User' scope. Admin/system install -> use 'Machine' scope.
    # [Environment]::SetEnvironmentVariable('Path',
    #     "$([Environment]::GetEnvironmentVariable('Path','User'));$installDir", 'User')
} else {
    Write-Warning "python.exe not found in $installDir - the install folder may differ. Check the log: $logFile"
}

if (-not $KeepInstaller) {
    Remove-Item $installerPath -Force -ErrorAction SilentlyContinue
}

Write-Host 'Done. Open a NEW terminal window so the updated PATH is picked up everywhere.' -ForegroundColor Cyan
