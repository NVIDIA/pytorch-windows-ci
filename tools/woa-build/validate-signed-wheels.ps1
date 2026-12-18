# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT

#Requires -Version 5.1
<#
.SYNOPSIS
  Validate one cell's signed wheel set on WoA hardware before it may be published.

.DESCRIPTION
  Signing runs on a GitHub-hosted x64 runner, which can neither import win_arm64 wheels nor
  see a GPU. This is the step that proves the signed bytes still work on the platform they
  are for, and it is the only thing that can: the publish job refuses any wheel that lacks
  the passing report written here.

    1. Re-verify every native file's Authenticode signature and timestamp
       (verify-wheel-signatures.ps1), against the artifact as downloaded here.
    2. Install the signed wheels into a brand-new venv and run a CUDA smoke test,
       then shared/test/extension_smoke.py over torchaudio and torchvision. An extension
       this publication does not ship (-Packages) comes from -CompanionIndexUrl as the
       exact -Companions pin instead, so a torch-only release is tested with the extension
       wheels its users will get alongside it.

  The report records the SHA-256 of each wheel it validated, so a wheel swapped after this
  step no longer matches and cannot be published.

.PARAMETER WheelDir
  Directory holding the signed torch, torchaudio and torchvision wheels.

.PARAMETER VenvActivate
  Activate.ps1 of the job venv; its interpreter seeds the clean smoke-test venv.

.PARAMETER ReportPath
  Where to write validation-<cell>.json. Written on failure as well as success.

.PARAMETER ExpectedSubject
  Forwarded to verify-wheel-signatures.ps1.

.PARAMETER Packages
  The packages this publication ships, space-separated; torch is always one of them. See
  Note [A release may ship torch alone] in scripts/publish/wheel_repack.py.

.PARAMETER Companions
  One exact pin per extension that is not shipped, e.g. 'torchvision==0.29.2+cu135'.

.PARAMETER CompanionIndexUrl
  The index the companions are installed from.

.NOTES
  Exit code 0 when both checks pass, 1 otherwise.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string] $WheelDir,
    [Parameter(Mandatory)][string] $VenvActivate,
    [Parameter(Mandatory)][string] $ReportPath,
    [string] $ExpectedSubject = '',
    [string] $Packages = 'torch torchaudio torchvision',
    [string] $Companions = '',
    [string] $CompanionIndexUrl = 'https://pypi.nvidia.com/nvtorch_oot'
)

$ErrorActionPreference = 'Stop'

$shipped = @($Packages -split '[\s,]+' | Where-Object { $_ })
$pins = @($Companions -split '\s+' | Where-Object { $_ })
$unknown = @($shipped | Where-Object { $_ -notin @('torch', 'torchaudio', 'torchvision') })
$pinned = @($pins | ForEach-Object { if ($_ -match '^(torchaudio|torchvision)==\d+(\.\d+)+\+[a-z0-9]+(\.[a-z0-9]+)*$') { $Matches[1] } })
$unpinned = @(@('torchaudio', 'torchvision') | Where-Object { $shipped -notcontains $_ -and $pinned -notcontains $_ })
$doubled = @($pinned | Where-Object { $shipped -contains $_ })
if ($shipped -notcontains 'torch' -or $unknown.Count -gt 0 -or $pinned.Count -ne $pins.Count -or
    $unpinned.Count -gt 0 -or $doubled.Count -gt 0 -or @($pinned | Sort-Object -Unique).Count -ne $pinned.Count) {
    Write-Host ("::error title=validate signed wheels::-Packages '$Packages' and -Companions '$Companions' must " +
        "together name torch and one exact pin, local version included (torchvision==0.29.2+cu135), for each extension that is not shipped")
    exit 1
}

