# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT

#Requires -Version 5.1
<#
.SYNOPSIS
  GitHub Actions entrypoint for a WoA torchaudio or torchvision wheel cross-compiled on an x64 runner.

.DESCRIPTION
  The cross counterpart of torchaudio\build-pipeline.ps1 and torchvision\build-pipeline.ps1. It
  runs in the same job as torch-cross-build-flow.ps1, after it, and builds against the cuda_embed
  torch wheel that flow left under the logs\WHEEL_OUT_ROOT marker.

  It reads the image's toolchain manifest, points the extension pipeline at the image's x64 ->
  ARM64 MSVC environment, ARM64 CPython, CUDA and vcpkg codec libraries
  (Set-WoaCrossExtensionBuildEnvironment), puts the image's x64 venv for -PythonLabel on PATH,
  and runs the same build-flow.ps1 as the native runners. That flow's cross mode builds against
  a stand-in of the ARM64 torch wheel and checks the extension wheel is win_arm64
  (shared\build\ExtensionCrossBuild.ps1). Every PE file in the result is then checked to be
  ARM64, and the wheel is copied into -OutputDir.

.NOTES
  Exit code: 0 on success, non-zero on failure.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('torchaudio', 'torchvision')][string] $Extension,
    [Parameter(Mandatory)][string] $OutputDir,
    [Parameter(Mandatory)][string] $PythonLabel,
    [string] $ToolchainManifest = 'C:\DevToolKit\woa-cross\toolchain.json'
)

$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($env:CI_PROJECT_DIR)) {
    $env:CI_PROJECT_DIR = if ($env:GITHUB_WORKSPACE) { $env:GITHUB_WORKSPACE } else { (Get-Location).Path }
}
$scratch = if ($env:WOA_SCRATCH) { $env:WOA_SCRATCH } else { Join-Path $env:CI_PROJECT_DIR 'scratch' }

. (Join-Path $PSScriptRoot 'torch\CrossCompile.ps1')
. (Join-Path $PSScriptRoot "$Extension\build-flow.ps1")

try {
    $toolchain = Read-WoaCrossToolchain -Path $ToolchainManifest
    $cell = Get-WoaCrossPythonCell -Toolchain $toolchain -Label $PythonLabel
    Assert-WoaCrossToolchain -Toolchain $toolchain -Cell $cell
    Set-WoaCrossExtensionBuildEnvironment -Toolchain $toolchain -Cell $cell -ScratchDir $scratch
    # The pipeline creates its build venv with `python -m venv`, so this is the interpreter it uses.
    . (Join-Path (Split-Path -Parent $cell.venvPython) 'Activate.ps1')
}
catch {
    Write-Host "::error title=woa $Extension cross build::$($_.Exception.Message)"
    exit 1
}

$rc = switch ($Extension) {
    'torchaudio' { Resolve-BuildFlowExitCode (Invoke-TorchaudioWindowsBuildFlow) }
    'torchvision' { Resolve-BuildFlowExitCode (Invoke-TorchvisionWindowsBuildFlow) }
}
if ($rc -ne 0) {
    Write-Host "::error title=woa $Extension cross build::$Extension build-flow returned $rc"
    exit $rc
}

try {
    $embedDir = Join-Path (Read-WheelOutRootFromLogs) 'cuda_embed_dlls'
    $wheels = @(Get-ChildItem -LiteralPath $embedDir -Filter "$Extension-*-win_arm64.whl" -File -ErrorAction SilentlyContinue)
    if ($wheels.Count -ne 1) {
        throw "Expected one $Extension-*-win_arm64.whl under $embedDir, found $($wheels.Count)"
    }
    Assert-WoaCrossWheelArm64 -WheelPath $wheels[0].FullName -RequiredTorchLib @()
}
catch {
    Write-Host "::error title=woa $Extension cross build::$($_.Exception.Message)"
    exit 1
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
Copy-Item -LiteralPath $wheels[0].FullName -Destination $OutputDir -Force
Write-Host "Staged $Extension wheel -> $(Join-Path $OutputDir $wheels[0].Name)"
exit 0
