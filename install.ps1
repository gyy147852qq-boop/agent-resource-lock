param(
    [string]$SkillsDir = (Join-Path $env:USERPROFILE ".claude\skills"),
    [string]$Name = "agent-resource-lock"
)
$ErrorActionPreference = "Stop"
$src = (Resolve-Path $PSScriptRoot).Path
if (-not $SkillsDir) { throw "SkillsDir is empty" }
$dst = Join-Path $SkillsDir $Name
New-Item -ItemType Directory -Force -Path $dst | Out-Null
$resolvedDst = (Resolve-Path $dst).Path
if ($src -ieq $resolvedDst) {
    Write-Host "Source and destination are the same directory, nothing to do: $dst"
    exit 0
}

# Copy file by file, overwriting in place.  Never Copy-Item -Recurse a
# directory onto an existing destination folder: PowerShell would nest a
# second copy (scripts\scripts\...) and silently keep stale files.
foreach ($file in @("SKILL.md", "README.md", "LICENSE")) {
    $s = Join-Path $src $file
    if (Test-Path -LiteralPath $s) {
        Copy-Item -LiteralPath $s -Destination (Join-Path $dst $file) -Force
    }
}
foreach ($dir in @("scripts", "references", "examples")) {
    $sdir = Join-Path $src $dir
    if (-not (Test-Path -LiteralPath $sdir)) { continue }
    $ddir = Join-Path $dst $dir
    New-Item -ItemType Directory -Force -Path $ddir | Out-Null
    Get-ChildItem -LiteralPath $sdir -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $ddir $_.Name) -Force
    }
}
Write-Host "Installed agent-resource-lock skill to: $dst"
Write-Host "Try: python -X utf8 `"$dst\scripts\reslock.py`" doctor"