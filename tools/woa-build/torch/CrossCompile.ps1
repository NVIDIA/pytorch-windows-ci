# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT

<#
.SYNOPSIS
  Helpers for cross-compiling the win_arm64 torch wheel on an x64 host.

.DESCRIPTION
  The x86 cluster's WoA cross image (win11_vm_image:woa_xc_*) carries an x64-hosted toolchain that
  targets ARM64: VS 2022 BuildTools with the Hostx64\arm64 MSVC, the CUDA x64 host tools overlaid
  with the ARM64 target libraries, ARM64 cuDNN / ARMPL / libuv and, per Python cell, an x64 build
  venv plus that version's ARM64 headers and import library. The image records where all of it
  lives in a toolchain manifest (C:\DevToolKit\woa-cross\toolchain.json).

  torch-cross-build-flow.ps1 runs the native flow (pytorch-windows-build-flow.ps1) unchanged on top
  of these helpers, which supply only what a cross build adds:
    * Read-WoaCrossToolchain / Get-WoaCrossPythonCell / Assert-WoaCrossToolchain - the manifest,
      one Python cell, and a fail-fast check that the paths it names exist, that its CUDA is the
      release the torch wheel's cuda-toolkit pin names, and that its cuDNN is no newer than the
      wheel's cuDNN pin.
    * Invoke-WoaCrossHostTools - SLEEF's mkdisp/mkalias/mkrename and protoc, built for the x64
      host. The main build would otherwise compile them for ARM64 and then fail to run them.
    * Set-WoaCrossBuildEnvironment - PYTORCH_WIN_BUILD_* overrides that point the native flow at
      the manifest's paths, plus the CMake cross-compile variables.
    * Set-WoaCrossExtensionBuildEnvironment - the same for the torchaudio / torchvision pipeline
      (extension-cross-build-flow.ps1).
    * Update-WoaCrossWheelExtensionTag - *-win_amd64.pyd -> *-win_arm64.pyd inside a wheel.
    * Assert-WoaCrossWheelArm64 - every PE file in a wheel targets ARM64.
#>

. (Join-Path $PSScriptRoot '..\shared\env\All.ps1')
. (Join-Path $PSScriptRoot '..\shared\log\Phase.ps1')
. (Join-Path $PSScriptRoot '..\shared\workflow\LoggedExec.ps1')

$Script:WoaCrossMachineArm64 = 0xAA64

function Read-WoaCrossToolchain {
    <#
    .SYNOPSIS
      Load the cross image's toolchain manifest.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string] $Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "WoA cross toolchain manifest not found: $Path (not a win11_vm_image:woa_xc_* runner?)"
    }
    $toolchain = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
    if ($toolchain.schema -ne 1) {
        throw "Unsupported WoA cross toolchain manifest schema '$($toolchain.schema)' in $Path (expected 1)"
    }
    return $toolchain
}

function Get-WoaCrossPythonCell {
    <#
    .SYNOPSIS
      Return the manifest's entry for one Python label (py311 ... py314t).
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] $Toolchain,
        [Parameter(Mandatory)][string] $Label
    )

    $cell = @($Toolchain.pythons | Where-Object { $_.label -eq $Label })
    if ($cell.Count -ne 1) {
        $known = @($Toolchain.pythons | ForEach-Object { $_.label }) -join ', '
        throw "Python cell '$Label' is not in the WoA cross toolchain manifest (it has: $known)"
    }
    return $cell[0]
}