$python = Join-Path (Split-Path -Parent $VenvActivate) 'python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    Write-Host "::error title=validate signed wheels::python.exe not found next to $VenvActivate"
    exit 1
}
$wheels = @(Get-ChildItem -LiteralPath $WheelDir -Filter '*.whl' -File | Sort-Object Name)
$work = Join-Path ([System.IO.Path]::GetTempPath()) ('woa-validate-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $work | Out-Null

$signatureStatus = 'failed'
$smokeStatus = 'not-run'
$smokeDetail = $null
$companionRecord = @()
try {
    & (Join-Path $PSScriptRoot 'verify-wheel-signatures.ps1') -WheelDir $WheelDir `
        -ReportPath (Join-Path $work 'signature-recheck.json') -ExpectedSubject $ExpectedSubject `
        -ExpectedWheelCount $shipped.Count
    if ($LASTEXITCODE -eq 0) { $signatureStatus = 'passed' }

    if ($signatureStatus -eq 'passed') {
        $smokeStatus = 'failed'
        $venv = Join-Path $work 'venv'
        & $python -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw "could not create the smoke-test venv at $venv" }
        $smokePython = Join-Path $venv 'Scripts\python.exe'
        # Companions come from the companion index alone, by exact filename, and their
        # native files must carry valid, timestamped signatures before anything imports
        # them. The signer is recorded rather than pinned: wheels published before the
        # certificate profile changed carry an older subject.
        $companionDir = Join-Path $work 'companions'
        foreach ($pin in $pins) {
            & $smokePython -m pip download --disable-pip-version-check --no-input --no-cache-dir `
                --only-binary=:all: --no-deps --index-url $CompanionIndexUrl --dest $companionDir $pin | Out-Host
            if ($LASTEXITCODE -ne 0) { throw "could not download $pin from $CompanionIndexUrl" }
        }
        $companionWheels = @(if ($pins.Count -gt 0) { Get-ChildItem -LiteralPath $companionDir -Filter '*.whl' -File | Sort-Object Name })
        $prefixes = @($pins | ForEach-Object { ($_ -replace '==', '-') + '-' })
        $strays = @($companionWheels | Where-Object { $name = $_.Name; @($prefixes | Where-Object { $name.StartsWith($_) }).Count -ne 1 })
        if ($companionWheels.Count -ne $pins.Count -or $strays.Count -gt 0) {
            throw "$CompanionIndexUrl returned $($companionWheels.Name -join ', ') for $($pins -join ' ')"
        }
        if ($pins.Count -gt 0) {
            $companionCheck = Join-Path $work 'companion-signatures.json'
            & (Join-Path $PSScriptRoot 'verify-wheel-signatures.ps1') -WheelDir $companionDir `
                -ReportPath $companionCheck -ExpectedWheelCount $pins.Count
            if ($LASTEXITCODE -ne 0) { throw "the companion wheels from $CompanionIndexUrl are not all signed and timestamped" }
            $companionRecord = @((Get-Content -LiteralPath $companionCheck -Raw | ConvertFrom-Json).wheels |
                ForEach-Object { [ordered]@{ filename = $_.filename; sha256 = $_.sha256; signers = @($_.signers.subject | Sort-Object -Unique) } })
        }
        $installArguments = @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-input')
        & $smokePython @installArguments @($wheels | ForEach-Object FullName) @($companionWheels | ForEach-Object FullName)
        if ($LASTEXITCODE -ne 0) { throw 'installing the signed wheel set into a clean venv failed' }
        $smoke = @'
import json, torch, torchaudio, torchvision
assert torch.cuda.is_available(), "CUDA is unavailable"
x = torch.ones((2, 2), device="cuda")
assert float((x + x).sum().cpu()) == 8.0
print(json.dumps({"torch": torch.__version__, "torchaudio": torchaudio.__version__,
                  "torchvision": torchvision.__version__, "cuda": torch.version.cuda,
                  "device": torch.cuda.get_device_name(0)}))
'@
        $output = @(& $smokePython -c $smoke)
        if ($LASTEXITCODE -ne 0) { throw 'the signed-wheel CUDA smoke test failed' }
        $smokeDetail = $output[-1] | ConvertFrom-Json

        $extensionReport = Join-Path $work 'extension-smoke.json'
        & $smokePython (Join-Path $PSScriptRoot 'shared\test\extension_smoke.py') --report $extensionReport torchaudio torchvision | Out-Host
        $extensionExit = $LASTEXITCODE
        if (Test-Path -LiteralPath $extensionReport -PathType Leaf) {
            $checks = (Get-Content -LiteralPath $extensionReport -Raw | ConvertFrom-Json).checks
            $smokeDetail | Add-Member -NotePropertyName extensions -NotePropertyValue $checks
        }
        if ($extensionExit -ne 0) { throw 'the signed-wheel extension smoke test failed' }
        $smokeStatus = 'passed'
    }
}
catch {
    Write-Host "::error title=validate signed wheels::$($_.Exception.Message)"
}
finally {
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}

$status = if ($signatureStatus -eq 'passed' -and $smokeStatus -eq 'passed') { 'passed' } else { 'failed' }
$parent = Split-Path -Parent $ReportPath
if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
[pscustomobject][ordered]@{
    schema_version = 1
    status         = $status
    validated_at   = [DateTimeOffset]::UtcNow.ToString('o')
    runner         = $env:RUNNER_NAME
    signatures     = $signatureStatus
    smoke          = $smokeStatus
    smoke_detail   = $smokeDetail
    companion_pins = @($pins)
    companions     = @($companionRecord)
    wheels         = @($wheels | ForEach-Object {
            [pscustomobject][ordered]@{
                filename = $_.Name
                sha256   = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
            }
        })
} | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $ReportPath -Encoding utf8

if ($status -ne 'passed') { exit 1 }
Write-Host "Validated $($wheels.Count) signed wheel(s): signatures re-verified and CUDA smoke test passed."
exit 0
