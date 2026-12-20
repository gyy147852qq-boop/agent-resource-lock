param(
    [string]$SkillsDir = (Join-Path $env:USERPROFILE ".claude\skills"),
    [string]$Name = "agent-resource-lock"
)
$ErrorActionPreference = "Stop"
$src = (Resolve-Path $PSScriptRoot).Path
$dst = Join-Path $SkillsDir $Name
if (-not $SkillsDir) { throw "SkillsDir is empty" }
New-Item -ItemType Directory -Force -Path $dst | Out-Null
$resolvedDst = (Resolve-Path $dst).Path
if ($src -ieq $resolvedDst) {
    Write-Host "Source and destination are the same directory, nothing to do: $dst"
    exit 0
}
foreach ($item in @("SKILL.md", "README.md", "LICENSE", "scripts", "references", "examples")) {
    $s = Join-Path $src $item
    if (Test-Path -LiteralPath $s) {
        Copy-Item -LiteralPath $s -Destination (Join-Path $dst $item) -Recurse -Force
    }
}
Write-Host "Installed agent-resource-lock skill to: $dst"
Write-Host "Try: python -X utf8 `"$dst\scripts\reslock.py`" doctor"