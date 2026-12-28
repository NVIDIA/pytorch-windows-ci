#!/usr/bin/env python3
"""Emit ``--exclude <names...>`` for ``test/run_test.py`` from ``KNOWN_FAILING``.

One list for every OOT Windows job; ``--job`` picks the entries that apply, and
``--cuda`` and ``--python`` narrow further to one CUDA variant and one Python cell for
tests that only fail on some.
``--validate <pytorch-root>`` fails on a whole-file entry with no ``test/<name>.py``,
because ``run_test.py`` rejects an unknown name (``choices=TESTS``) and aborts the
shard. A per-test entry whose file or test the checkout lacks only warns: its
``--deselect`` matches nothing, and a pinned or PR-head checkout can predate an entry
added for a newer test.
Prints nothing when no entry applies. Exits 2 on a malformed list or entry.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

JOBS = ("x86", "woa")
# Update together with the CI matrices that name CUDA variants: --cuda rejects a value
# missing here, failing the whole test job rather than silently applying every entry to
# an unknown toolkit. Adding a toolkit (say cu136) means editing this tuple and:
#   .github/workflows/windows-rtx-build-test.yml  (x86 `config` matrix)
#   .github/workflows/windows-rtx-wheel-test.yml  (x86 `config` matrix)
#   .github/workflows/windows-woa-build-test.yml, _woa-pr-build-test.yml (WoA cuda-version)
CUDA_VARIANTS = ("cu132", "cu134", "cu135")
# The Python cell labels of those same matrices, kept in step the same way: --python
# rejects a label missing here. Adding a version (say py316) means editing this tuple and
# the `config` matrices above, plus `_woa-pr-build-test.yml` for WoA.
PYTHON_VARIANTS = ("py311", "py312", "py313", "py314", "py314t", "py315", "py315t")


@dataclass(frozen=True)
class Entry:
    reason: str  # why it fails
    jobs: tuple[str, ...] = JOBS  # default: every job; narrow to disable on one only
    cuda: tuple[str, ...] = CUDA_VARIANTS  # default: every variant; narrow to failing ones
    python: tuple[str, ...] = PYTHON_VARIANTS  # default: every Python; narrow to failing ones
    # Empty: exclude the whole file. Otherwise skip only these and keep running the rest
    # of the file, each as "TestClass" or "TestClass::test_method" (the pytest node id
    # minus the file). pytest --deselect matches a literal node-id prefix, so:
    #   "TestFoo"              also skips TestFooCPU / TestFooCUDA and all their tests
    #   "TestFooCUDA::test_x"  also skips test_x_cuda and other parametrized variants
    # but "TestFoo::test_x" does NOT reach TestFooCUDA::test_x_cuda - once a method is
    # named, the class segment must be the instantiated name, suffix included.
    tests: tuple[str, ...] = ()

# Key:   run_test.py TESTS name - path under test/ without ".py" ("dynamo/test_foo").
# Value: an Entry, or a tuple of Entries to disable different things on different cells.
#   reason: required - why it fails
#   jobs:   any of ("x86", "woa")                      default: both
#   cuda:   any of ("cu132", "cu134", "cu135")         default: all
#   python: any of PYTHON_VARIANTS ("py315", ...)      default: all
#   tests:  "TestClass" or "TestClass::test_method"    Without this field, the whole file is disabled
KNOWN_FAILING: dict[str, Entry | tuple[Entry, ...]] = {
    # ---- Common failures: fail on both x86 RTX and WoA ----
    "test_precompile": Entry(reason="needs triton-windows"),
    "test_reductions": Entry(reason="needs triton-windows"),
    "test_varlen_attention": Entry(reason="needs triton-windows"),
    # Whole file: all but one of its 62 failures are TritonMissing.
    "inductor/test_cudagraph_pool_borrow": Entry(
        reason=(
            "needs triton-windows; TreeStreamTest::test_cublas_workspace_cache_not_borrowed also fails "
            "its assert (expected 0, got 1) on both x86 and WoA, debug required"
        ),
    ),
    "inductor/test_nested_reduction_lanes": Entry(
        reason="needs triton-windows",
        tests=(
            "TestRecursiveLaneSplitCUDA",
            "TestNestedAsmLaneInputsCUDA",
            "TestNestedLaneForwardingCUDA",
            "TestPitchedLaneSourcesCUDA",
            "TestNestedLaneSplitsCUDA",
        ),
    ),
    "inductor/test_persistent_reduction_lanes": Entry(
        reason="needs triton-windows",
        tests=("TestPersistentReductionLanesCUDA",),
    ),
    "inductor/test_mmdecomp": Entry(
        reason=(
            "needs triton-windows: added by pytorch/pytorch#201846 without the "
            "skipUnless(has_triton()) guard the other TestDecomp compile tests have"
        ),
        tests=(
            "TestDecompCUDA::test_addmm_zero_beta_drops_nan_bias",
            "TestDecompCUDA::test_zero_alpha_nan_matrix_matches_eager",
            "TestDecompCUDA::test_zero_beta_fp16_alpha_overflow",
        ),
    ),
    "test_fake_tensor": Entry(
        reason=(
            "test_module_to: fix in https://github.com/pytorch/pytorch/pull/184976, "
            "PR waiting on merge; the rest: currently failing, debug required"
        ),
        tests=(
            "PropagateRealTensorsTestFakeTensorCUDA::test_cuda_fake_tensor_new_methods_no_device_init_propagate_real_tensors",
            "TestFakeTensorCUDA::test_cuda_fake_tensor_new_methods_no_device_init",
            "TestFakeTensorOperatorInvariantsDeviceCUDA::test_module_to",
        ),
    ),
    "test_matmul_cuda": (
        Entry(
            reason=(
                "sm121: with reduced-precision reduction allowed, cuBLAS sums split-K partials in bf16/fp16 at "
                "K=10000, past the test's 2e-3 tolerance; the GPU matches the CPU reference with it disallowed"
            ),
            jobs=("woa",),
            tests=("TestMatmulCudaCUDA::test_cublas_addmm_reduced_precision_size_10000",),
        ),
        Entry(
            reason=(
                "sm120 with cuBLAS 13.4 (the cu132 wheel's): the bf16 size-10000 addmm cases, baddbmm "
                "1_10000_10000_10000 fp16 and 2_1000_1000_1000 fp16 exceed the tolerance; they pass with cuBLAS 13.8 "
                "and on sm89. Prefixes because --validate drops at most 3 name parts. Drop if the cu132 cell passes"
            ),
            jobs=("x86",),
            cuda=("cu132",),
            tests=(
                "TestMatmulCudaCUDA::test_cublas_addmm_reduced_precision_size_10000",
                "TestMatmulCudaCUDA::test_cublas_baddbmm_large_input_1_10000",
                "TestMatmulCudaCUDA::test_cublas_baddbmm_large_input_2_1000_1000",
            ),
        ),
        Entry(
            reason=(
                "sm120 with the cu134/cu135 toolkits: the bf16 size-10000 addmm cases exceed the 2e-3 tolerance "
                "(0.0195), the split-K failure WoA sm121 has. No GPU filter, so the sm89 cells skip them too"
            ),
            jobs=("x86",),
            cuda=("cu134", "cu135"),
            tests=("TestMatmulCudaCUDA::test_cublas_addmm_reduced_precision_size_10000",),
        ),
        Entry(
            reason=(
                "sm89 with the cu134/cu135 toolkits: baddbmm 1_10000_10000_10000 fp16 exceeds the tolerance (4.0 vs "
                "1e-5); cu135 since 12-16, cu134 on 12-17. It passes on sm120, but with no GPU filter sm120 skips it too"
            ),
            jobs=("x86",),
            cuda=("cu134", "cu135"),
            tests=("TestMatmulCudaCUDA::test_cublas_baddbmm_large_input_1_10000",),
        ),
    ),
    "test_cuda": (
        Entry(
            reason="Currently failing, debug required",
            tests=(
                "TestExpandableSegmentRestore::test_restore_retries_after_running_out_of_memory",
                "TestExpandableSegmentRestore::test_restores_the_saved_reservation_settings",
                "TestExpandableSegmentRestore::test_tensors_come_back_at_their_original_addresses",
            ),
        ),
        Entry(
            # Narrow again once pytorch/pytorch#204192 drops the xfail decorators.
            reason="upstream's strict xfail reports success as a failure",
            tests=(
                "TestCuda::test_graph_capture_error_releases_reserved_segments",
                "TestCuda::test_graph_rng_after_failed_capture",
            ),
        ),
        Entry(
            reason=(
                "CUDA 13.2: cudaErrorStreamCaptureInvalidated, then the serial lane loops on exit code 3221226505 until the shard watchdog fires. Unable to reproduce locally"
            ),
            cuda=("cu132",),
            tests=("TestCuda::test_graph_allocator_free_after_auxiliary_capture_invalidation",),
        ),
        Entry(
            reason="flaky; disabled on Linux CI (pytorch/pytorch#182021)",
            tests=("TestFP32PrecisionFlags::test_generic_fp32_precision_propagates_to_cudnn_conv_rnn",),
        ),
        Entry(
            reason=(
                "passes, then aborts at exit (0xC0000409): the static cuDNN dropout state is destroyed after the "
                "CUDA runtime unloads, so run_test.py restarts the serial lane until the shard watchdog fires"
            ),
            tests=("TestCuda::test_graph_cudnn_dropout",),
        ),
        Entry(
            reason=(
                "passes, then hangs at exit on Windows: ~CachingHostAllocatorImpl waits for the pinned-memory "
                "background thread that ExitProcess already killed, so the shard hits its watchdog. "
                "Issue pytorch/pytorch#207696, fix pytorch/pytorch#207698"
            ),
            tests=("TestHostMemPool::test_pending_copy_delays_reuse",),
        ),
    ),
    "higher_order_ops/test_invoke_subgraph": Entry(
        reason="needs triton-windows",
        tests=("TestInvokeSubgraphCompileDeviceCUDA::test_return_none_cuda",),
    ),
    "inductor/test_warnings": Entry(
        reason="needs triton-windows",
        tests=("InductorWarningTests::test_trivial_matmul_compile_no_user_warning",),
    ),
    "test_rounded_conversion": Entry(
        reason=(
            "needs triton-windows: added by pytorch/pytorch#202753 without a "
            "requires-Triton guard"
        ),
        tests=("TestRoundedConversionCUDA::test_compile_cuda",),
    ),
    "test_cuda_graph_utils": Entry(
        reason=(
            "added by pytorch/pytorch#210644, tested there only with CUDA 13.5: on the cu132 and cu134 "
            "runners (driver 617.42) a launch-completion edge reads back with from_port 0"
        ),
        cuda=("cu132", "cu134"),
        tests=("TestGetGraphData::test_edges_empty_fanout_and_edge_data",),
    ),

    # ---- x86 only ----
    "test_multiprocessing": Entry(
        reason="Currently failing, debug required",
        jobs=("x86",),
        tests=("TestMultiprocessingDeviceCUDA::test_variable_sharing_cuda",),
    ),
    # Whole file, not a test list: the wildcard-dispatch numerics are nondeterministic
    # on cu13.4/sm89, so a different subset of LayoutCoverageWildcardTest's 12 layout
    # permutations fails each night (10 of the 12 have failed at least once over six
    # consecutive nightlies) while LegacyConcreteOnlyTunableOpsTest fails every run.
    # Naming individual tests cannot keep up
    "inductor/test_dynamic_tunable_ops": Entry(
        reason="Nondeterministic TunableOp wildcard-dispatch numerics on cu13.4/sm89, debug required",
        jobs=("x86",),
    ),
    # Upstream run_test.py's Windows SM89+ blocklist hides these files on every cell today,
    # so these entries change nothing yet. They keep x86 as it is once the blocklist drops
    # them: they passed on WoA sm121, but nobody has run them on x86 RTX since the blocklist
    # was added. test_jiterator is hidden by the blocklist's "test_jit" prefix entry.
    "test_jiterator": Entry(reason="Not yet run on x86 RTX since leaving the Windows blocklist", jobs=("x86",)),
    "test_modules": Entry(reason="Not yet run on x86 RTX since leaving the Windows blocklist", jobs=("x86",)),
    "test_nn": Entry(reason="Not yet run on x86 RTX since leaving the Windows blocklist", jobs=("x86",)),
    "nn/test_convolution": Entry(reason="Not yet run on x86 RTX since leaving the Windows blocklist", jobs=("x86",)),
    "test_expanded_weights": Entry(reason="Not yet run on x86 RTX since leaving the Windows blocklist", jobs=("x86",)),

    # ---- WoA only ----
    "export/test_export_opinfo": Entry(
        reason="With CUDA available, FakeTensorMode runs a real .to('xpu') on a non-XPU build; upstream gap",
        jobs=("woa",),
        tests=("TestExportOpInfoCPU::test_fake_export_xpu",),
    ),
    "test_serialization": Entry(
        reason=(
            "4gb_file: MemoryError at ~12 GB peak; the two zoneinfo tests: needs tzdata, a dependency "
            "the WoA test venv doesn't install ('No time zone found with key UTC')"
        ),
        jobs=("woa",),
        tests=(
            "TestSerialization::test_serialization_4gb_file",
            "TestSerialization::test_weights_only_blocked_func_error_msg",
            "TestSerialization::test_weights_only_with_zoneinfo_unpickle_registration_success",
        ),
    ),
    # Missing test dependency, not a torch bug: drop this entry when the WoA test venv's
    # dependencies are updated. x86 gets tabulate from upstream's requirements-ci.txt.
    "test_testing": Entry(
        reason=(
            "imports every torch module; torch.distributed.debug and others need tabulate, a dependency "
            "the WoA test venv doesn't install"
        ),
        jobs=("woa",),
        tests=("TestImports::test_circular_dependencies",),
    ),
    "test_cpp_extensions_jit": (
        Entry(
            reason=(
                "cudnn_extension: needs the cuDNN headers, a dependency (cudnn.h not found); "
                "cuda_archflags: test bug, expects sm_120 but the wheel is built for sm_121; test fix pending upstream"
            ),
            jobs=("woa",),
            tests=(
                "TestCppExtensionJITCUDA::test_jit_cudnn_extension",
                "TestCppExtensionJITCUDA::test_jit_cuda_archflags",
            ),
        ),
        Entry(
            reason=(
                "free-threaded only: the test's TemporaryDirectory cannot delete the loaded .pyd "
                "on Windows (WinError 5); test fix pending upstream (ignore_cleanup_errors=True)"
            ),
            python=("py314t", "py315t"),
            tests=("TestCppExtensionJIT::test_inline_jit_generated_bindings_keep_gil_disabled",),
        ),
    ),
    "cpython/v3_13/test_enum": Entry(reason="test_pydoc fails; debug required", jobs=("woa",)),
    "cpython/v3_13/test_fractions": Entry(reason="test_format_f_presentation_type fails; debug required", jobs=("woa",)),
    "cpython/v3_13/test_fstring": Entry(reason="test_conversions fails; debug required", jobs=("woa",)),
    "cpython/v3_13/test_richcmp": Entry(
        reason=(
            "under run_test.py: RecursionError, cannot set the recursion limit to 27 at depth 37 (the harness "
            "adds stack depth); passes under plain pytest"
        ),
        jobs=("woa",),
        tests=("MiscTest::test_recursion",),
    ),
    "cpython/v3_13/test_reprlib": Entry(
        reason="Expects repr(sys.stdin) == '<stdin>' but pytest capture replaces stdin; skipped upstream",
        jobs=("woa",),
        tests=("ReprTests::test_custom_repr",),
    ),
    "functorch/test_vmap": Entry(
        reason="unexpected success: the fmod/remainder xfail is for x86 Sleef vectorized fmodf; arm64 is correct",
        jobs=("woa",),
        tests=(
            "TestVmapOperatorsOpInfoDeviceCPU::test_op_has_batch_rule_fmod_cpu_float32",
            "TestVmapOperatorsOpInfoDeviceCPU::test_op_has_batch_rule_remainder_cpu_float32",
        ),
    ),
    "functorch/test_eager_transforms": Entry(
        reason="unexpected success: expectedFailureIf(IS_WINDOWS and TEST_CUDA) is stale when MSVC is present",
        jobs=("woa",),
        tests=("TestCompileTransformsDeviceCPU::test_compile_vmap_hessian_cpu",),
    ),
    "dynamo/test_dynamo_decompositions": Entry(
        reason="Currently failing, debug required",
        jobs=("woa",),
        tests=("TestDynamoDecompositionsNumericsCPU::test_add_tensor_alpha_fma_matches_aten_cpu",),
    ),
    "complex_tensor/test_complex_tensor": Entry(
        reason="Currently failing, debug required",
        jobs=("woa",),
        tests=("TestComplexTensorCPU::test_consistency_mm_cpu_complex64",),
    ),
    "inductor/test_aoti_torchbind_constants": Entry(
        reason="LNK1112: an x64 object is linked into the ARM64 AOTI build; see pytorch/pytorch#207742",
        jobs=("woa",),
        tests=("TestTorchbindAOTIDeviceCPU",),
    ),
    "spincli/test_spin": Entry(
        reason="runs lintrunner through uvx, and lintrunner has no win_arm64 wheel; added by pytorch/pytorch#210725",
        jobs=("woa",),
        tests=("TestSpinCli::test_pyfmt_windows_path",),
    ),
    # Hidden by upstream's Windows SM89+ blocklist ("test_ops" prefix) until pytorch/pytorch#209736 lands.
    "test_ops_gradients": Entry(
        reason=(
            "complex128 linalg.qr gradcheck: Jacobian mismatch in the imaginary part on the APL LAPACK path. "
            "Prefixes because --validate drops at most 3 name parts, so the passing float64 cases are skipped too"
        ),
        jobs=("woa",),
        tests=(
            "TestBwdGradientsCPU::test_fn_grad_linalg_qr",
            "TestBwdGradientsCPU::test_fn_gradgrad_linalg_qr",
        ),
    ),
    "test_ops_fwd_gradients": Entry(
        reason=(
            "complex128 linalg.qr forward-mode gradcheck: Jacobian mismatch in the imaginary part on the APL LAPACK "
            "path. Prefixes because --validate drops at most 3 name parts, so the passing float64 cases are skipped too"
        ),
        jobs=("woa",),
        tests=(
            "TestFwdGradientsCPU::test_fn_fwgrad_bwgrad_linalg_qr",
            "TestFwdGradientsCPU::test_forward_mode_AD_linalg_qr",
        ),
    ),

    # ---- Python 3.15 only (every job) ----
    "inductor/test_compiled_autograd": Entry(
        reason="does not import on Python 3.15: it calls SourceFileLoader.load_module(), which 3.15 removed",
        python=("py315", "py315t"),
    ),
    "test_datapipe": Entry(
        reason=(
            "dill 0.4.1 reads code.co_lnotab, which Python 3.15 removed; re-enable with dill 0.4.2 "
            "(https://github.com/uqfoundation/dill/pull/755, https://github.com/uqfoundation/dill/issues/855)"
        ),
        python=("py315", "py315t"),
        tests=(
            "TestFunctionalIterDataPipe::test_serializable_with_dill",
            "TestFunctionalMapDataPipe::test_serializable_with_dill",
            "TestSerialization::test_spawn_lambdas_iter",
            "TestSerialization::test_spawn_lambdas_map",
        ),
    ),
}


TEST_KEY = re.compile(r"\w+(::\w+)?")


def _flat(entries: dict) -> list[tuple[str, Entry]]:
    """(file, entry) pairs; a file may map to one Entry or a tuple of them."""
    return [
        (name, e)
        for name, v in entries.items()
        for e in (v if isinstance(v, tuple) else (v,))
    ]


def check_entries(entries: dict) -> None:
    """Raise ValueError on the first malformed entry."""
    # A whole-file exclude and anything else for the same cell contradict each other;
    # two per-test entries for the same cell just merge, so only the former is an error.
    seen: dict[tuple[str, str, str, str], bool] = {}
    for name, e in _flat(entries):
        for j in e.jobs:
            for c in e.cuda:
                for p in e.python:
                    key = (name, j, c, p)
                    if key in seen and (seen[key] or not e.tests):
                        raise ValueError(
                            f"{name}: a whole-file entry overlaps another entry for job {j} / {c} / {p}"
                        )
                    seen[key] = not e.tests
        if not name or name.endswith(".py") or "\\" in name or any(c.isspace() for c in name):
            raise ValueError(
                f"{name!r} must be a TESTS name: forward slashes, no .py suffix, no spaces"
            )
        if not e.reason.strip():
            raise ValueError(f"{name}: reason is required")
        if not e.jobs or not set(e.jobs) <= set(JOBS):
            raise ValueError(f"{name}: jobs must be a non-empty subset of {JOBS}, got {e.jobs!r}")
        if not e.cuda or not set(e.cuda) <= set(CUDA_VARIANTS):
            raise ValueError(
                f"{name}: cuda must be a non-empty subset of {CUDA_VARIANTS}, got {e.cuda!r}"
            )
        if not e.python or not set(e.python) <= set(PYTHON_VARIANTS):
            raise ValueError(
                f"{name}: python must be a non-empty subset of {PYTHON_VARIANTS}, got {e.python!r}"
            )
        for t in e.tests:
            if not TEST_KEY.fullmatch(t):
                raise ValueError(f'{name}: test {t!r} must be "TestClass" or "TestClass::test_method"')


def applies(e: Entry, job: str, cuda: str | None, python: str | None = None) -> bool:
    """Whether this entry covers this cell. ``cuda=None`` / ``python=None`` mean "no
    filter": every entry applies, which is what a caller that does not know its cell gets."""
    return (
        job in e.jobs
        and (cuda is None or cuda in e.cuda)
        and (python is None or python in e.python)
    )


