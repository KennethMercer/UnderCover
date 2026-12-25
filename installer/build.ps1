<#
.SYNOPSIS
  Builds installer\dist\UnderCover-Setup-<version>.exe from the current code (local only; never publish it).

  1. Writes installer\addons.isi (the optional add-ons page) from the add-ons registry, so the installer and the app
     list the same add-ons with the same licence summaries (undercover/core/addons.py).
  2. Writes installer\downloads.tsv (installer/downloads.py): every file setup installs, resolved from the pinned
     lists and the models' registry, each with its SHA-256 and size; the installer's download page fetches from it.
     It reads PyPI, the PyTorch index and the hosts, so a build needs the network.
  3. Runs Inno Setup's ISCC on UnderCover.iss.

  powershell -ExecutionPolicy Bypass -File installer\build.ps1

  GitHub Actions builds the release with this same script (.github/workflows/installer.yml), passing:
  -Python      the Python that runs the steps above (default: the repo's .venv)
  -Iscc        Inno Setup's ISCC.exe (default: the per-user install, then the machine-wide one)
  -Reproducible  every file the installer packs gets one time first: that of the last commit that changed any of
                 them. Inno keeps each file's time and a fresh checkout's are "now", so without it no two builds match;
                 with it, two builds of the same packed files come out byte for byte the same (the same Inno Setup,
                 Windows line endings), CI's and a local one alike, and a later commit that changes nothing packed
                 (the baked page, release.json) builds the same exe. The packed files must be committed as they are.
#>
param(
    [string]$Python = '',
    [string]$Iscc = '',
    [switch]$Reproducible
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$py = if ($Python) { $Python } else { Join-Path $root '.venv\Scripts\python.exe' }
if (-not (Test-Path $py)) { throw "No Python at $py (make the venv, or pass -Python)" }
# what UnderCover.iss packs: its [Files] sources all sit under these (the generated lists in installer\ included)
$packedPaths = @('undercover', 'scripts', 'installer', 'LICENSE', 'NOTICE', 'README.md')
if ($Reproducible) {
    $dirty = git -C $root status --porcelain --untracked-files=all -- @packedPaths
    if ($LASTEXITCODE -ne 0) { throw "git status failed: -Reproducible needs a git checkout with its history" }
    if ($dirty) { $dirty; throw "-Reproducible builds committed files only: commit or drop these first" }
    # ignored files ISCC would pack too (only __pycache__ is left out of undercover\*): the demo voice's two model
    # files are the one exception (checked against their manifest below)
    $voice = 'undercover/assets/demo-voice/agent-smoke'
    $ignored = @(git -C $root status --porcelain --ignored --untracked-files=all -- @packedPaths | Where-Object { $_ -like '!! *' } |
                 ForEach-Object { $_.Substring(3).Trim('"') } |
                 Where-Object { $_ -notmatch '(^|/)__pycache__/|\.pyc$|^installer/dist/' -and $_ -notin "$voice/model.pth", "$voice/model.index" })
    if ($ignored) { $ignored; throw "-Reproducible builds committed files only, and ISCC would pack these ignored ones too: move them out first" }
    $sourceDate = [long](git -C $root log -1 --format=%ct -- @packedPaths)
    if ($LASTEXITCODE -ne 0 -or $sourceDate -le 0) { throw "couldn't read the packed files' last commit time" }
}

# 0. What ships from disk is whole (phase 25): Agent Smoke's binaries aren't in git (scripts/make_demo_voice.py makes
#    them), so they're checked against their manifest; the sample song and its classified full version must be there.
#    A build that would ship a broken first run stops here.
Push-Location $root
try {
    $why = & $py -c "from undercover.app import firstrun; print(firstrun.demo_files() or '')"
    if ($LASTEXITCODE -ne 0) { throw "couldn't check the demo voice" }
    if ($why) { throw "The demo voice can't ship: $why" }
} finally { Pop-Location }
$assets = Join-Path $root 'undercover\assets'
foreach ($f in @('sample\sample.json', 'sample\hold-on.mp3', 'sample\classified\hold-on (full).mp3',
                 'demo-voice\agent-smoke\tts\ref.wav', 'reader-prints.json')) {
    if (-not (Test-Path (Join-Path $assets $f))) { throw "Missing from the build: undercover\assets\$f" }
}
$mb = [math]::Round(((Get-ChildItem (Join-Path $root 'undercover') -Recurse -File | Where-Object { $_.FullName -notmatch '__pycache__' } | Measure-Object Length -Sum).Sum) / 1MB, 1)
Write-Host "Shipped app files: $mb MB (Agent Smoke checked against its manifest; sample song and classified file present)"
$json = & $py -m undercover.addons list --json
if ($LASTEXITCODE -ne 0) { throw "python -m undercover.addons list --json failed" }
$all = $json | Out-String | ConvertFrom-Json   # Windows PowerShell hands the whole array on as one item
$addons = @($all | ForEach-Object { $_ } | Where-Object { $_.optional -and $_.installable })
function Pas([string]$s) { "'" + $s.Replace("'", "''") + "'" }
$ids = @(); $caps = @(); $urls = @()
for ($i = 0; $i -lt $addons.Count; $i++) {
    $a = $addons[$i]
    $gb = '{0:0.0}' -f ($a.size_mb / 1000)
    $ids  += "    $i`: Result := $(Pas $a.id);"
    # one short line (the licence detail is behind its "Read the licence" link): name, size, what it adds, who may use it
    $dot = " $([char]0xB7) "   # a middle dot (not typed here: Windows PowerShell reads this file as ANSI)
    $line = if ($a.short -and $a.use) { "$($a.name)$dot$gb GB$dot$($a.short)$dot$($a.use)." } else { "$($a.name)$dot$gb GB$dot$($a.adds)" }
    $caps += "    $i`: Result := $(Pas $line);"
    $urls += "    $i`: Result := $(Pas $a.licence_url);"
}
function Fn([string]$name, [string[]]$cases) {
    if (-not $cases.Count) { return "function $name(I: Integer): String;`r`nbegin`r`n  Result := '';`r`nend;`r`n" }
    "function $name(I: Integer): String;`r`nbegin`r`n  Result := '';`r`n  case I of`r`n" + ($cases -join "`r`n") + "`r`n  end;`r`nend;`r`n"
}
$isi = "// Generated by installer\build.ps1 from undercover/core/addons.py; don't edit by hand.`r`n" +
       "const`r`n  ADDON_COUNT = $($addons.Count);`r`n`r`n" + (Fn 'AddonId' $ids) + "`r`n" + (Fn 'AddonCaption' $caps) + "`r`n" + (Fn 'AddonUrl' $urls)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'addons.isi'), $isi, (New-Object Text.UTF8Encoding $true))