function Assert-WoaCrossToolchain {
    <#
    .SYNOPSIS
      Fail fast when a path the cross build depends on is missing from the image, when the
      image's CUDA is not the release the torch wheel's cuda-toolkit pin names, or when its cuDNN
      is newer than the nvidia-cudnn-cu13 wheel the torch wheel pins.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] $Toolchain,
        [Parameter(Mandatory)] $Cell
    )

    $cudaRoot = $Toolchain.cuda.root
    $cudaMajor = ([string]$Toolchain.cuda.version).Split('.')[0]
    $required = [ordered]@{
        'vcvarsall.bat'                            = $Toolchain.visualStudio.vcvarsall
        'Hostx64\arm64 cl.exe'                     = $Toolchain.visualStudio.crossCl
        "$($Cell.label) x64 build venv"            = $Cell.venvPython
        "$($Cell.label) ARM64 Python.h"            = (Join-Path $Cell.arm64Root 'include\Python.h')
        "$($Cell.label) ARM64 $($Cell.importLib)"  = (Join-Path $Cell.arm64Root "libs\$($Cell.importLib)")
        'CUDA x64 nvcc.exe'                        = (Join-Path $cudaRoot 'bin\nvcc.exe')
        'CUDA ARM64 cudart.lib'                    = (Join-Path $cudaRoot 'lib\arm64\cudart.lib')
        'CUDA ARM64 runtime DLLs'                  = (Join-Path $cudaRoot 'bin\arm64')
        # Not linked by torch; torchvision's delvewheel repair bundles it for GPU JPEG decode.
        'CUDA ARM64 nvJPEG DLL'                    = (Join-Path $cudaRoot "bin\arm64\nvjpeg64_$cudaMajor.dll")
        'CUPTI ARM64 cupti.lib'                    = (Join-Path $Toolchain.cuda.cuptiLibDir 'cupti.lib')
        'cuDNN cudnn.h'                            = (Join-Path $Toolchain.cudnn.includeDir 'cudnn.h')
        'cuDNN ARM64 cudnn.lib'                    = (Join-Path $Toolchain.cudnn.libDir 'cudnn.lib')
        'cuDNN ARM64 runtime DLLs'                 = $Toolchain.cudnn.binDir
        'ARMPL armpl.h'                            = (Join-Path $Toolchain.armpl.root 'include\armpl.h')
        'libuv uv.lib'                             = (Join-Path $Toolchain.libuv.root 'lib\uv.lib')
        'libuv uv.dll'                             = (Join-Path $Toolchain.libuv.root 'bin\uv.dll')
    }

    Write-CiPhase -State 'START' -Phase 'cross_toolchain_preflight' -Detail $Cell.label
    $missing = @($required.Keys | Where-Object { -not (Test-Path -LiteralPath $required[$_]) } |
            ForEach-Object { '{0} ({1})' -f $_, $required[$_] })
    if ($missing.Count -gt 0) {
        Write-CiPhase -State 'FAIL' -Phase 'cross_toolchain_preflight' -Detail ($missing -join '; ')
        throw "WoA cross toolchain is incomplete: $($missing -join '; ')"
    }

    $requirements = [string](Resolve-CiEnv -Name 'PYTORCH_WIN_BUILD_EXTRA_INSTALL_REQUIREMENTS')

    # The torch wheel's CUDA runtime is the cuda-toolkit==<release> wheels it pins, and torch_cpu.dll
    # imports CUPTI by a file name that changes between releases, so an image with any other CUDA
    # release than the pin builds a wheel that only fails once it is installed.
    $ctkPin = [regex]::Match($requirements, 'cuda[-_.]toolkit(?:\[[^\]]*\])?\s*==\s*(\d+\.\d+\.\d+)\s*(?=;|\||$)')
    $ctkImage = [regex]::Match([string]$Toolchain.cuda.version, '^\d+\.\d+\.\d+$')
    if (-not $ctkPin.Success -or -not $ctkImage.Success) {
        $detail = "cuda-toolkit wheel pin '$($ctkPin.Value)', image CUDA '$($Toolchain.cuda.version)'"
        Write-CiPhase -State 'FAIL' -Phase 'cross_toolchain_preflight' -Detail $detail
        throw "Cannot compare the image's CUDA with an exact cuda-toolkit==<major.minor.patch> pin in PYTORCH_WIN_BUILD_EXTRA_INSTALL_REQUIREMENTS ($detail)"
    }
    if ($ctkImage.Value -ne $ctkPin.Groups[1].Value) {
        $detail = "image CUDA $($Toolchain.cuda.version), wheel pin cuda-toolkit==$($ctkPin.Groups[1].Value)"
        Write-CiPhase -State 'FAIL' -Phase 'cross_toolchain_preflight' -Detail $detail
        throw "torch built against the image's CUDA would not load the CUDA wheels it pins ($detail); use an image with CUDA $($ctkPin.Groups[1].Value) or move the pin"
    }

    # torch refuses a runtime cuDNN whose minor is older than the one it was compiled against, and
    # its runtime cuDNN is the nvidia-cudnn-cu13 wheel it pins, so an image with a newer cuDNN than
    # the pin builds a wheel that only fails once it is installed.
    $pin = [regex]::Match($requirements, 'nvidia[-_.]cudnn[-_.]cu\d+\s*(?:==|>=|~=)\s*(\d+)\.(\d+)[^;|]*')
    $image = [regex]::Match([string]$Toolchain.cudnn.version, '^(\d+)\.(\d+)')
    if (-not $pin.Success -or -not $image.Success) {
        $detail = "cuDNN wheel pin '$($pin.Value)', image cuDNN '$($Toolchain.cudnn.version)'"
        Write-CiPhase -State 'FAIL' -Phase 'cross_toolchain_preflight' -Detail $detail
        throw "Cannot compare the image's cuDNN with the nvidia-cudnn-cu13 pin in PYTORCH_WIN_BUILD_EXTRA_INSTALL_REQUIREMENTS ($detail)"
    }
    $pinMajor, $pinMinor = [int]$pin.Groups[1].Value, [int]$pin.Groups[2].Value
    $imageMajor, $imageMinor = [int]$image.Groups[1].Value, [int]$image.Groups[2].Value
    if ($imageMajor -ne $pinMajor -or $imageMinor -gt $pinMinor) {
        $detail = "image cuDNN $($Toolchain.cudnn.version), wheel pin $($pin.Value.Trim())"
        Write-CiPhase -State 'FAIL' -Phase 'cross_toolchain_preflight' -Detail $detail
        throw "torch built against the image's cuDNN would refuse the cuDNN wheel it pins ($detail); use an image with cuDNN $pinMajor.$pinMinor or move the pin"
    }

    Write-CiPhase -State 'PASS' -Phase 'cross_toolchain_preflight' `
        -Detail ('MSVC {0}, CUDA {1}, cuDNN {2}, Python {3}' -f
            $Toolchain.visualStudio.msvc, $Toolchain.cuda.version, $Toolchain.cudnn.version, $Cell.version)
}

function Invoke-WoaCrossHostTools {
    <#
    .SYNOPSIS
      Build SLEEF's mkdisp/mkalias/mkrename and protoc for the x64 host.

    .DESCRIPTION
      The main build generates SLEEF's dispatch sources and the Caffe2 protobuf sources by running
      these tools, and a cross build would compile them for ARM64. They are built here first, in a
      separate cmd process under x64 vcvars, and handed to the main build through
      -DNATIVE_BUILD_DIR and -DCAFFE2_CUSTOM_PROTOC_EXECUTABLE (see Set-WoaCrossBuildEnvironment).

      Returns @{ SleefNativeDir; ProtocExe }.
    #>
    [CmdletBinding()]
    [OutputType([hashtable])]
    param(
        [Parameter(Mandatory)] $Toolchain,
        [Parameter(Mandatory)] $Cell,
        [Parameter(Mandatory)][string] $PytorchRoot,
        [Parameter(Mandatory)][string] $OutDir,
        [Parameter(Mandatory)][string] $LogPath
    )

    $sleefSrc = Join-Path $PytorchRoot 'third_party\sleef'
    $protobufSrc = Join-Path $PytorchRoot 'third_party\protobuf'
    foreach ($src in @($sleefSrc, $protobufSrc)) {
        if (-not (Test-Path -LiteralPath (Join-Path $src 'CMakeLists.txt'))) {
            throw "Host tool source missing: $src\CMakeLists.txt (pytorch submodules not checked out?)"
        }
    }

    $sleefOut = Join-Path $OutDir 'sleef'
    $protobufOut = Join-Path $OutDir 'protobuf'
    foreach ($dir in @($sleefOut, $protobufOut)) {
        if (Test-Path -LiteralPath $dir) {
            Remove-Item -LiteralPath $dir -Recurse -Force
        }
    }
    New-Item -ItemType Directory -Path $OutDir -Force | Out-Null

    # CL, CFLAGS and CXXFLAGS are cleared so none of the target's flags reach the host tools.
    # COMPILER_SUPPORTS_BUILTIN_MATH is SLEEF's gcc/clang __builtin_sqrt probe; it is seeded with
    # the answer MSVC always gives because the probe's failing try_compile can abort the configure.
    $venvScripts = Split-Path -Parent $Cell.venvPython
    $script = Join-Path $OutDir 'build-host-tools.cmd'
    Set-Content -LiteralPath $script -Encoding ascii -Value @(
        '@echo off'
        ('call "{0}" x64 -vcvars_ver={1} >NUL' -f $Toolchain.visualStudio.vcvarsall, $Toolchain.visualStudio.msvc)
        'if errorlevel 1 exit /b 1'
        ('set "PATH={0};%PATH%"' -f $venvScripts)
        'set "CL="'
        'set "CFLAGS="'
        'set "CXXFLAGS="'
        ('cmake -S "{0}" -B "{1}" -G Ninja -DCMAKE_BUILD_TYPE=Release -DSLEEF_BUILD_TESTS=OFF -DSLEEF_BUILD_DFT=OFF -DSLEEF_BUILD_QUAD=OFF -DCOMPILER_SUPPORTS_BUILTIN_MATH=0' -f $sleefSrc, $sleefOut)
        'if errorlevel 1 exit /b 1'
        ('cmake --build "{0}" --target mkdisp mkalias mkrename' -f $sleefOut)
        'if errorlevel 1 exit /b 1'
        ('cmake -S "{0}" -B "{1}" -G Ninja -DCMAKE_BUILD_TYPE=Release -Dprotobuf_BUILD_TESTS=OFF' -f $protobufSrc, $protobufOut)
        'if errorlevel 1 exit /b 1'
        ('cmake --build "{0}" --target protoc' -f $protobufOut)
        'if errorlevel 1 exit /b 1'
        'exit /b 0'
    )

    Write-CiPhase -State 'START' -Phase 'cross_host_tools' -Detail $OutDir
    try {
        Invoke-CmdLogged -Command ('call "{0}"' -f $script) -LogPath $LogPath -WorkingDirectory $PytorchRoot `
            -FailureMessage 'x64 host tool build (SLEEF, protoc) failed'
    }
    catch {
        Write-CiPhase -State 'FAIL' -Phase 'cross_host_tools' -Detail $_.Exception.Message
        throw
    }

    $sleefBin = Join-Path $sleefOut 'bin'
    foreach ($tool in @('mkdisp', 'mkalias', 'mkrename')) {
        $exe = Join-Path $sleefBin "$tool.exe"
        if (-not (Test-Path -LiteralPath $exe)) {
            throw "SLEEF host tool was not produced: $exe"
        }
        # SLEEF imports each host tool as <NATIVE_BUILD_DIR>/bin/<name> with no extension, and ninja
        # stops with "missing and no known rule to make it" unless that exact name exists.
        Copy-Item -LiteralPath $exe -Destination (Join-Path $sleefBin $tool) -Force
    }
    $protoc = Join-Path $protobufOut 'protoc.exe'
    if (-not (Test-Path -LiteralPath $protoc)) {
        throw "x64 protoc was not produced: $protoc"
    }
    Write-CiPhase -State 'PASS' -Phase 'cross_host_tools' -Detail "sleef=$sleefOut protoc=$protoc"

    return @{ SleefNativeDir = $sleefOut; ProtocExe = $protoc }
}

