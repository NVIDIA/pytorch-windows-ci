# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""Smoke checks for a WoA build cell's installed wheels.

The smoke tier of ``_woa-test.yml`` runs this instead of the run_test.py suite
for every Python cell other than the one tested in full. It answers "does this
wheel set work on this interpreter and this GPU" in minutes, without a pytorch
checkout: the interpreter is the one the cell claims, torch is a CUDA 13.5
build with kernels for the runner's GPU, and cuBLAS, cuDNN, cuFFT, autograd and
the torchvision / torchaudio extensions all produce the same answers as CPU.

Run on the test runner, from outside any pytorch checkout::

    python -m pytest scripts/woa-smoke/wheel_smoke.py --junitxml=<reports>/wheel-smoke.xml

The file name must not match pytest's default ``test_*.py`` / ``*_test.py``:
lint runs ``pytest scripts`` on a GPU-less Linux runner, and this module is
only meaningful on the WoA pool. Passing the path explicitly still collects it.
"""
from __future__ import annotations

import copy
import importlib
import importlib.metadata
import math
import os
import re
import sys
import sysconfig
from types import ModuleType

import pytest
import torch

CUDA = torch.device("cuda")

# `torch.cuda.get_arch_list()` entries: `sm_89`, `compute_121`, and suffixed
# arch-/family-specific targets such as `sm_121a` / `compute_120f`.
_ARCH = re.compile(r"(?P<kind>sm|compute)_(?P<number>\d+)[a-z]?")


def _extension(name: str) -> ModuleType:
    """Import an extension whose wheel is installed; skip only when it is absent.

    A missing wheel means its build failed, which the build job already shows
    red and the full tier also tolerates. A wheel that is installed but cannot
    import is a broken wheel and must fail, so this deliberately does not use
    ``pytest.importorskip`` (which would skip on the ImportError too).
    """
    try:
        importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        pytest.skip(f"no {name} wheel in this cell's build artifact")
    return importlib.import_module(name)


def test_interpreter_matches_cell():
    expected = os.environ.get("PYTHON_VERSION", "")
    if not expected:
        pytest.skip("PYTHON_VERSION not set")
    free_threaded = expected.endswith("t")
    major, minor = (int(part) for part in expected.rstrip("t").split("."))
    assert sys.version_info[:2] == (major, minor)
    assert bool(sysconfig.get_config_var("Py_GIL_DISABLED")) == free_threaded


def test_torch_is_a_cuda_build_with_a_visible_gpu():
    assert torch.version.cuda is not None, "torch was built without CUDA"
    expected = os.environ.get("CUDA_VERSION", "")
    if expected:
        assert torch.version.cuda.startswith(expected), (
            f"torch reports CUDA {torch.version.cuda}, cell expects {expected}"
        )
    assert torch.cuda.is_available()
    assert torch.cuda.device_count() >= 1


def test_wheel_carries_kernels_for_this_gpu():
    major, minor = torch.cuda.get_device_capability()
    device = major * 10 + minor
    arch_list = torch.cuda.get_arch_list()
    compiled = [
        (found.group("kind"), int(found.group("number")))
        for found in (_ARCH.fullmatch(arch) for arch in arch_list)
        if found
    ]
    native = ("sm", device) in compiled
    ptx = any(kind == "compute" and number <= device for kind, number in compiled)
    assert native or ptx, (
        f"{torch.cuda.get_device_name()} is sm_{device}; the wheel carries {arch_list}"
    )


def test_elementwise_and_reduction():
    n = 1_000_000
    x = torch.arange(n, device=CUDA, dtype=torch.int64)
    assert (2 * x + 1).sum().item() == n * n
    torch.cuda.synchronize()


@pytest.mark.parametrize(
    "dtype,tol",
    [(torch.float32, 1e-4), (torch.float16, 5e-2), (torch.bfloat16, 5e-2)],
    ids=["fp32", "fp16", "bf16"],
)
def test_matmul_matches_cpu(dtype, tol):
    torch.manual_seed(0)
    a = torch.randn(256, 128).to(dtype)
    b = torch.randn(128, 64).to(dtype)
    expected = a.float() @ b.float()
    got = (a.to(CUDA) @ b.to(CUDA)).float().cpu()
    torch.testing.assert_close(got, expected, rtol=tol, atol=tol)


def test_cudnn_conv2d_matches_cpu():
    assert torch.backends.cudnn.is_available()
    torch.manual_seed(0)
    conv = torch.nn.Conv2d(3, 8, kernel_size=3, padding=1)
    x = torch.randn(2, 3, 32, 32)
    expected = conv(x)
    got = copy.deepcopy(conv).to(CUDA)(x.to(CUDA)).cpu()
    torch.testing.assert_close(got, expected, rtol=1e-2, atol=1e-2)


def test_autograd_on_cuda_matches_cpu():
    torch.manual_seed(0)
    model = torch.nn.Sequential(
        torch.nn.Linear(16, 32), torch.nn.ReLU(), torch.nn.Linear(32, 1)
    )
    x = torch.randn(64, 16)

    cpu_model = copy.deepcopy(model)
    cpu_model(x).pow(2).mean().backward()
    gpu_model = copy.deepcopy(model).to(CUDA)
    gpu_model(x.to(CUDA)).pow(2).mean().backward()

    for cpu_param, gpu_param in zip(cpu_model.parameters(), gpu_model.parameters()):
        torch.testing.assert_close(gpu_param.grad.cpu(), cpu_param.grad, rtol=1e-3, atol=1e-4)


def test_torchvision_nms_on_cuda():
    torchvision = _extension("torchvision")
    boxes = torch.tensor(
        [[0.0, 0.0, 10.0, 10.0], [1.0, 1.0, 11.0, 11.0], [50.0, 50.0, 60.0, 60.0]]
    )
    scores = torch.tensor([0.9, 0.8, 0.7])
    expected = torchvision.ops.nms(boxes, scores, iou_threshold=0.5)
    got = torchvision.ops.nms(boxes.to(CUDA), scores.to(CUDA), iou_threshold=0.5).cpu()
    assert expected.tolist() == [0, 2]
    assert torch.equal(got, expected)


def test_torchaudio_spectrogram_on_cuda():
    torchaudio = _extension("torchaudio")
    t = torch.linspace(0, 1, 16000)
    wave = torch.sin(2 * math.pi * 440 * t).unsqueeze(0)
    spectrogram = torchaudio.transforms.Spectrogram(n_fft=400)
    expected = spectrogram(wave)
    got = copy.deepcopy(spectrogram).to(CUDA)(wave.to(CUDA)).cpu()
    torch.testing.assert_close(got, expected, rtol=1e-3, atol=1e-2)