Write-Host "addons.isi: $($addons.Count) optional add-on(s): $(($addons | ForEach-Object { $_.id }) -join ', ')"

# every file setup installs (rc-fix6): a pin that no longer resolves to a file with its SHA-256 stops the build
Push-Location $root
try {
    & $py (Join-Path $PSScriptRoot 'downloads.py')
    if ($LASTEXITCODE -ne 0) { throw "installer\downloads.py couldn't resolve every pinned file (see above)" }
} finally { Pop-Location }

$ver = (Get-Content (Join-Path $root 'undercover\VERSION') -Raw).Trim()
if ($ver -notmatch '^\d+\.\d+\.\d+$') { throw "undercover\VERSION should hold a version like 1.0.0, not '$ver'" }
Write-Host "Version $ver (undercover\VERSION)"
# the real size for the wizard's first page (installer\space.ps1 on installer\sizes.json: the largest backend, everything
# on one drive, with the margin); the folder page says it per drive, for the detected graphics card
. (Join-Path $PSScriptRoot 'space.ps1')
$sz = Read-Sizes $PSScriptRoot
$all = Get-SpaceNeeds 'C:\UnderCover' '' '' '' '' $sz
$totalGb = 0; foreach ($k in $all.Keys) { $totalGb += $all[$k].need }
$downloadGb = [math]::Ceiling(($sz.python.PSObject.Properties | ForEach-Object { $_.Value } | Measure-Object -Maximum).Maximum)
# what setup downloads, per graphics card, from downloads.tsv (rc-polish1: one size said for every card was AMD's; the
# wizard's Ready page sums the same rows for the card it finds). NVIDIA: the larger of the two CUDA builds
$tsv = Import-Csv (Join-Path $PSScriptRoot 'downloads.tsv') -Delimiter "`t"
function Get-DownloadGB([string[]]$Torch) {
    $common = [long]0
    foreach ($r in $tsv) { if ($r.group -in 'base', 'packages', 'models') { $common += [long]$r.bytes } }
    $most = [long]0
    foreach ($t in $Torch) {
        $n = [long]0
        foreach ($r in $tsv) { if ($r.group -eq "torch-$t") { $n += [long]$r.bytes } }
        if ($n -gt $most) { $most = $n }
    }
    ([math]::Round(($common + $most) / 1e9, 1)).ToString('0.0', [Globalization.CultureInfo]::InvariantCulture)
}
$isi = "// Generated by installer\build.ps1 from installer\sizes.json and installer\downloads.tsv; don't edit by hand.`r`n" +
       "#define SizeTotalGB `"$(Format-GB $totalGb)`"`r`n#define SizeModelsGB `"$(Format-GB (Round-Up ($sz.models_gb * $sz.margin)))`"`r`n" +
       "#define SizePythonGB `"$downloadGb`"`r`n" +
       "#define SizeDownloadAMD `"$(Get-DownloadGB 'rocm')`"`r`n#define SizeDownloadNVIDIA `"$(Get-DownloadGB 'cuda128', 'cuda126')`"`r`n" +
       "#define SizeDownloadCPU `"$(Get-DownloadGB 'cpu')`"`r`n"
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'sizes.isi'), $isi, (New-Object Text.UTF8Encoding $false))
Write-Host "sizes.isi: about $(Format-GB $totalGb) GB in all"

$iscc = if ($Iscc) { $Iscc } else { @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1 }
if (-not $iscc -or -not (Test-Path $iscc)) { throw "Inno Setup 6 (ISCC.exe) isn't installed." }
if ($Reproducible) {
    # the generated lists too: what is packed is exactly what is committed
    $dirty = git -C $root status --porcelain --untracked-files=all -- @packedPaths
    if ($dirty) { $dirty; throw "the build changed committed files (the generated lists are out of date): commit them, then build again" }
    $when = [DateTimeOffset]::FromUnixTimeSeconds($sourceDate).UtcDateTime
    $packed = @($packedPaths | ForEach-Object { Get-ChildItem (Join-Path $root $_) -Recurse -File } |
                Where-Object { $_.FullName -notmatch '\\(__pycache__|dist)\\' })
    foreach ($f in $packed) { $f.LastWriteTimeUtc = $when }
    Write-Host "Reproducible: $($packed.Count) files dated $($when.ToString('u')) (the packed files' last commit)"
}
& $iscc (Join-Path $PSScriptRoot 'UnderCover.iss')
if ($LASTEXITCODE -ne 0) { throw "ISCC failed ($LASTEXITCODE)" }
Get-ChildItem (Join-Path $PSScriptRoot 'dist') | Format-Table Name, Length, LastWriteTime -AutoSize
