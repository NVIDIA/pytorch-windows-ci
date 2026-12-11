<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: MIT -->

# Windows-on-Arm (WoA) PyTorch CI — operator guide

Out-of-tree CI that builds and tests **PyTorch on Windows arm64** from source, the
arm64 counterpart of the x86 `windows-rtx-build-test` flow. This is the
operator-facing guide: how to run it, what the runners must provide, and how to
read the results. For the design and the locked decisions see
[`woa-ci-plan.md`](./woa-ci-plan.md); for the PowerShell library internals see
[`tools/woa-build/README.md`](../tools/woa-build/README.md).

## Job graph

```
prep (resolve pytorch ref)                        ubuntu-latest
  └─ build  matrix(py311,py312,py313,py314,py314t,py315,py315t) woa-arm64   ── each cell:
  │         vanilla → cuda_embed → torchaudio → torchvision → upload wheel artifact
  └─ test   matrix(same cells)   [needs: build]    woa-arm64   ── per cell tier:
       │    full  (py315,py315t)                  → N run_test.py shards
       │    smoke (py311,py312,py313,py314,py314t) → one wheel smoke job
       └─ test-summary  (if: always())             ubuntu-latest
```

- **`windows-woa-build-test.yml`** — the orchestrator (nightly schedule).
- **`_woa-build.yml`** — reusable build workflow (one call per Python cell).
- **`_woa-test.yml`** — reusable test workflow (one call per Python cell). Its
  `test-tier` input, set from the matrix cell's `tier`, selects the internal
  shard matrix (`full`) or the single `smoke` job.
- `py314t` and `py315t` are the free-threaded (no-GIL) builds and produce `cp314t` / `cp315t` wheels.

### Test tiers

Every Python version is built, but only the newest, regular and free-threaded, is tested in full:

| Tier | Cells | What runs | Needs a pytorch checkout |
| --- | --- | --- | --- |
| `full` | `py315`, `py315t` | the `run_test.py` suite, `num-shards` shards | yes |
| `smoke` | `py311`, `py312`, `py313`, `py314`, `py314t` | [`scripts/woa-smoke/wheel_smoke.py`](../scripts/woa-smoke/wheel_smoke.py) in one job | no |

The smoke job installs the same wheels a full cell does (the shared
`woa-install-wheels` action), then checks that the interpreter is the one the
cell claims (including free-threading for `py314t`), torch is a CUDA 13.5 build
with kernels for the runner's GPU, and cuBLAS (fp32/fp16/bf16), cuDNN, autograd,
`torchvision.ops.nms` and a `torchaudio` spectrogram on CUDA agree with CPU. A
missing extension wheel skips its check (the build job is already red); a
present-but-broken one fails it.

To move a version between tiers, edit its `tier` in the `config` matrix **and**
`FULL_TEST_LABELS` at the top of `windows-woa-build-test.yml`, and the same
`config` matrix in `_woa-pr-build-test.yml`, in one commit — PR runs use the
nightly's tiers. `scripts/crcr/tests/test_workflow_contract.py` and
`scripts/pr-gate/tests/test_woa_pr_pipeline.py` fail lint if they disagree.
- `test` `needs: build`, so the whole build stage finishes before any test job
  starts — this also stops test jobs from starving the build stage on the shared
  runner pool.

## Running it

**`windows-woa-build-test`** runs automatically on a **nightly schedule**
(`cron: 50 9 * * *`, i.e. 09:50 UTC) — there is **no** manual
`workflow_dispatch` trigger. The time is chosen to fall after `pytorch/pytorch`
cuts the day's `nightly` commit, which normally lands between 07:35 and 08:47
UTC; running before that does not wait for the new commit, it just builds the
*previous* day's again. Every run builds and tests the **full** matrix with a
fixed config:

