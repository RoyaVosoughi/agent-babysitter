# Builds dist\AgentBabysitter-Setup.exe.
# Needs: pip install -r installer\requirements.txt, and Inno Setup 6 (https://jrsoftware.org/isinfo.php)
# The steps can run separately, so that GitHub can sign the app before it goes into the installer.
param([string]$Python = "python", [string]$InnoSetup = "", [ValidateSet("All", "App", "Installer")][string]$Step = "All")
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot
if ($Step -ne "Installer") {
    & $Python -m PyInstaller --noconfirm --log-level WARN --distpath "$root\dist" --workpath "$root\build" "$PSScriptRoot\babysitter.spec"
    if ($LASTEXITCODE) { throw "PyInstaller failed." }
    if ($Step -eq "App") { exit 0 }
}
if (-not $InnoSetup) {
    $InnoSetup = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $InnoSetup) { throw "Inno Setup 6 was not found." }
}
& $InnoSetup /Qp "$PSScriptRoot\setup.iss"
if ($LASTEXITCODE) { throw "Inno Setup failed." }
Get-Item "$root\dist\AgentBabysitter-Setup.exe" | Select-Object FullName, Length
