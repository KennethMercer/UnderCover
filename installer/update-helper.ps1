# UnderCover's update helper (core/update.py starts it through core/platform.start_update_helper, then quits).
# Every value comes as $env:UC_<NAME>, never inside a command: the install folder, the new installer and its expected
# SHA-256, the running version's own installer and its hash (to put it back), the app's port, the log and result files.
# 1. Wait for every program under the install folder to end (90 s at most; else nothing is installed).
# 2. Open the installer so nothing can change or delete it, hash it through that same handle, run it silently while the
#    handle stays open. No add-on ids and no licence are passed: an add-on whose licence changed asks in the app.
# 3. Start UnderCover again and wait up to 3 minutes for it to answer.
# 4. If the installer failed or the new version never answered: the running version's installer, the same way.
$ErrorActionPreference = 'Stop'
$install = $env:UC_INSTALL.TrimEnd('\')
$port = [int]$env:UC_PORT
$log = $env:UC_LOG
$result = $env:UC_RESULT

function Write-Log([string]$m) {
    try { Add-Content -LiteralPath $log -Value ('[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m) -Encoding UTF8 } catch { }
}
function Write-Result([bool]$ok, [bool]$back, [string]$why) {
    $o = [ordered]@{ ok = $ok; rolled_back = $back; why = $why }
    try { Set-Content -LiteralPath $result -Value ($o | ConvertTo-Json -Compress) -Encoding UTF8 } catch { }
}
function Get-Busy {
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.ProcessId -ne $PID -and $_.ExecutablePath -and $_.ExecutablePath.StartsWith($install + '\', [StringComparison]::OrdinalIgnoreCase)
    })
}
function Test-Answers([int]$seconds) {
    $until = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $until) {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Uri ('http://127.0.0.1:{0}/api/status' -f $port)
            if ($r.StatusCode -eq 200) { return $true }
        } catch { }
        Start-Sleep -Seconds 3
    }
    return $false
}
function Start-App {
    Start-Process -FilePath (Join-Path $install 'UnderCover.cmd') -ArgumentList '--background' -WorkingDirectory $install -WindowStyle Hidden
}
# The installer, opened so nothing else can write or delete it, hashed through that handle, and run while it's held.
function Invoke-Installer([string]$exe, [string]$want, [string]$name) {
    $held = $null
    try {
        $held = [IO.File]::Open($exe, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
        $sha = [Security.Cryptography.SHA256]::Create()
        $got = -join ($sha.ComputeHash($held) | ForEach-Object { $_.ToString('x2') })
        if ($got -ne $want) { Write-Log "$name`: the installer's checksum changed since it was checked; not run"; $script:Mismatch = $true; return $false }
        $setupArgs = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', ('/DIR="{0}"' -f $install),
                  ('/LOG="{0}"' -f ($log + '.' + $name + '.setup.log')))
        $p = Start-Process -FilePath $exe -ArgumentList $setupArgs -PassThru -Wait
        Write-Log "$name`: the installer ended with $($p.ExitCode)"
        return ($p.ExitCode -eq 0)
    } catch {
        Write-Log "$name`: $($_.Exception.Message)"
        return $false
    } finally {
        if ($held) { $held.Dispose() }
    }
}

Write-Log "update: waiting for UnderCover to close"
$until = (Get-Date).AddSeconds(90)
while ((Get-Busy).Count -and (Get-Date) -lt $until) { Start-Sleep -Seconds 1 }
if ((Get-Busy).Count) {
    Write-Log 'update: UnderCover was still running after 90 s; nothing installed'
    Write-Result $false $false "UnderCover was still busy, so the update didn't start."
    if (-not (Test-Answers 5)) { Start-App }
    exit 1
}

$script:Mismatch = $false
$ok = Invoke-Installer $env:UC_EXE $env:UC_SHA256 'new'
if ($ok) {
    Start-App
    if (Test-Answers 180) { Write-Log 'update: the new version answers'; Write-Result $true $false ''; exit 0 }
    Write-Log 'update: the new version did not answer within 3 minutes'
}
# The running version back, from its own signed installer (fetched and checked by the app before it quit).
$why = if ($ok) { "$($env:UC_TO) didn't start." } elseif ($script:Mismatch) { "The download didn't match what was checked, so nothing new was installed." } else { 'The installer stopped partway.' }
if ($env:UC_BACK -and (Test-Path -LiteralPath $env:UC_BACK)) {
    foreach ($p in Get-Busy) { try { Stop-Process -Id $p.ProcessId -Force } catch { } }
    Start-Sleep -Seconds 2
    $back = Invoke-Installer $env:UC_BACK $env:UC_BACK_SHA256 'back'
    Write-Result $false $back $why
} else {
    Write-Log 'update: no installer of the running version to put back'
    Write-Result $false $false $why
}
if (-not (Test-Answers 5)) { Start-App }
exit 1