function New-WoaCrossVcvarsWrapper {
    <#
    .SYNOPSIS
      Write a one-line batch file that enters the image's x64 -> ARM64 MSVC environment.

    .DESCRIPTION
      Import-WindowsVcvarsFromBatch imports a bare vcvars batch file, but the cross environment
      needs vcvarsall's x64_arm64 argument and the image's pinned toolset. Returns the path.
    #>
    [CmdletBinding()]
    [OutputType([string])]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute(
        'PSUseShouldProcessForStateChangingFunctions', '',
        Justification = 'Writes a scratch file for the build in this job; -WhatIf would be noise.')]
    param(
        [Parameter(Mandatory)] $Toolchain,
        [Parameter(Mandatory)][string] $ScratchDir
    )

    New-Item -ItemType Directory -Path $ScratchDir -Force | Out-Null
    $wrapper = Join-Path $ScratchDir 'vcvars-x64_arm64.bat'
    Set-Content -LiteralPath $wrapper -Encoding ascii `
        -Value ('@call "{0}" x64_arm64 -vcvars_ver={1}' -f $Toolchain.visualStudio.vcvarsall, $Toolchain.visualStudio.msvc)
    return $wrapper
}

function Set-WoaCrossBuildEnvironment {
    <#
    .SYNOPSIS
      Point the native build flow at the cross image's toolchain and set the CMake cross variables.

    .DESCRIPTION
      Everything here is a process env var read by pytorch-windows-build-flow.ps1,
      Initialize-PytorchWindowsCompilerAndBuildEnvironment or PyTorch's own build, so the native
      flow needs no cross-specific branches. Build feature toggles (USE_MKLDNN, BUILD_TEST,
      USE_DISTRIBUTED, ...) are left to the native defaults and the caller's env.
    #>
    [CmdletBinding()]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute(
        'PSUseShouldProcessForStateChangingFunctions', '',
        Justification = 'Sets process env vars for the build in this job; -WhatIf would be noise.')]
    param(
        [Parameter(Mandatory)] $Toolchain,
        [Parameter(Mandatory)] $Cell,
        [Parameter(Mandatory)][hashtable] $HostTools,
        [Parameter(Mandatory)][string] $ScratchDir
    )

    Write-CiPhase -State 'START' -Phase 'cross_build_env' -Detail $Cell.label

    $vcvarsWrapper = New-WoaCrossVcvarsWrapper -Toolchain $Toolchain -ScratchDir $ScratchDir
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_VCVARS_BAT' -Value $vcvarsWrapper | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_VENV_ACTIVATE' -Value (Join-Path (Split-Path -Parent $Cell.venvPython) 'Activate.ps1') | Out-Null

    $cudaRoot = $Toolchain.cuda.root.TrimEnd('\')
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_CUDA_PATH' -Value $cudaRoot | Out-Null
    # The image unpacks the cuDNN redist as-is (include, lib\arm64, bin\arm64), unlike the native
    # runners' versioned include\<cuda>, lib\<cuda>\arm64 layout.
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_CUDNN_ROOT' -Value $Toolchain.cudnn.root | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_CUDNN_INCLUDE_DIR' -Value $Toolchain.cudnn.includeDir | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_CUDNN_LIB_DIR' -Value $Toolchain.cudnn.libDir | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_CUDNN_BIN_DIR' -Value $Toolchain.cudnn.binDir | Out-Null
    $armplRoot = $Toolchain.armpl.root.TrimEnd('\')
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_APL_INCLUDE_DIR' -Value (Join-Path $armplRoot 'include') | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_APL_LIB_DIR' -Value (Join-Path $armplRoot 'lib') | Out-Null
    # FindAPL.cmake searches under ARMPL_DIR, which the native runners get from the ARMPL MSI. The
    # image only unpacks the MSI (an x64 host cannot install it), so nothing set it there.
    Set-CiEnv -Name 'ARMPL_DIR' -Value $armplRoot | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_LIBUV_ROOT' -Value $Toolchain.libuv.root | Out-Null

    Set-CiEnv -Name 'CMAKE_SYSTEM_NAME' -Value 'Windows' | Out-Null
    Set-CiEnv -Name 'CMAKE_SYSTEM_PROCESSOR' -Value 'ARM64' | Out-Null

    # CMake runs the x64 venv interpreter, but must compile and link against the ARM64 headers and
    # import library. Set both as env and as -D cache entries below, the combination proven in the
    # cross reference build.
    $pyRoot = $Cell.arm64Root.TrimEnd('\')
    $pyInclude = Join-Path $pyRoot 'include'
    $pyLibrary = Join-Path $pyRoot "libs\$($Cell.importLib)"
    foreach ($prefix in @('Python', 'Python3')) {
        Set-CiEnv -Name "${prefix}_EXECUTABLE" -Value $Cell.venvPython | Out-Null
        Set-CiEnv -Name "${prefix}_INCLUDE_DIR" -Value $pyInclude | Out-Null
        Set-CiEnv -Name "${prefix}_INCLUDE_DIRS" -Value $pyInclude | Out-Null
        Set-CiEnv -Name "${prefix}_LIBRARY" -Value $pyLibrary | Out-Null
    }

    # FindAPL.cmake probes cblas_sdot with a try_run, which aborts the configure when cross-compiling
    # unless the result is already known; 0 is what the probe returns on the target. BLAS_ABI.cmake
    # reads the value it goes on to use from PYTORCH_BLAS_USE_CBLAS_DOT, so the two must agree.
    Set-CiEnv -Name 'BLAS_USE_CBLAS_DOT_EXITCODE' -Value '0' | Out-Null
    Set-CiEnv -Name 'PYTORCH_BLAS_USE_CBLAS_DOT' -Value 'ON' | Out-Null
    # mimalloc 2.5.4 detects a big-endian target with a try_run of a program that returns the
    # first byte of the int 1, which is 1 on little-endian ARM64 (MI_BIG_ENDIAN stays off).
    Set-CiEnv -Name 'MI_BIG_ENDIAN_EXITCODE' -Value '1' | Out-Null

    # The CUDA find modules probe lib\x64, lib64 and lib, not the per-arch ARM64 directories.
    Add-EnvPathSegment -Name 'CMAKE_LIBRARY_PATH' -Segment @(
        (Join-Path $cudaRoot 'lib\arm64'),
        $Toolchain.cuda.cuptiLibDir
    ) | Out-Null

    # The native WoA wheel builds without these; PyTorch would otherwise pick their defaults from
    # the x64 host.
    foreach ($name in @('USE_XNNPACK', 'USE_NNPACK', 'USE_PYTORCH_QNNPACK')) {
        if ([string]::IsNullOrWhiteSpace((Resolve-CiEnv -Name $name))) {
            Set-CiEnv -Name $name -Value '0' | Out-Null
        }
    }

    # CMAKE_ARGS is split with shlex by the build backend, hence forward slashes and quoted values.
    # NATIVE_BUILD_DIR, CAFFE2_CUSTOM_PROTOC_EXECUTABLE and CUDA_TOOLKIT_ROOT_DIR are cache
    # variables, so they only work as -D. FindCUDA skips its own CUDA_TOOLKIT_ROOT_DIR search when
    # cross-compiling, and its fallback only knows Linux target triplets. FindCUDNN.cmake searches
    # the cuDNN root's lib/x64 before CUDNN_LIB_DIR, so it would take an x64 cudnn.lib there over
    # the ARM64 one; a preset CUDNN_LIBRARY_PATH skips that search.
    $toCMake = { param([string] $Path) $Path.TrimEnd('\') -replace '\\', '/' }
    $pyCMake = & $toCMake $pyRoot
    $crossArgs = @(
        "-DPYTHON_INCLUDE_DIR='$pyCMake/include'"
        "-DPYTHON_LIBRARY='$pyCMake/libs/$($Cell.importLib)'"
        "-DPython_INCLUDE_DIR='$pyCMake/include'"
        "-DPython_LIBRARY='$pyCMake/libs/$($Cell.importLib)'"
        "-DPython3_INCLUDE_DIR='$pyCMake/include'"
        "-DPython3_LIBRARY='$pyCMake/libs/$($Cell.importLib)'"
        ("-DNATIVE_BUILD_DIR='{0}'" -f (& $toCMake $HostTools.SleefNativeDir))
        ("-DCAFFE2_CUSTOM_PROTOC_EXECUTABLE='{0}'" -f (& $toCMake $HostTools.ProtocExe))
        ("-DCUDA_TOOLKIT_ROOT_DIR='{0}'" -f (& $toCMake $cudaRoot))
        ("-DCUDNN_LIBRARY_PATH='{0}/cudnn.lib'" -f (& $toCMake $Toolchain.cudnn.libDir))
    )
    $cmakeArgs = Resolve-CiEnv -Name 'PYTORCH_WIN_BUILD_CMAKE_ARGS'
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_CMAKE_ARGS' -Value ((@($cmakeArgs) + $crossArgs) -join ' ').Trim() | Out-Null

    Write-CiPhase -State 'PASS' -Phase 'cross_build_env' -Detail "vcvars=$vcvarsWrapper"
}

function Set-WoaCrossExtensionBuildEnvironment {
    <#
    .SYNOPSIS
      Point the torchaudio / torchvision pipeline (Invoke-PytorchExtensionBuild) at the cross
      image's toolchain.

    .DESCRIPTION
      Setting PYTORCH_WIN_EXTENSION_CROSS_PYTHON_ROOT is what switches that pipeline into its cross
      mode: it builds against a stand-in of the ARM64 torch wheel instead of installing it, and
      checks the extension wheel is win_arm64 before torchvision's delvewheel repair.

      delvewheel only bundles a DLL whose machine type matches the wheel's platform tag, and this
      host's PATH and System32 hold x64 copies, so the ARM64 nvJPEG and MSVC runtime directories
      are named for it explicitly. The native runners find both on PATH and in System32.
    #>
    [CmdletBinding()]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute(
        'PSUseShouldProcessForStateChangingFunctions', '',
        Justification = 'Sets process env vars for the build in this job; -WhatIf would be noise.')]
    param(
        [Parameter(Mandatory)] $Toolchain,
        [Parameter(Mandatory)] $Cell,
        [Parameter(Mandatory)][string] $ScratchDir
    )

    Write-CiPhase -State 'START' -Phase 'cross_extension_env' -Detail $Cell.label

    $vcpkgInstalled = [string]$Toolchain.vcpkg.installedRoot
    if ([string]::IsNullOrWhiteSpace($vcpkgInstalled) -or -not (Test-Path -LiteralPath (Join-Path $vcpkgInstalled 'include\jpeglib.h'))) {
        throw "WoA cross toolchain has no vcpkg codec tree (vcpkg.installedRoot='$vcpkgInstalled'); torchvision needs an image built with its codecs"
    }
    $cudaRoot = $Toolchain.cuda.root.TrimEnd('\')
    $nvjpegDir = Join-Path $cudaRoot 'bin\arm64'

    $crtPattern = Join-Path $Toolchain.visualStudio.installPath 'VC\Redist\MSVC\*\arm64\Microsoft.VC*.CRT'
    $crtDirs = @(
        Get-ChildItem -Path $crtPattern -Directory -ErrorAction SilentlyContinue |
            Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'msvcp140.dll') } |
            Sort-Object -Descending -Property @{ Expression = {
                    $version = $null
                    if ([version]::TryParse($_.Parent.Parent.Name, [ref]$version)) { $version } else { [version]'0.0' }
                } }
    )
    if ($crtDirs.Count -lt 1) {
        throw "No ARM64 MSVC runtime redist (msvcp140.dll) matches $crtPattern"
    }

    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_VCVARS_BAT' -Value (New-WoaCrossVcvarsWrapper -Toolchain $Toolchain -ScratchDir $ScratchDir) | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_BUILD_CUDA_PATH' -Value $cudaRoot | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_EXTENSION_CROSS_PYTHON_ROOT' -Value $Cell.arm64Root.TrimEnd('\') | Out-Null
    Set-CiEnv -Name 'PYTORCH_WIN_EXTENSION_CROSS_PYTHON_LIB' -Value $Cell.importLib | Out-Null
    Set-CiEnv -Name 'TORCHVISION_WIN_VCPKG_INSTALLED' -Value $vcpkgInstalled | Out-Null
    Set-CiEnv -Name 'TORCHVISION_WIN_DELVEWHEEL_ADD_PATH' -Value (@($nvjpegDir, $crtDirs[0].FullName) -join ';') | Out-Null

    Write-CiPhase -State 'PASS' -Phase 'cross_extension_env' `
        -Detail "vcpkg=$vcpkgInstalled crt=$($crtDirs[0].FullName)"
}

