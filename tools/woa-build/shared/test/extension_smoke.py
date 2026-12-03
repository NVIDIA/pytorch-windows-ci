# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""Smoke-test the compiled code in a WoA cell's torchaudio and torchvision wheels.

An import check proves little about these wheels. ``import torchvision``
succeeds when its native modules fail to load - it only warns, and the ops and
decoders then fail on first use - so a wheel with a missing DLL, a DLL built
for the wrong architecture or one delvewheel left out still imports. Each check
here runs an extension's own compiled code instead: on the GPU against the CPU
where it has both, and through every codec the WoA build enables (JPEG, WebP
and nvJPEG).

Run on WoA hardware with the wheels installed::

    python extension_smoke.py [--report <path>] torchaudio torchvision

Every extension named must import and pass. Exit 0 when all checks pass, 1
otherwise. Needs a CUDA GPU, and Pillow (a torchvision dependency) to encode
the WebP input.
"""

from __future__ import annotations

import argparse
import importlib
import io
import itertools
import json
import sys
import traceback
from pathlib import Path
from types import ModuleType
from typing import Callable

import torch

GPU = torch.device("cuda")


def _image() -> torch.Tensor:
    """A 3x64x96 uint8 gradient: smooth, so a lossy codec stays close to it."""
    y = torch.linspace(0, 255, 64).view(64, 1).expand(64, 96)
    x = torch.linspace(0, 255, 96).view(1, 96).expand(64, 96)
    return torch.stack([x, y, (x + y) / 2]).round().to(torch.uint8)


def _mean_abs_diff(a: torch.Tensor, b: torch.Tensor) -> float:
    return (a.float() - b.float()).abs().mean().item()


def torchvision_ops(tv: ModuleType) -> None:
    extension = importlib.import_module("torchvision.extension")
    assert extension._has_ops(), "torchvision's _C extension did not load"
    assert extension._check_cuda_version() != -1, "torchvision was built without CUDA"
    boxes = torch.tensor([[0.0, 0.0, 10.0, 10.0], [1.0, 1.0, 11.0, 11.0], [50.0, 50.0, 60.0, 60.0]])
    scores = torch.tensor([0.9, 0.8, 0.7])
    keep = tv.ops.nms(boxes, scores, iou_threshold=0.5)
    assert keep.tolist() == [0, 2], keep
    assert torch.equal(tv.ops.nms(boxes.to(GPU), scores.to(GPU), iou_threshold=0.5).cpu(), keep)

    torch.manual_seed(0)
    features = torch.randn(1, 4, 16, 16)
    rois = torch.tensor([[0, 1.0, 1.0, 9.0, 9.0], [0, 4.0, 2.0, 14.0, 12.0]])
    expected = tv.ops.roi_align(features, rois, output_size=(4, 4), sampling_ratio=2, aligned=True)
    got = tv.ops.roi_align(features.to(GPU), rois.to(GPU), output_size=(4, 4), sampling_ratio=2, aligned=True)
    torch.testing.assert_close(got.cpu(), expected, rtol=1e-4, atol=1e-5)


def torchvision_jpeg(tv: ModuleType) -> None:
    image = _image()
    decoded = tv.io.decode_jpeg(tv.io.encode_jpeg(image, quality=95))
    assert decoded.shape == image.shape, decoded.shape
    assert _mean_abs_diff(decoded, image) < 2


def torchvision_nvjpeg(tv: ModuleType) -> None:
    data = tv.io.encode_jpeg(_image(), quality=95)
    cpu = tv.io.decode_jpeg(data)
    gpu = tv.io.decode_jpeg(data, device=GPU)
    assert gpu.device.type == GPU.type and gpu.shape == cpu.shape, (gpu.device, gpu.shape)
    # nvJPEG and libjpeg round differently; torchvision's own test allows a mean of 2.
    assert _mean_abs_diff(gpu.cpu(), cpu) < 2


def torchvision_webp(tv: ModuleType) -> None:
    from PIL import Image

    image = _image()
    buffer = io.BytesIO()
    Image.frombytes("RGB", (96, 64), image.permute(1, 2, 0).contiguous().numpy().tobytes()).save(
        buffer, format="WEBP", lossless=True
    )
    decoded = tv.io.decode_webp(torch.frombuffer(bytearray(buffer.getvalue()), dtype=torch.uint8))
    assert torch.equal(decoded, image)


def torchaudio_extension(ta: ModuleType) -> None:
    extension = importlib.import_module("torchaudio._extension")
    assert extension._IS_TORCHAUDIO_EXT_AVAILABLE, "torchaudio's _torchaudio extension did not load"
    assert extension._IS_ALIGN_AVAILABLE, "torchaudio was built without forced alignment"
    assert torch.ops._torchaudio.cuda_version() is not None, "torchaudio was built without CUDA"


def torchaudio_forced_align(ta: ModuleType) -> None:
    torch.manual_seed(0)
    log_probs = torch.randn(1, 50, 8).log_softmax(-1)
    targets = torch.tensor([[1, 3, 3, 5, 2, 7]], dtype=torch.int32)
    labels, scores = ta.functional.forced_align(log_probs, targets, blank=0)
    collapsed = [token for token, _ in itertools.groupby(labels[0].tolist()) if token != 0]
    assert collapsed == targets[0].tolist(), collapsed
    gpu_labels, gpu_scores = ta.functional.forced_align(log_probs.to(GPU), targets.to(GPU), blank=0)
    assert torch.equal(gpu_labels.cpu(), labels)
    torch.testing.assert_close(gpu_scores.cpu(), scores)


def torchaudio_rnnt_loss(ta: ModuleType) -> None:
    torch.manual_seed(0)
    inputs = (
        torch.randn(2, 10, 4, 6),
        torch.randint(1, 6, (2, 3), dtype=torch.int32),
        torch.tensor([10, 8], dtype=torch.int32),
        torch.tensor([3, 2], dtype=torch.int32),
    )
    loss = ta.functional.rnnt_loss(*inputs, blank=0, reduction="none")
    assert torch.isfinite(loss).all() and (loss > 0).all(), loss
    gpu = ta.functional.rnnt_loss(*(t.to(GPU) for t in inputs), blank=0, reduction="none")
    torch.testing.assert_close(gpu.cpu(), loss, rtol=1e-4, atol=1e-4)


def torchaudio_lfilter(ta: ModuleType) -> None:
    torch.manual_seed(0)
    waveform = torch.rand(2, 4000, dtype=torch.float64) * 2 - 1
    a = torch.tensor([1.0, -0.6, 0.2], dtype=torch.float64)
    b = torch.tensor([0.3, 0.2, 0.1], dtype=torch.float64)
    expected = ta.functional.lfilter(waveform, a, b, clamp=False)
    got = ta.functional.lfilter(waveform.to(GPU), a.to(GPU), b.to(GPU), clamp=False)
    torch.testing.assert_close(got.cpu(), expected)


CHECKS: dict[str, list[Callable[[ModuleType], None]]] = {
    "torchaudio": [torchaudio_extension, torchaudio_forced_align, torchaudio_rnnt_loss, torchaudio_lfilter],
    "torchvision": [torchvision_ops, torchvision_jpeg, torchvision_nvjpeg, torchvision_webp],
}


def run(extensions: list[str]) -> dict:
    report = {"torch": torch.__version__, "cuda": torch.version.cuda, "device": None, "versions": {}, "checks": {}}
    checks = report["checks"]
    if not torch.cuda.is_available():
        checks["cuda"] = "failed: CUDA is unavailable"
        return report
    report["device"] = torch.cuda.get_device_name(0)
    for name in extensions:
        try:
            module = importlib.import_module(name)
        except Exception as exc:
            checks[f"{name}_import"] = f"failed: {type(exc).__name__}: {exc}"
            traceback.print_exc()
            continue
        report["versions"][name] = module.__version__
        for check in CHECKS[name]:
            try:
                check(module)
                torch.cuda.synchronize()
                checks[check.__name__] = "passed"
            except Exception as exc:
                checks[check.__name__] = f"failed: {type(exc).__name__}: {exc}"
                traceback.print_exc()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("extensions", nargs="+", choices=sorted(CHECKS))
    parser.add_argument("--report", type=Path, help="also write the results here as JSON")
    args = parser.parse_args(argv)

    report = run(args.extensions)
    for name, result in report["checks"].items():
        print(f"{'PASS' if result == 'passed' else 'FAIL'} {name}" + ("" if result == "passed" else f": {result}"))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    failed = [name for name, result in report["checks"].items() if result != "passed"]
    print(f"extension smoke: {len(report['checks']) - len(failed)} passed, {len(failed)} failed on {report['device']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
