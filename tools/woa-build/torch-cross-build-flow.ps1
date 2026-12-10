# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT

#Requires -Version 5.1
<#
.SYNOPSIS
  GitHub Actions entrypoint for the WoA torch wheel cross-compiled on an x64 runner.

.DESCRIPTION
  The cross counterpart of torch-build-flow.ps1, for runners booted from the x86 cluster's WoA
  cross image (win11_vm_image:woa_xc_*). It reads the image's toolchain manifest, installs the WoA
  build requirements into the image's x64 venv for -PythonLabel, builds the x64 host tools, points
  the PYTORCH_WIN_BUILD_* knobs at the image's ARM64 libraries (torch\CrossCompile.ps1), and then
  runs the same pytorch-windows-build-flow.ps1 as the native runners. That flow stages libuv's
  uv.dll into the cuda_embed wheel and checks that it takes CUDA, cuDNN and CUPTI from the
  nvidia-* wheels.

  Two steps follow that only a cross build needs: the extension modules are renamed from the x64
  host's win_amd64 tag to win_arm64, and every PE file in the wheel is checked to be ARM64, so an
  x64 DLL cannot reach the ARM64 testers.

  The distributable cuda_embed torch wheel is copied into -OutputDir, as in torch-build-flow.ps1.
  extension-cross-build-flow.ps1 then builds torchaudio and torchvision against it in the same job.

.NOTES
  Exit code: 0 on success, non-zero on failure.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string] $PytorchRoot,
    [Parameter(Mandatory)][string] $OutputDir,
    [Parameter(Mandatory)][string] $PythonLabel,
    [string] $ToolchainManifest = 'C:\DevToolKit\woa-cross\toolchain.json'
)

$ErrorActionPreference = 'Stop'

# --- env contract for the vendored flow (as in torch-build-flow.ps1) --------
if ([string]::IsNullOrWhiteSpace($env:CI_PROJECT_DIR)) {
    $env:CI_PROJECT_DIR = if ($env:GITHUB_WORKSPACE) { $env:GITHUB_WORKSPACE } else { (Get-Location).Path }
}
$env:CHECKOUT_ROOT = $PytorchRoot
if ($env:TORCH_CUDA_ARCH_LIST) { $env:PYTORCH_WIN_BUILD_TORCH_CUDA_ARCH_LIST = $env:TORCH_CUDA_ARCH_LIST }
$scratch = if ($env:WOA_SCRATCH) { $env:WOA_SCRATCH } else { Join-Path $env:CI_PROJECT_DIR 'scratch' }
if ([string]::IsNullOrWhiteSpace($env:PYTORCH_WIN_BUILD_WHEEL_OUT_DIR)) {
    $env:PYTORCH_WIN_BUILD_WHEEL_OUT_DIR = (Join-Path $scratch 'wheels')
}
$logsDir = Join-Path $env:CI_PROJECT_DIR 'logs'

. (Join-Path $PSScriptRoot 'pytorch-windows-build-flow.ps1')
. (Join-Path $PSScriptRoot 'torch\CrossCompile.ps1')

# --- cross toolchain, venv requirements, host tools, build env ---------------
try {
    $toolchain = Read-WoaCrossToolchain -Path $ToolchainManifest
    $cell = Get-WoaCrossPythonCell -Toolchain $toolchain -Label $PythonLabel
    Assert-WoaCrossToolchain -Toolchain $toolchain -Cell $cell

    # The same build dependency set woa-create-venv installs on the native runners. The image's venv
    # is used as-is because the runner VM is discarded after the job.
    # The job sets DISTUTILS_USE_SDK=1, so setuptools takes cl.exe from PATH instead of locating MSVC
    # itself; an sdist with no wheel for this interpreter (psutil on cp315t) needs x64 vcvars loaded.
    $requirements = Join-Path $PSScriptRoot 'shared\requirements'
    Write-CiPhase -State 'START' -Phase 'cross_venv_requirements' -Detail $cell.venvPython
    Invoke-CmdLogged -LogPath (Join-Path $logsDir 'cross-venv-requirements.log') `
        -FailureMessage "pip install of the WoA build requirements into $($cell.venvPython) failed" `
        -Command ('call "{0}" x64 -vcvars_ver={1} >NUL && "{2}" -m pip install --disable-pip-version-check --no-warn-script-location -r "{3}" -r "{4}"' -f
            $toolchain.visualStudio.vcvarsall, $toolchain.visualStudio.msvc, $cell.venvPython,
            (Join-Path $requirements 'woa-base.txt'), (Join-Path $requirements 'woa-build.txt'))
    Write-CiPhase -State 'PASS' -Phase 'cross_venv_requirements'

    $hostTools = Invoke-WoaCrossHostTools -Toolchain $toolchain -Cell $cell -PytorchRoot $PytorchRoot `
        -OutDir (Join-Path $scratch 'host-tools') -LogPath (Join-Path $logsDir 'cross-host-tools.log')
    Set-WoaCrossBuildEnvironment -Toolchain $toolchain -Cell $cell -HostTools $hostTools -ScratchDir $scratch
}
catch {
    Write-Host "::error title=woa cross build::$($_.Exception.Message)"
    exit 1
}

# --- run the vendored flow in-process ---------------------------------------
$rc = Resolve-BuildFlowExitCode (Invoke-PytorchWindowsBuildFlow)
if ($rc -ne 0) {
    Write-Host "::error title=woa cross build::pytorch-windows-build-flow returned $rc"
    exit $rc
}

# --- retag, audit, and collect the cuda_embed torch wheel --------------------
try {
    $wheelRoot = Read-WheelOutRootFromLogs
    $vanilla = Get-PrimaryTorchWheelPath -WheelOutRoot $wheelRoot
    $embed = Get-CudaEmbeddedTorchWheelPath -WheelOutRoot $wheelRoot
    foreach ($wheel in @($vanilla, $embed)) {
        Update-WoaCrossWheelExtensionTag -WheelPath $wheel
    }
    Assert-WoaCrossWheelArm64 -WheelPath $embed
}
catch {
    Write-Host "::error title=woa cross build::$($_.Exception.Message)"
    exit 1
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
Copy-Item -LiteralPath $embed -Destination $OutputDir -Force
Write-Host "Staged cuda_embed torch wheel -> $(Join-Path $OutputDir (Split-Path -Leaf $embed))"
exit 0
