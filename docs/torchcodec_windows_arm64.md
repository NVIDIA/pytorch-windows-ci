<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: MIT
-->

# Installing torchcodec on Windows ARM64

The torchcodec wheel published at `https://pypi.nvidia.com/nvtorch_oot_nightly/` does
not include FFmpeg. FFmpeg must therefore be installed before torchcodec. This guide
describes how to install FFmpeg, install torch and torchcodec, and verify the
installation with an import check. To build PyTorch from source instead, see
[build_pytorch_windows_arm64.md](build_pytorch_windows_arm64.md).

## 1. Install FFmpeg

torchcodec requires the **shared** FFmpeg libraries (DLLs) for Windows ARM64, major
version **9** (the validated build is 9.0.2). The major version is the compatibility
requirement: any 9.x release is expected to work. The libraries may be obtained from any
source. The preferred option is the prebuilt LGPL shared build in Option A; building with
vcpkg (Option B) is the alternative when the prebuilt archive cannot be used.

Use an LGPL build, without `--enable-gpl` and `--enable-nonfree`. FFmpeg is not
distributed with the torchcodec wheel; each user installs it separately.

### Option A (preferred): prebuilt LGPL shared build

From the
[BtbN FFmpeg-Builds `latest` release](https://github.com/BtbN/FFmpeg-Builds/releases/tag/latest),
download the Windows ARM64 LGPL shared archive for FFmpeg 9. Its file name has the form
`ffmpeg-n9.<minor>-latest-winarm64-lgpl-shared-9.<minor>.zip`. The minor version in the
name changes between releases, so select the asset from the release page instead of using
a fixed link. Then extract it and locate the `bin` directory:

```powershell
# Path of the downloaded archive; adjust to the actual file name.
$zip = "$HOME\Downloads\ffmpeg-n9.<minor>-latest-winarm64-lgpl-shared-9.<minor>.zip"
$dest = "C:\Tools\ffmpeg\$((Get-Item $zip).BaseName)"
Expand-Archive -LiteralPath $zip -DestinationPath $dest -Force
$ffmpegBin = (Get-ChildItem $dest -Recurse -Filter avcodec-*.dll | Select-Object -First 1).DirectoryName
```

The `bin` directory contains `avcodec-63.dll`, `avformat-63.dll`, `avutil-61.dll` and the
other FFmpeg 9 libraries. The `latest` release tag is rolling, so the archive's contents
can change over time.

### Option B: build with vcpkg

Prerequisites: Git, and Visual Studio Build Tools with the **MSVC C++ ARM64** toolchain
(see
[Activate Visual Studio 2026](build_pytorch_windows_arm64.md#3-activate-visual-studio-2026)
if the compiler is not found).

Build the shared FFmpeg libraries with [vcpkg](https://github.com/microsoft/vcpkg):

```powershell
git clone https://github.com/microsoft/vcpkg.git C:\Tools\vcpkg
C:\Tools\vcpkg\bootstrap-vcpkg.bat
C:\Tools\vcpkg\vcpkg.exe install ffmpeg:arm64-windows
```

This step compiles FFmpeg and takes several minutes. Verify the installed version:

```powershell
C:\Tools\vcpkg\vcpkg.exe list ffmpeg
```

```powershell
$ffmpegBin = 'C:\Tools\vcpkg\installed\arm64-windows\bin'
```

### Add FFmpeg to PATH

Add the FFmpeg DLL directory (`$ffmpegBin`, set by the option used above) to `PATH` for
the current session:

```powershell
$env:PATH = "$env:PATH;$ffmpegBin"
```

To make the change permanent for the current user:

```powershell
[Environment]::SetEnvironmentVariable(
    'PATH', ([Environment]::GetEnvironmentVariable('PATH', 'User') + ";$ffmpegBin"), 'User')
```

## 2. Install torchcodec

In a native ARM64 Python virtual environment (x64-emulated Python is not supported),
install [uv](https://docs.astral.sh/uv/), then install torch and torchcodec:

```powershell
python -m pip install --upgrade uv
uv pip install --pre --index https://pypi.nvidia.com/nvtorch_oot_nightly/ torch torchcodec
```

The `--pre` option permits nightly (pre-release) builds. The `--index` option adds the
NVIDIA index.

## 3. Verify the installation

`import torchcodec` alone is not a sufficient check: the native library, and therefore
FFmpeg, is loaded only at the first `VideoDecoder` or `VideoEncoder` call, so the import
succeeds even when FFmpeg is missing. Run an encode and decode round trip instead. It needs
no sample file; the `.avi` extension selects FFmpeg's native `mpeg4` encoder, which LGPL
builds include.

```powershell
@'
import torch, torchcodec
from torchcodec.decoders import VideoDecoder
from torchcodec.encoders import VideoEncoder

print("torch", torch.__version__, "| torchcodec", torchcodec.__version__)

# 30 synthetic frames [N, C, H, W] uint8, with a brightness ramp so frames differ
frames = torch.arange(30, dtype=torch.uint8).mul(8).view(30, 1, 1, 1).expand(30, 3, 128, 128).contiguous()

path = "tc_smoke.avi"
VideoEncoder(frames, frame_rate=30).to_file(path)

d = VideoDecoder(path)
m = d.metadata
print("metadata:", m.codec, f"{m.width}x{m.height}", "frames:", m.num_frames)
f0, f29 = d[0], d[len(d) - 1]
assert f0.shape == (3, 128, 128) and f0.dtype == torch.uint8, f0.shape
assert f29.float().mean() > f0.float().mean(), "frames did not decode as distinct content"
print("torchcodec smoke test passed")
'@ | python -
Remove-Item tc_smoke.avi -ErrorAction SilentlyContinue
```

The test passes when it prints `torchcodec smoke test passed`.

## Troubleshooting

| Symptom | Likely cause | Resolution |
| --- | --- | --- |
| `RuntimeError: Could not load libtorchcodec`, with `Could not find module ...libtorchcodec_core9.dll (or one of its dependencies)`, at the first `VideoDecoder` or `VideoEncoder` call (not on import) | Python cannot locate the FFmpeg DLLs. | Add the FFmpeg DLL directory to `PATH` and rerun. |
| The error names a missing `avcodec-NN.dll` (or `avformat`, `avutil`, etc.) | The installed FFmpeg major version differs from the version the wheel requires. | Install FFmpeg major version 9. |

Only if `PATH` is not honored (for example, when the process is launched with a modified
environment), register the DLL directory explicitly before the first decoder or encoder
call:

```python
import os
os.add_dll_directory(r"<path to the FFmpeg bin directory>")
import torchcodec
```
