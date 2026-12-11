# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT

#
# Build toolchain defaults — CUDA/cuDNN/APL/libuv roots and the MSVC vcvars entry-points used by
# Initialize-PytorchWindowsCompilerAndBuildEnvironment / ImportVcvars / the test shard.
#
# Every key here is owned by Defaults.ps1 and merged into $Script:CiDefaultsTable. Each key MUST
# be unique across all defaults/*.psd1 files; conflicts are detected at load time and throw.
#

# WoA-on-GitHub site defaults (see docs/woa-ci-plan.md section 10). These MUST match the
# preinstalled toolchain on the `woa-arm64` runners; the composite action
# `woa-preflight-build` asserts the key paths exist before any build runs. Every
# value is overridable via the matching PYTORCH_WIN_BUILD_* env var (the workflow /
# entrypoints translate WOA_* into these), so a runner whose layout differs can be
# accommodated without editing this file.
@{
    Domain   = 'BuildToolchain'
    Defaults = @{
        # VS 2026 BuildTools. Its install root is major version 18 (not the '2026' year folder
        # 2022 and earlier used) and it no longer sits under the '(x86)' Program Files prefix.
        #
        # vcvarsall.bat path used by callers that pick the architecture themselves
        # (the test shard imports arm64 via VcvarsAllBat + VcvarsArch).
        VcvarsAllBat    = 'C:\Program Files\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvarsall.bat'
        VcvarsArch      = 'arm64'
        # Direct vcvarsarm64.bat used by Initialize-PytorchWindowsCompilerAndBuildEnvironment.
        VcvarsBat       = 'C:\Program Files\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvarsarm64.bat'

        # CUDA 13.5 + cuDNN 9.28 on C: (single-drive runners). These are the install paths
        # each woa-arm64 runner is expected to provide: CUDA at
        # C:\Program Files\NVIDIA\CUDA\v13.5 and cuDNN at
        # C:\Program Files\NVIDIA\CUDNN\v9.28 (folder names use v<major.minor>, not the patch).
        CudaPath        = 'C:\Program Files\NVIDIA\CUDA\v13.5'
        # cuDNN 9.x nests its libs under <cuDNN root>\{lib,include,bin}\<CUDA major.minor>\<arch>
        # (include has no arch subfolder). For CTK 13.5 arm64 that is ...\v9.28\lib\13.5\arm64 etc.
        CudnnRoot       = 'C:\Program Files\NVIDIA\CUDNN\v9.28'
        CudnnLibDir     = 'C:\Program Files\NVIDIA\CUDNN\v9.28\lib\13.5\arm64'
        CudnnIncludeDir = 'C:\Program Files\NVIDIA\CUDNN\v9.28\include\13.5'
        CudnnBinDir     = 'C:\Program Files\NVIDIA\CUDNN\v9.28\bin\13.5\arm64'
        # The torch wheel's CUDA runtime: written into its metadata as PYTORCH_EXTRA_INSTALL_REQUIREMENTS
        # (upstream's Windows string, with ARM64 markers) and loaded by cuda-pathfinder at import.
        # The pins must follow the toolkit and cuDNN above. cuda-toolkit==<CTK version> pins each
        # component wheel to that release, except nvJitLink, which takes any newer 13.x; CUPTI's exact
        # pin matters because torch_cpu.dll imports it by a file name that changes between releases.
        # cuDNN wheels must be the same 9.x minor or newer (9.28.1.4 here, on top of the
        # 9.28.0 headers). cuda-pathfinder 1.9.1 is the first release that finds the arm64 cuDNN wheel.
        ExtraInstallRequirements = 'cuda-toolkit[nvrtc,cudart,cupti,cufft,curand,cusolver,cusparse,cublas,cufile,nvjitlink,nvtx]==13.5.0; platform_system == "Windows" and platform_machine == "ARM64" | cuda-pathfinder>=1.9.1; platform_system == "Windows" and platform_machine == "ARM64" | nvidia-cudnn-cu13==9.28.1.4; platform_system == "Windows" and platform_machine == "ARM64"'
        # Arm Performance Libraries (arm64 BLAS/LAPACK) + vcpkg libuv - runner-provided.
        # APL is expected under C:\DevToolKit\APL, laid out per version as armpl_<major.minor>;
        # libuv comes from a vcpkg root at C:\DevToolKit\vcpkg.
        AplIncludeDir   = 'C:\DevToolKit\APL\armpl_26.01\include'
        AplLibDir       = 'C:\DevToolKit\APL\armpl_26.01\lib'
        LibuvRoot       = 'C:\DevToolKit\vcpkg\packages\libuv_arm64-windows'
    }
}