| Setting | Value | Meaning |
| --- | --- | --- |
| pytorch ref | `nightly` | `pytorch/pytorch` ref built + tested, resolved to a full commit SHA in `prep`. |
| python versions | `3.11,3.12,3.13,3.14,3.14t,3.15,3.15t` | Every enabled cell is built and tested at its matrix [tier](#test-tiers) (`t` = free-threaded). There is no version-subset input. |
| shards | `4` | Shard count for **full-tier** cells; **must match** the `shard:` matrix length in `_woa-test.yml` (fixed for now; see plan section 4). Smoke-tier cells always run one job. |

A nightly builds seven Python cells, then runs 4 shards each for `py315` and
`py315t` plus five short smoke jobs, all on one shared pool.

The `prep` job prints the resolved config to the run summary. Each build cell
records the concrete pytorch commit into `built_pytorch_sha.txt` inside its wheel
artifact, and the test shards check out **exactly that SHA**, so build and test
always agree on the source even when `nightly` moves mid-run.

### Source integrity (SHA pinning + HTTPS/TLS)

The pytorch source acquisition is pinned and encrypted end to end:

- **SHA pinning.** `prep` resolves the `nightly` ref to a
  **full 40-hex commit SHA** over HTTPS (`git ls-remote`) and passes that SHA to
  every build cell, so all cells build the identical commit even if `nightly`
  advances mid-run. `_woa-build.yml` additionally **rejects** any `pytorch-ref`
  that is not a 40-hex SHA (enforced even for direct reusable-workflow callers),
  and the test cells re-pin to the 40-hex `built_pytorch_sha.txt`. Because Git
  objects are content-addressed, a full-SHA checkout yields exactly that commit
  or fails.
- **HTTPS/TLS.** All checkouts use `actions/checkout` over `https://github.com`
  (TLS); there is no SSH path and credentials are not persisted
  (`persist-credentials: false`). Submodules are fetched over the same transport.

### Changing the shard count

Edit **both** the `shard: [1,2,3,4]` matrix **and** the `num-shards` input
default in `_woa-test.yml` (they must stay equal). Variable-by-runner sharding
is deferred.

## Runner requirements (`woa-arm64` pool)

There is no runner image — every runner in the shared, persistent `woa-arm64`
pool must be provisioned to the contract in [plan section 10](./woa-ci-plan.md#10-runner-preinstall-contract-paths-the-workflows-assume).
Summary:

- **PowerShell 7 (`pwsh`)** and `ninja` on `PATH`; `git` with long-path support.
- **Clean ARM64 CPython interpreters only** (`3.11`, `3.12`, `3.13`, `3.14`, `3.15` and the
  free-threaded `3.14t` / `3.15t` via `python3.14t.exe` / `python3.15t.exe`) installed `--architecture arm64` by
  the infra provisioner. **No pre-built venvs** — each job builds its own fresh,
  throwaway venv from the clean interpreter (`woa-create-venv`, under `C:\ci\woa\scratch\venv`,
  wiped by strict-clean), then installs a **role-scoped** dependency set from
  `tools/woa-build/shared/requirements/`:
  - **build** → `woa-base.txt` + `woa-build.txt` (strict; build toolchain only).
  - **test** → `woa-base.txt` + `woa-test.txt` (strict harness) + `woa-test-extended.txt`
    (best-effort domain/ONNX/solver stack — a package with no win_arm64 wheel is skipped).
  - **smoke** → `woa-base.txt` + `woa-test.txt` (strict); the smoke tier needs pytest,
    not the extended stack `run_test.py` uses.
  - `woa-base.txt` is shared: both roles need it to build sdists / JIT cpp-extension
    tests + the runtime. Nothing a job installs persists to the next job (public-facing
    runners). Rust/Cargo is preinstalled so Rust-sdist deps (`tlparse`, `lintrunner`)
    build when no win_arm64 wheel exists.
- **Toolchain (CTK 13.5):** CUDA `C:\Program Files\NVIDIA\CUDA\v13.5`, cuDNN
  `C:\Program Files\NVIDIA\CUDNN\v9.28`, MSVC arm64 `vcvarsall.bat`, APL
  (`C:\DevToolKit\APL`) + vcpkg libuv (`C:\DevToolKit\vcpkg`). These are the
  single-drive `C:` install paths every arm64 runner must provide.
- Build + test share the pool; the test runners additionally need a **GPU**
  (`woa-preflight-test` asserts `nvidia-smi`).

`woa-preflight-build` / `woa-preflight-test` verify these paths, a clean ARM64
interpreter for the cell's Python (an x64-only install fails here in seconds, not
after a 40-minute compile), and a GPU (test) at job start — **fail fast** on a
misprovisioned runner, the same-machine guarantee an in-job preflight provides.
If defaults don't match your provisioning, override via the
`WOA_*` env in the workflow or edit `tools/woa-build/shared/env/defaults/*.psd1`.

### Strict cleanup (security)

Because the runners are persistent and may be exposed to untrusted code, the
`woa-strict-clean` composite action scrubs job-produced state (the relocated
checkout `C:\pt`, build scratch including the per-job venv + pip cache, wheels,
downloaded artifacts) at **both** job start (`pre`) and end (`post`, under
`if: always()`). Preinstalled toolchains and the clean interpreters are never
touched. All checkouts use `persist-credentials: false`.

## Artifacts

| Artifact | Produced by | Contents |
| --- | --- | --- |
| `woa-<pylabel>-cu135-<run_id>` | each build cell | the `cuda_embed` torch wheel + torchaudio + torchvision wheels + `built_pytorch_sha.txt` |
| `test-reports-win-woa-arm64-<pylabel>-arm64-shard<N>-<run_id>-<attempt>` | each full-tier test shard | JUnit XML + `run_test.py` logs |
| `test-reports-win-woa-arm64-<pylabel>-arm64-smoke-<run_id>-<attempt>` | each smoke-tier cell | `wheel-smoke.xml` (JUnit). Deliberately not `-shard<N>-`, so it stays out of the HUD test counts. |
| `runner-diagnostics-woa-*` | build/test | runner diagnostics (best-effort) |

The distributable torch wheel is the `cuda_embed` one; the test job installs it
in preference to any vanilla wheel. It carries no CUDA, cuDNN or CUPTI DLLs. Its
metadata requires `cuda-toolkit`, `nvidia-cudnn-cu13` and `cuda-pathfinder`
(`ExtraInstallRequirements` in `tools/woa-build/shared/env/defaults/build-toolchain.psd1`),
and torch loads each library from those wheels at import. Every test job checks
that with `scripts/woa-smoke/cuda_wheels_check.py`.

That loader needs a PyTorch commit with pytorch/pytorch#203663 (validated on
nightly `c15adde`). An older `pytorch-ref` would build a wheel with no CUDA DLLs
and nothing to load them, so the build fails if the wheel's `torch\__init__.py`
lacks the cuda-pathfinder loader or the cuDNN preload.

