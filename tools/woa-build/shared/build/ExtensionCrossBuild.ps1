# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT

<#
.SYNOPSIS
  Cross mode of the extension pipeline: build torchaudio / torchvision for win_arm64 on an x64 host.

.DESCRIPTION
  Invoke-PytorchExtensionBuild runs in cross mode when PYTORCH_WIN_EXTENSION_CROSS_PYTHON_ROOT names
  the ARM64 CPython root (Set-WoaCrossExtensionBuildEnvironment in torch\CrossCompile.ps1 sets it).
  Two pipeline steps change:
    * Initialize-ExtensionCrossTorchShim replaces `pip install` of the torch wheel. Both setup.py
      files import torch, and the x64 build interpreter cannot import the win_arm64 wheel, so
      torch_build_shim.py unpacks its headers, import libraries and pure-Python modules into a
      stand-in that goes first on PYTHONPATH.
    * Update-ExtensionCrossWheelTag runs after pip wheel, before any post-wheel hook, and checks
      the wheel is tagged win_arm64: delvewheel picks the DLL architecture it bundles from that tag.
#>

. (Join-Path $PSScriptRoot '..' 'env' 'All.ps1')
. (Join-Path $PSScriptRoot '..' '..' 'torch' 'CrossCompile.ps1')

function Get-ExtensionCrossPythonRoot {
    <#
    .SYNOPSIS
      ARM64 CPython root for a cross build, or an empty string on a native build.
    #>
    [CmdletBinding()]
    [OutputType([string])]
    param()

    return [string](Resolve-CiEnv -Name 'PYTORCH_WIN_EXTENSION_CROSS_PYTHON_ROOT')
}

function Initialize-ExtensionCrossTorchShim {
    <#
    .SYNOPSIS
      Unpack the ARM64 torch wheel into a build-time stand-in and put it first on PYTHONPATH.

    .PARAMETER TorchWheelPath
      The cuda_embed torch wheel the extension links against.

    .PARAMETER OutputDir
      Directory to create for the stand-in (torch\ goes under it).

    .PARAMETER PythonRoot
      ARM64 CPython root; its libs\ import libraries are staged into the stand-in's torch\lib.
    #>
    [CmdletBinding()]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute(
        'PSUseShouldProcessForStateChangingFunctions', '',
        Justification = 'Creates a scratch directory and sets PYTHONPATH for this job; -WhatIf would be noise.')]
    param(
        [Parameter(Mandatory)][string] $TorchWheelPath,
        [Parameter(Mandatory)][string] $OutputDir,
        [Parameter(Mandatory)][string] $PythonRoot
    )

    $importLib = Assert-RequiredCiEnv -Name 'PYTORCH_WIN_EXTENSION_CROSS_PYTHON_LIB'
    python (Join-Path $PSScriptRoot 'torch_build_shim.py') `
        --wheel $TorchWheelPath `
        --output $OutputDir `
        --python-libs (Join-Path $PythonRoot 'libs') `
        --python-lib $importLib | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "torch_build_shim.py failed with exit $LASTEXITCODE"
    }
    Add-EnvPathSegment -Name 'PYTHONPATH' -Segment $OutputDir | Out-Null
}

function Update-ExtensionCrossWheelTag {
    <#
    .SYNOPSIS
      Check the extension wheel this job just built is tagged win_arm64, and rename any extension
      module in it that still carries the x64 build interpreter's tag.

    .DESCRIPTION
      setuptools takes the wheel's platform from VSCMD_ARG_TGT_ARCH, which the x64 -> ARM64 vcvars
      environment sets to arm64, so a win_amd64 wheel means the build ran outside that environment.
      Module filenames still come from the x64 interpreter's EXT_SUFFIX.

    .PARAMETER WheelDir
      Directory pip wheel wrote into.

    .PARAMETER PackageName
      Wheel-name prefix (torchaudio, torchvision).
    #>
    [CmdletBinding()]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute(
        'PSUseShouldProcessForStateChangingFunctions', '',
        Justification = 'Rewrites a wheel this job just built; -WhatIf would be noise.')]
    param(
        [Parameter(Mandatory)][string] $WheelDir,
        [Parameter(Mandatory)][string] $PackageName
    )

    $built = @(Get-ChildItem -LiteralPath $WheelDir -Filter "$PackageName-*.whl" -File -ErrorAction SilentlyContinue)
    if ($built.Count -ne 1) {
        throw "Expected one $PackageName-*.whl under $WheelDir, found $($built.Count)"
    }
    if ($built[0].Name -notmatch '-win_arm64\.whl$') {
        throw "$($built[0].Name) is not tagged win_arm64; was it built outside the x64 -> ARM64 vcvars environment?"
    }
    # Stable-ABI modules are plain *.pyd; any version-specific one still carries the host's tag.
    Update-WoaCrossWheelExtensionTag -WheelPath $built[0].FullName -RequiredEntry ''
}