function Update-WoaCrossWheelExtensionTag {
    <#
    .SYNOPSIS
      Rename the wheel's *-win_amd64.pyd extension modules to *-win_arm64.pyd, in place.

    .DESCRIPTION
      Python_add_library(... WITH_SOABI) takes the SOABI from the only interpreter CMake can run,
      the x64 host's, so torch._C is written as _C.cp3XY-win_amd64.pyd inside a win_arm64 wheel.
      An ARM64 interpreter matches extension modules by filename, never finds it, and 'import
      torch' fails. The entries are renamed in the zip and their RECORD lines rewritten (a rename
      leaves the hash and size unchanged), which avoids recompressing the whole wheel.

      Fails first unless the wheel is tagged win_arm64 in both its filename and every Tag: line of
      its *.dist-info/WHEEL, since installers read the platform from either.

    .PARAMETER RequiredEntry
      Regex for a wheel entry that must exist after the rename. Empty skips the check, for the
      extension wheels, whose stable-ABI modules carry no tag to rename. The default also accepts
      an untagged torch/_C.pyd: CPython before 3.13 has no SOABI on Windows, so py311/py312 builds
      name it that way, and an untagged module loads on any architecture.
    #>
    [CmdletBinding()]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute(
        'PSUseShouldProcessForStateChangingFunctions', '',
        Justification = 'Rewrites a wheel this job just built; -WhatIf would be noise.')]
    param(
        [Parameter(Mandatory)][string] $WheelPath,
        [string] $RequiredEntry = '^torch/_C(\.cp\d+t?-win_arm64)?\.pyd$'
    )

    if ([System.IO.Path]::GetFileName($WheelPath) -notmatch '-win_arm64\.whl$') {
        throw "Not a win_arm64 wheel: $WheelPath"
    }
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem

    Write-CiPhase -State 'START' -Phase 'cross_wheel_pyd_retag' -Detail $WheelPath
    $zip = [System.IO.Compression.ZipFile]::Open($WheelPath, [System.IO.Compression.ZipArchiveMode]::Update)
    try {
        $records = @($zip.Entries | Where-Object { $_.FullName -match '^[^/]+\.dist-info/RECORD$' })
        if ($records.Count -ne 1) {
            throw "Expected one *.dist-info/RECORD in $WheelPath, found $($records.Count)"
        }
        $wheelInfo = @($zip.Entries | Where-Object { $_.FullName -match '^[^/]+\.dist-info/WHEEL$' })
        if ($wheelInfo.Count -ne 1) {
            throw "Expected one *.dist-info/WHEEL in $WheelPath, found $($wheelInfo.Count)"
        }
        $reader = New-Object System.IO.StreamReader($wheelInfo[0].Open())
        try { $tags = @(($reader.ReadToEnd() -split "`r?`n") -match '^Tag:' | ForEach-Object { ($_ -replace '^Tag:', '').Trim() }) }
        finally { $reader.Dispose() }
        $badTags = @($tags | Where-Object { $_ -notmatch '-win_arm64$' })
        if ($tags.Count -eq 0 -or $badTags.Count -gt 0) {
            Write-CiPhase -State 'FAIL' -Phase 'cross_wheel_pyd_retag' -Detail "WHEEL tags: $($tags -join ', ')"
            throw "Wheel $WheelPath is not tagged win_arm64 in its WHEEL metadata (Tag: $($tags -join ', '))"
        }
        $renames = [ordered]@{}
        foreach ($entry in @($zip.Entries | Where-Object { $_.FullName -match '-win_amd64\.pyd$' })) {
            $newName = $entry.FullName -replace '-win_amd64\.pyd$', '-win_arm64.pyd'
            $newEntry = $zip.CreateEntry($newName, [System.IO.Compression.CompressionLevel]::Optimal)
            $newEntry.LastWriteTime = $entry.LastWriteTime
            $in = $entry.Open()
            try {
                $out = $newEntry.Open()
                try { $in.CopyTo($out) } finally { $out.Dispose() }
            }
            finally { $in.Dispose() }
            $entry.Delete()
            $renames[$entry.FullName] = $newName
            Write-Host "  retag $($entry.FullName) -> $newName"
        }

        if ($renames.Count -gt 0) {
            $record = $records[0]
            $reader = New-Object System.IO.StreamReader($record.Open())
            try { $lines = $reader.ReadToEnd() -split "`r?`n" } finally { $reader.Dispose() }
            $lines = @($lines | ForEach-Object {
                    $path = ($_ -split ',', 2)[0]
                    if ($renames.Contains($path)) { $renames[$path] + $_.Substring($path.Length) } else { $_ }
                })
            $stream = $record.Open()
            try {
                $stream.SetLength(0)
                $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes(($lines -join "`n").TrimEnd("`n") + "`n")
                $stream.Write($bytes, 0, $bytes.Length)
            }
            finally { $stream.Dispose() }
        }

        $names = @($zip.Entries | ForEach-Object { $_.FullName })
    }
    finally { $zip.Dispose() }

    $stillHost = @($names | Where-Object { $_ -match '-win_amd64\.pyd$' })
    $required = @(if ($RequiredEntry) { $names | Where-Object { $_ -match $RequiredEntry } })
    if ($stillHost.Count -gt 0 -or ($RequiredEntry -and $required.Count -ne 1)) {
        Write-CiPhase -State 'FAIL' -Phase 'cross_wheel_pyd_retag' -Detail "required=$($required -join ',') host-tagged=$($stillHost -join ',')"
        throw "Wheel $WheelPath still has win_amd64 extension modules or no single entry matching '$RequiredEntry'"
    }
    Write-CiPhase -State 'PASS' -Phase 'cross_wheel_pyd_retag' -Detail "renamed=$($renames.Count) required=$($required -join ',')"
}