Wheels are versioned to match upstream pytorch nightlies:
`<base>.dev<yyyyMMdd>+cu<cudaver>` (e.g. `torch-2.10.0.dev20260713+cu134-...whl`),
where `<base>` comes from pytorch's `version.txt` (trailing `a0` stripped),
`<yyyyMMdd>` is the run's `nightly-date`, and `<cudaver>` is the CUDA version with
dots removed. The build fails fast if any produced wheel does not carry this
`.dev<date>+cu<ver>` suffix.

## Reading results

The **`test-summary`** job (always runs, never reports a status of its own) writes
two sections to the run summary:

1. **Failed test jobs** — which build/test jobs failed, with log links
   (`aggregate_failures.py`).
2. **Aggregate failed tests across shards** — the de-duplicated failing-test list,
   per-cell and overall, showing which shard(s) each failure came from
   (`parse_failures.py`). Each shard also prints its own summary in its job log.

**A failing test turns its shard red** (x86 / `_rtx-test.yml` parity): `run_test.py`
runs with `--keep-going` / `CONTINUE_THROUGH_ERROR=1`, so the shard runs to the end even
after a failure, then exits non-zero if anything failed — the job goes **red** and the
per-shard + aggregate summaries list the failing tests. There is no triage server — the
failing tests are listed in the summary here. Red shards are
**non-blocking**: `fail-fast: false` keeps sibling shards and other cells running.

**Extension builds are non-blocking (but shown red):** torchaudio / torchvision run
with `continue-on-error: true`, so a failure doesn't skip the sibling extension or the
torch-wheel upload. A final `Reflect extension build status` gate then fails the build
job if either extension failed — so the failure **shows as a red build job** (same
principle as a failing test shard) yet never blocks the torch wheel or the other python
cells (`fail-fast: false`). The missing extension wheel simply won't be in the artifact,
and the test job warns and continues.

## Timeout bounds

Four bounds hold a hung shard, at descending granularity. The per-test and
per-shard ones are the vendored harness's; the per-process one is this repo's.