def names_for(
    job: str, entries: dict = KNOWN_FAILING, cuda: str | None = None, python: str | None = None
) -> list[str]:
    """Test files to skip outright: entries that name no individual tests."""
    check_entries(entries)
    return [n for n, e in _flat(entries) if applies(e, job, cuda, python) and not e.tests]


def deselect_args_for(
    job: str, entries: dict = KNOWN_FAILING, cuda: str | None = None, python: str | None = None
) -> list[str]:
    """pytest ``--deselect`` args for this job's per-test entries.

    run_test.py runs pytest with rootdir at the checkout, so node ids start ``test/``.
    """
    check_entries(entries)
    return [
        f"--deselect=test/{name}.py::{t}"
        for name, e in _flat(entries)
        if applies(e, job, cuda, python)
        for t in e.tests
    ]


def missing_from(pytorch_root: Path, names: list[str]) -> list[str]:
    return [n for n in names if not (pytorch_root / "test" / f"{n}.py").is_file()]


def missing_tests(
    pytorch_root: Path, job: str, entries: dict, cuda: str | None = None, python: str | None = None
) -> list[str]:
    """Tests whose class or method never appears in their file. A text search, not an
    import: the checkout is untrusted and parametrized names only exist at run time."""
    bad = []
    for name, e in _flat(entries):
        src = pytorch_root / "test" / f"{name}.py"
        if not applies(e, job, cuda, python) or not e.tests or not src.is_file():
            continue  # a missing file is reported by missing_from
        text = src.read_text(encoding="utf-8", errors="replace")
        classes = re.findall(r"^class (\w+)", text, re.M)
        for t in e.tests:
            cls, _, method = t.partition("::")
            if not _class_defined(cls, classes) or (method and not _method_defined(method, text)):
                bad.append(f"{name}: {t}")
    return bad