function Get-WoaCrossPeMachine {
    <#
    .SYNOPSIS
      COFF machine type of the PE image at the start of a stream, or $null if it is not one.
    #>
    [CmdletBinding()]
    [OutputType([int])]
    param([Parameter(Mandatory)][System.IO.Stream] $Stream)

    $buffer = New-Object byte[] 4096
    $read = 0
    while ($read -lt $buffer.Length) {
        $n = $Stream.Read($buffer, $read, $buffer.Length - $read)
        if ($n -le 0) { break }
        $read += $n
    }
    if ($read -lt 0x40 -or $buffer[0] -ne 0x4D -or $buffer[1] -ne 0x5A) { return $null }
    $peOffset = [System.BitConverter]::ToInt32($buffer, 0x3C)
    if ($peOffset -lt 0 -or ($peOffset + 6) -gt $read) { return $null }
    if ($buffer[$peOffset] -ne 0x50 -or $buffer[$peOffset + 1] -ne 0x45 -or
        $buffer[$peOffset + 2] -ne 0 -or $buffer[$peOffset + 3] -ne 0) { return $null }
    return [int][System.BitConverter]::ToUInt16($buffer, $peOffset + 4)
}

function Assert-WoaCrossWheelArm64 {
    <#
    .SYNOPSIS
      Fail unless every .dll/.pyd/.exe in the wheel is an ARM64 image and torch/lib has the
      DLLs the wheel must carry itself (libuv's uv.dll; CUDA comes from the nvidia-* wheels).

    .DESCRIPTION
      An x64 DLL passes every check on an x64 builder and only fails at import on the ARM64 tester
      (WinError 126), so the wheel is audited here instead.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string] $WheelPath,
        [string[]] $RequiredTorchLib = @('uv.dll')
    )

    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem

    Write-CiPhase -State 'START' -Phase 'cross_wheel_arm64_audit' -Detail $WheelPath
    $wrong = New-Object System.Collections.Generic.List[string]
    $checked = 0
    $zip = [System.IO.Compression.ZipFile]::OpenRead($WheelPath)
    try {
        foreach ($entry in $zip.Entries) {
            if ($entry.FullName -notmatch '\.(dll|pyd|exe)$') { continue }
            $stream = $entry.Open()
            try { $machine = Get-WoaCrossPeMachine -Stream $stream } finally { $stream.Dispose() }
            $checked++
            if ($machine -ne $Script:WoaCrossMachineArm64) {
                $what = if ($null -eq $machine) { 'not a PE image' } else { 'machine 0x{0:X4}' -f $machine }
                $wrong.Add("$($entry.FullName) ($what)") | Out-Null
            }
        }
        $torchLib = @($zip.Entries | Where-Object { $_.FullName -match '^torch/lib/[^/]+$' } |
                ForEach-Object { $_.Name })
    }
    finally { $zip.Dispose() }

    $missing = @($RequiredTorchLib | Where-Object { $pattern = $_; -not @($torchLib | Where-Object { $_ -like $pattern }).Count })
    if ($wrong.Count -gt 0 -or $missing.Count -gt 0 -or $checked -eq 0) {
        $detail = "checked=$checked non-arm64=$($wrong.Count) missing=$($missing -join ',')"
        Write-CiPhase -State 'FAIL' -Phase 'cross_wheel_arm64_audit' -Detail $detail
        $wrong | Select-Object -First 25 | ForEach-Object { Write-Host "  not ARM64: $_" }
        throw "Cross-built wheel failed the ARM64 audit ($detail): $WheelPath"
    }
    Write-CiPhase -State 'PASS' -Phase 'cross_wheel_arm64_audit' -Detail "checked=$checked PE file(s), all ARM64"
}