| Bound | Knob | Value | On expiry |
| --- | --- | --- | --- |
| per test | `PYTORCH_WIN_TEST_PER_TEST_TIMEOUT_SEC` (harness default) | 15 min | fails that test; the shard carries on |
| per test-file process | `PER_PROCESS_TIMEOUT_SEC`, armed by `scripts/test-bounds/pythonpath/sitecustomize.py` | 30 min | dumps all thread stacks, kills that file's process tree, logs `::error::PER_PROCESS_TIMEOUT`; the shard carries on and the file is reported failed |
| per shard | `PYTORCH_WIN_TEST_RUN_TEST_TIMEOUT_SEC` (harness watchdog) | 180 min | kills `run_test.py` and synthesizes a `WATCHDOG_TIMEOUT` JUnit naming the closest test |
| per job | `timeout-minutes` on the test job | 240 min | GitHub cancels the job; nothing is reported |

The shard watchdog is set below the harness default of 210 min so that it fires
inside the job cap — setup before `run_test.py` takes 41-45 min on this pool,
which leaves the default no room to report.

The per-process bound assumes cost-based sharding, where `run_test.py` splits
any file over 10 min into pytest shards. When the shard has no per-file costs in
`.additional_ci_files/test-times.json`, files run whole instead, so the test step
unsets `PER_PROCESS_TIMEOUT_SEC` and warns rather than arming it. Each armed
process appends a line to `PER_PROCESS_TIMEOUT_LOG`, which rides along in the
`test-reports` artifact; the `Report per-process bound coverage` step summarises
those counts. See [Test sharding](ci-details.md#test-sharding) for the seeding
step and [Timeout bounds](ci-details.md#timeout-bounds) for the x86 values.

## Troubleshooting

| Symptom | Likely cause / fix |
| --- | --- |
| `woa-preflight-build/test` fails immediately | Runner missing a section 10 path (CUDA/cuDNN), a clean ARM64 interpreter for the cell's Python, or a GPU. Re-provision or override the `WOA_*` env. |
| `woa-create-venv` fails | No ARM64 interpreter for the cell (or an x64 one shadows it), or a **strict core** package failed to install. Extended (best-effort) failures only warn. Re-provision the arm64 CPython; check the pip log in the step. |
| `WHEEL_OUT_ROOT marker not found` in an extension step | The torch build step didn't complete in the same job, or `CI_PROJECT_DIR` differs between steps. Extensions read the marker the torch step writes. |
| Test shard fails with `TORCH_IMPORT_FAILED` | The installed wheel can't load torch (e.g. a missing embedded DLL → WinError 126). A synthetic failing JUnit is emitted so the shard stays visible in the summary. |
| Shard goes non-green with `WATCHDOG_TIMEOUT` | A test hung; `run_test.py` was killed after the wall-clock cap (`RunTestTimeoutSec`). The watchdog synthesizes a JUnit naming the closest test. See [Timeout bounds](#timeout-bounds). |
| A test file fails with `PER_PROCESS_TIMEOUT` | That file's process outlived the per-process bound. Its stack dump is in the shard log above the error; the file is attributed to `run_test.py` in the summary. |
| `per-process bound NOT armed` warning | The shard has no per-file costs, so the bound self-disabled. Check the `Seed test-time stats` step. |
| `Join-Path` / parser errors in a build/test step | The library needs `pwsh` 7 — confirm the step is `shell: pwsh` and `pwsh` is on the runner. |
| A test cell is skipped | Its build cell produced no wheel (the build failed for that Python). Every Python cell always runs — there is no version-subset input. Within a cell, the jobs of the *other* tier (`smoke` in a full cell; `shard plan` / `test (shard …)` in a smoke cell) are always skipped — that is expected. |
| A smoke job fails | Its step summary lists the failing check from `wheel-smoke.xml`. An interpreter / `Py_GIL_DISABLED` mismatch means the cell installed a wheel for the wrong Python; a kernel-arch failure means the runner's GPU is not in `cuda-arch-list`; an op mismatch against CPU is a real numerical or kernel regression for that version. |

## Development

- Library internals, entrypoints, and the env contract:
  [`tools/woa-build/README.md`](../tools/woa-build/README.md).
- CI-of-CI: `lint.yml` validates workflow YAML/schema and parse-checks +
  PSScriptAnalyzer-lints `tools/woa-build/**` on every PR that touches
  `.github/**` or `tools/woa-build/**`.
- Re-vendoring: keep the four GitHub entrypoints and the `.psd1` site defaults; do
  not add GitHub-specific behaviour to the `shared`/flow scripts.