def _class_defined(cls: str, defined: list[str]) -> bool:
    """Generated classes wrap a defined one: TestFooCUDA (per device) or
    PropagateRealTensorsTestFoo (per variant), so accept a defined name at either end."""
    return any(
        d.startswith(cls) or (len(d) >= 8 and (cls.startswith(d) or cls.endswith(d))) for d in defined
    )


def _method_defined(method: str, text: str) -> bool:
    """Parametrized tests gain suffixes (_cuda, _backend_cublaslt), so accept the name
    with up to three trailing parts dropped."""
    parts = method.split("_")
    for drop in range(min(4, len(parts) - 1)):
        if re.search(rf"\bdef {'_'.join(parts[: len(parts) - drop])}\b", text):
            return True
    return False


def main(argv: list[str] | None = None, entries: dict = KNOWN_FAILING) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument(
        "--job",
        choices=JOBS,
        required=True,
        help="emit the entries that apply to this job",
    )
    ap.add_argument(
        "--cuda",
        choices=CUDA_VARIANTS,
        help="restrict to entries that apply to this CUDA variant; omit to apply every "
        "entry regardless of variant",
    )
    ap.add_argument(
        "--python",
        choices=PYTHON_VARIANTS,
        help="restrict to entries that apply to this Python cell; omit to apply every "
        "entry regardless of Python",
    )
    ap.add_argument(
        "--validate",
        metavar="PYTORCH_ROOT",
        type=Path,
        help="fail if a whole-file entry has no test/<name>.py in this checkout; warn on "
        "a per-test entry whose file or test it lacks",
    )
    ap.add_argument(
        "--deselect-args",
        action="store_true",
        help="print this job's per-test entries as pytest --deselect args (for "
        "PYTEST_ADDOPTS) instead of the --exclude args",
    )
    args = ap.parse_args(argv)
    try:
        names = names_for(args.job, entries, args.cuda, args.python)
    except ValueError as e:
        print(f"known_failing: {e}", file=sys.stderr)
        return 2
    if args.validate is not None:
        cell = [(n, e) for n, e in _flat(entries) if applies(e, args.job, args.cuda, args.python)]
        bad = missing_from(args.validate, sorted({n for n, e in cell if not e.tests}))
        if bad:
            print(
                "known_failing: not in this PyTorch checkout (stale or misspelled?): "
                + ", ".join(bad),
                file=sys.stderr,
            )
            return 2
        # stdout carries the --exclude args, so the annotation goes to stderr.
        lacking = missing_from(args.validate, sorted({n for n, e in cell if e.tests}))
        lacking += missing_tests(args.validate, args.job, entries, args.cuda, args.python)
        if lacking:
            print(
                "::warning title=known-failing::per-test entries this PyTorch checkout "
                "lacks (stale, misspelled, or newer than the checkout): " + ", ".join(lacking),
                file=sys.stderr,
            )
    if args.deselect_args:
        print(" ".join(deselect_args_for(args.job, entries, args.cuda, args.python)))
        return 0
    if names:
        print("--exclude " + " ".join(names))
    return 0


if __name__ == "__main__":
    sys.exit(main())
