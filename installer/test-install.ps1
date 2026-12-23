# Installs, uses, updates and uninstalls Agent Babysitter, and checks every step.
# Meant for a clean, temporary Windows: it changes the settings of the current user.
param([Parameter(Mandatory)][string]$Setup)
$ErrorActionPreference = "Stop"
$failed = 0
function Test-Step([string]$Name, [scriptblock]$Check) {
    try { $ok = [bool](& $Check) } catch { $ok = $false; Write-Host $_ }
    Write-Host ("{0} {1}" -f $(if ($ok) { "PASS" } else { "FAIL" }), $Name)
    if (-not $ok) { $script:failed++ }
}
function Wait-For([scriptblock]$Check, [int]$Seconds = 25) {
    for ($i = 0; $i -lt $Seconds * 2; $i++) { if (& $Check) { return $true }; Start-Sleep -Milliseconds 500 }
    return $false
}
function Invoke-Setup([string]$File, [string[]]$More) {
    # Not -Wait: that would also wait for the app, which the installer leaves running.
    $process = Start-Process $File -ArgumentList (@("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART") + $More) -PassThru
    $null = $process.Handle  # without this, PowerShell loses the exit code
    if (-not $process.WaitForExit(120000)) { $process.Kill(); throw "The installer did not finish in 2 minutes" }
    $process.ExitCode
}
$app = "$env:LOCALAPPDATA\Programs\AgentBabysitter"
$cli = "$app\babysitter-cli.exe"
$data = "$HOME\.agent-babysitter"
$settings = "$HOME\.claude\settings.json"
$icon = Join-Path ([Environment]::GetFolderPath("Desktop")) "Agent Babysitter.lnk"
if ((Test-Path $data) -or (Test-Path $app)) { throw "Agent Babysitter is already on this PC. Use a clean Windows." }

(Get-CimInstance Win32_OperatingSystem).Caption
Test-Step "this PC has no Python" { -not (Get-Command python, py, python3 -ErrorAction SilentlyContinue | Where-Object Source -NotLike "*WindowsApps*") }
New-Item -ItemType Directory -Force "$HOME\.claude" | Out-Null
'{"model": "opus"}' | Set-Content $settings
Test-Step "install" { (Invoke-Setup $Setup "/LANG=en") -eq 0 -and (Test-Path $cli) }
Test-Step "desktop icon" { Test-Path $icon }
$json = Get-Content $settings -Raw | ConvertFrom-Json
Test-Step "connected to Claude Code, other settings kept" { $json.model -eq "opus" -and $json.hooks.Stop }
$start = $json.hooks.UserPromptSubmit[0].hooks[0].command
"{`"session_id`": `"t1`", `"cwd`": `"C:\\x\\demo`"}" | Set-Content "$env:TEMP\hook.json"
Test-Step "hook starts the app" { cmd /c "$start < `"$env:TEMP\hook.json`""; Wait-For { Test-Path "$data\babysitter.pid" } }
Test-Step "PC is kept awake" { Wait-For { (Get-Content "$data\state.json" -Raw -ErrorAction SilentlyContinue) -match "demo" } }
Test-Step "icon opens the main window" {
    Start-Process $icon
    Wait-For { Get-Process AgentBabysitter -ErrorAction SilentlyContinue | Where-Object MainWindowTitle -Like "*Status and settings*" }
}
Test-Step "last-steps window opens" {
    Start-Process "$app\AgentBabysitter.exe" "setup --language en"
    Wait-For { Get-Process AgentBabysitter -ErrorAction SilentlyContinue | Where-Object MainWindowTitle -Like "*- Install" }
}
Test-Step "phone alerts stay off without a yes" {
    Start-Sleep 4
    (Get-Content "$data\config.json" -Raw | ConvertFrom-Json).ntfy_topic -eq ""
}
Test-Step "update while it is running" { (Invoke-Setup $Setup "/LANG=fa") -eq 0 -and (Test-Path $cli) }
if ($env:KEEP_COPY) { Copy-Item $app $env:KEEP_COPY -Recurse }
Test-Step "uninstall" {
    (Invoke-Setup (Get-Item "$app\unins*.exe").FullName @()) -eq 0
    Wait-For { -not (Test-Path $cli) }
}
Test-Step "nothing left running, icon removed" { -not (Get-Process AgentBabysitter -ErrorAction SilentlyContinue) -and -not (Test-Path $icon) }
Test-Step "Claude settings are as before" {
    $now = Get-Content $settings -Raw | ConvertFrom-Json
    $now.model -eq "opus" -and -not $now.hooks
}
Test-Step "no errors in the log" { -not (Select-String -Path "$data\babysitter.log" -Pattern "failed|error" -Quiet) }
if (Test-Path "$data\babysitter.log") { Write-Host "--- log"; Get-Content "$data\babysitter.log" }
if ($failed) { throw "$failed step(s) failed" }
