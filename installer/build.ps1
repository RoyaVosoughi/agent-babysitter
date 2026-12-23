# Builds dist\AgentBabysitter-Setup.exe.
# Needs: pip install pyinstaller pystray pillow, and Inno Setup 6 (https://jrsoftware.org/isinfo.php)
param([string]$Python = "python", [string]$InnoSetup = "")
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot
if (-not $InnoSetup) {
    $InnoSetup = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $InnoSetup) { throw "Inno Setup 6 was not found." }
}
& $Python -m PyInstaller --noconfirm --log-level WARN --distpath "$root\dist" --workpath "$root\build" "$PSScriptRoot\babysitter.spec"
if ($LASTEXITCODE) { throw "PyInstaller failed." }
& $InnoSetup /Qp "$PSScriptRoot\setup.iss"
if ($LASTEXITCODE) { throw "Inno Setup failed." }
Get-Item "$root\dist\AgentBabysitter-Setup.exe" | Select-Object FullName, Length
