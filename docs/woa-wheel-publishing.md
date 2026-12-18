<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: MIT -->

# WoA wheel signing and publication

How the WoA nightly signs and validates the Windows-on-Arm wheels it built, attaches them to a
GitHub Release, and releases them through Kitmaker to `pypi.nvidia.com`.

## The chain

```
windows-woa-build-test, one run
───────────────────────────────────────────────────────────────────────────────────────────
build (WoA) ─┬─▶ test (WoA)
             │
             └─▶ publication: resolve ─▶ sign (hosted windows-2025) ─▶ validate (WoA)
                                                                          │
                                                                       select (hosted)
                                                                          │
                              Kitmaker production ◀── Kitmaker dry run ◀── GitHub Release (hosted)
                                      │
                                      └─▶ index check (hosted) ─▶ verify (WoA)
```

Each Python version is its own cell through sign and validate. `select` releases the cells that
passed both, so one version failing does not hold back the others.

A nightly signs and publishes its own wheels. Its `publication` job calls `_woa-sign-publish.yml`
as soon as the build jobs finish, alongside the tests, which publication does not wait for.
`windows-woa-release.yml` does the same for a stable PyTorch release, on the `release` channel, when
its reviewed request file asks for one (see [Releases](#releases)); there the tests start only once
publication is done, so the signed-wheel validation gets the WoA runners first. There is no
separate publication workflow and no manual trigger: the two scheduled workflows are the only way
in.

Relayed PRs never run that workflow. `upstream-pull.yml` calls `_woa-pr-build-test.yml` instead:
the nightly's build and test jobs, with no publication and no HUD reporting. GitHub makes a caller
grant every permission any nested job requests — even jobs its `if:` makes unreachable — and the
publication job requests `contents: write`, so calling the nightly would hand that grant to the PR
path. This way nothing a pull request can reach ever holds publication scope.
`test_woa_pr_pipeline.py` keeps the PR pipeline's matrix, job names and inputs identical to the
nightly's.

| Job | Workflow | Runner | Holds | What it proves |
| --- | --- | --- | --- | --- |
| build | `_woa-build.yml` | self-hosted WoA | nothing | unsigned wheels, uploaded as an artifact |
| resolve | `_woa-sign-publish.yml` | GitHub-hosted ubuntu | `actions: read` | the build run is ours, from a trusted trigger; lists the cells whose build succeeded, each with the id of the wheel artifact its build job uploaded; each artifact matches the SHA-256 GitHub recorded at upload, and every file in it is hashed |
| sign | `_woa-sign.yml` | GitHub-hosted `windows-2025` | Azure OIDC (`woa-signing`), attestation signing | the files to sign are exactly the ones resolve hashed, checked before Azure login; every native file signed + timestamped by the pinned signer, RECORD regenerated; each output file attested and hashed |
| validate | `_woa-sign.yml` | self-hosted WoA | nothing | the files are exactly the ones sign hashed; signatures re-verified; `twine check`; signed wheels install in a clean venv and run CUDA |
| select | `_woa-sign-publish.yml` | GitHub-hosted ubuntu | `actions: read` | the cells whose sign and validate jobs both succeeded, read from the Jobs API; fails if none did |
| github-release | `_woa-publish.yml` | GitHub-hosted ubuntu | `contents: write` (`woa-publish-<channel>`) | only the selected cells' files are in the release set; every signed file carries this run's signing attestation; immutable release; every asset read back by name, size and SHA-256 |
| kitmaker-dry-run | `_woa-publish.yml` | GitHub-hosted ubuntu | Kitmaker token + Charon OIDC | Kitmaker fetched and validated every wheel URL; nothing published |
| kitmaker-release | `_woa-publish.yml` | GitHub-hosted ubuntu | Kitmaker token + Charon OIDC | same payload with `upload=true`; index lists every file at the right SHA-256 |
| index-check | `_woa-publish.yml` | GitHub-hosted ubuntu | `attestations: read` | every wheel downloaded back from the index is byte for byte a release asset, with the signing job's attestation and GitHub's release attestation |
| verify | `_woa-verify.yml` | self-hosted WoA | nothing | released wheels download, match the hashes index-check verified, install and run CUDA |

Why the split: no signing or publication credential ever reaches the persistent self-hosted WoA
runners, and those runners need **no private-network endpoints at all**. The only egress they need
beyond the build is `pypi.nvidia.com` (public) for the final `verify` job. Nor does any job that
holds a credential install anything from PyPI: `twine check` runs in validate, which holds none.

How wheels move between jobs: any job in a run can replace that run's artifacts, the self-hosted
ones included, but only a job can set its own outputs. So an artifact is only ever the transport.
Each job that hands wheels on publishes the SHA-256 of every file as a job output. The job that
receives them downloads by artifact id, with GitHub's digest check on, and refuses anything that
is not exactly those files with those hashes (`digests.py`). The release report and the Kitmaker
dry run's approval reach the jobs after them as job outputs too.

Only the native binaries are signed (`.dll`, `.pyd`, `.exe`, `.node`) — Authenticode cannot sign
a zip. Wheel integrity comes from the regenerated `RECORD`, the SHA-256s in the release manifest,
and GitHub's per-asset digests.

Upstream decides how torchaudio and torchvision are tagged, and has shipped them per Python
(`cp313-cp313`), as one `cp310-abi3` wheel for every GIL Python, and since 2026-10-07 as one
`py3-none` wheel for every Python. A cell accepts an extension wheel exactly when pip on that
cell's torch interpreter would install it (`wheel_tags.py`, checked against `packaging.tags`), so
a new Python or ABI tag needs no change here; the platform tag is still fixed to `win_arm64`.
Each cell's torch must be built for the Python the cell is named for, so a wheel built for one
Python cannot arrive from two cells. A wheel that installs on several cells is signed and
validated by each of them under that one filename; the release carries a single copy, from the
lowest Python version released, and `verify` checks every cell against the copy that was
published.

## Publication gates

Checked in this order; each one fails closed:

1. **Trigger.** `_woa-sign-publish.yml` has two callers, the nightly's `publication` job and the
   release workflow's, and a PR can reach neither. Both run only for a `schedule` event. A nightly
   publishes only when the repository variable `WOA_NIGHTLY_PUBLISH` is `dry-run` or `release`; the
   release workflow takes no inputs and publishes only what `.github/woa-release.json` on `main`
   asks for, once `woa-release-approval`'s reviewers have approved the run. The pipeline the PR
   path calls requests no publication scope, and `_woa-publish.yml` itself refuses any event other
   than `schedule` and `workflow_dispatch` (which no workflow here offers).
2. **Build run.** `build_run.py` refuses any build that was not this repository's own
   `windows-woa-build-test` or `windows-woa-release` run started by `schedule` or
   `workflow_dispatch` — so a relayed-PR build (`repository_dispatch`) or a fork's build is never
   signable. Each build workflow publishes only to its own channel or a rehearsal, so a `.dev`
   nightly can never reach `nvtorch_oot`, nor a release build `nvtorch_oot_nightly`. Each cell is judged on its own
   build job, not the run's conclusion, so a flaky test shard does not block publication.
   Only default-branch builds are signable, in every channel: the environments' branch policies
   check the publication run's ref, not the build's. Signing downloads each cell's wheels by
   artifact id, and `build_run.py` hands out only the id of an artifact created while that cell's
   build job ran. A test shard, or a later re-run, that replaces the artifact gives it a new id and
   a creation time outside that window, so the replacement is refused rather than signed.
   The resolve job then downloads each artifact and refuses it unless it hashes to the SHA-256
   GitHub recorded when the build job uploaded it, and hashes every file inside. Before it
   authenticates to Azure, the sign job refuses a download that differs from those hashes in any
   file, so what gets signed is byte for byte what the build job produced.
3. **Signing.** The sign job refuses to start without `WOA_EXPECTED_SIGNER_SUBJECT`.
   `wheel_repack.py` refuses the set if any native file comes back byte-identical, and
   `verify-wheel-signatures.ps1` requires every native file to be `Valid`, timestamped, and signed
   by exactly that subject.
4. **Provenance.** `attestations.py` refuses any signed wheel, manifest or signature report
   without an attestation that `_woa-sign.yml` made on a GitHub-hosted runner in this run. Any job
   in a run can replace that run's artifacts, including the WoA validation job and, on a nightly,
   the WoA test shards, so an artifact's name proves nothing. The self-hosted jobs hold no
   `id-token`, so they cannot attest anything themselves.
5. **Validation.** The validate job takes the signed artifact by id and refuses it unless every
   file matches the hashes the sign job published. A cell is released only if its own sign *and*
   validate jobs succeeded: `select_cells.py` reads each cell's conclusions from the Jobs API,
   because `needs.sign.result` fails as soon as any one cell does. It waits for any job that has
   not finished rather than guessing, and releases nothing if no cell passed. The release job keeps
   only the selected cells' artifacts, so a failed cell's uploaded validation report never reaches
   the release set. `github_release.py` then refuses evidence from any cell that was not selected,
   any wheel that lacks a matching manifest, a passing signature report *and* a passing WoA
   validation report, all agreeing on the signed SHA-256, and refuses the set unless every
   manifest names the same build run.
6. **Release.** Nightly/release must come out `immutable: true`, and every asset must match
   locally by name (so a GitHub rename of `+cu134` is caught), size, and digest.
7. **Kitmaker.** The dry run refuses to proceed if the index already lists a filename with a
   different SHA-256. Production replays the dry-run payload with only `upload` changed, and does
   not report success until the index lists every file at the expected hash.
8. **Index.** The index serves bare `#sha256=` fragments and no signed metadata, so a fragment
   only shows the index agrees with itself. `index_check.py` downloads every wheel back from it on
   a GitHub-hosted runner and refuses any that is not byte for byte the release asset, or that
   lacks either the signing job's attestation or GitHub's release attestation. Both are verified
   against Sigstore's trusted root. `verify` installs only files matching the hashes it verified.

## Provisioning checklist

1. **Azure Artifact Signing**: the NVIDIA account and certificate profile, a signer role
   assignment, and a federated credential for this repository. The credential is built on
   GitHub's *immutable* OIDC subject, which carries numeric ids so a renamed or re-created
   repository cannot inherit it:

   ```
   repo:NVIDIA@1728152/pytorch-windows-ci@1247056079:environment:woa-signing
   ```

   That subject needs `use_immutable_subject` switched on
   (`PUT /repos/<owner>/<repo>/actions/oidc/customization/sub` with `use_default=true` and
   `use_immutable_subject=true`); the default subject will not match the credential. This
   repository was switched on 2026-09-29 at 09:44 UTC. Only `sub` changes: the CRCR relay
   identifies callers by the `repository` claim alone, and Charon's join token and policy use
   `enterprise`, `repository` and `ref`. The nightly "report … to HUD" jobs are the live check,
   since the callback action fails the job if the relay rejects the token.

   Provisioning yields six non-secret values; add them as repository variables:
   `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_ARTIFACT_SIGNING_ENDPOINT`,
   `AZURE_ARTIFACT_SIGNING_ACCOUNT`, `AZURE_ARTIFACT_SIGNING_PROFILE`. Add a seventh,
   `WOA_EXPECTED_SIGNER_SUBJECT`: the profile's exact signer-certificate subject (the certificate
   rotates; the subject does not), so a signature from any other certificate is refused. Until all
   seven exist, the sign job fails at its first step with a pointer here.
2. **Charon tenant**: one tenant file per repository — grants go to the calling repository, not
   the one hosting a reusable workflow — named in lowercase
   `gha-tenants/nvidia-pytorch-windows-ci.yaml`:

   ```yaml
   repository: NVIDIA/pytorch-windows-ci
   allowed_refs:
     - refs/heads/main
   backends:
     kitmaker-portal:
       enabled: true
       allowed_routes:
         - path: /api/v0/projects/3730/releases   # torch
           methods: [POST]
         - path: /api/v0/projects/4390/releases   # torchvision
           methods: [POST]
         - path: /api/v0/projects/4391/releases   # torchaudio
           methods: [POST]
         - path: /api/v0/status/*
           methods: [GET]
   ```

   `allowed_refs` is matched against the ref the run started from, which for the nightly and the
   release workflow is always `main`.
3. **Environments**: `woa-signing`, `woa-publish-nightly`, `woa-publish-release` and
   `woa-release-approval`, each limited to the `main` branch. A release request with
   `publish: rehearsal` also needs `woa-publish-rehearsal`. Add required reviewers to
   `woa-release-approval` only: it holds no secrets, and the release workflow's single approval job
   uses it before anything is built. `woa-publish-release` gets no reviewers, or every publication
   job would ask again; remove them only once the release workflow with its approval job is on
   `main`. **The environment protection is the only thing that restricts who can publish.**
4. **Kitmaker**: `KITMAKER_API_TOKEN` as an environment secret on `woa-publish-nightly` and on
   `woa-publish-release`, the only long-lived credential in the flow. Nothing probes the release
   environment's copy on its own: a release run's Kitmaker dry run, which submits `upload=false`,
   is its first use. The repository variable `KITMAKER_PIC` names the
   point of contact recorded on every Kitmaker release; the gate refuses any Kitmaker run without
   it, before the GitHub Release is created.
5. **Settings**: enable *immutable releases* on the repository. Nightly and release publications
   fail without it. Artifact attestations need no setup; this repository's go to the public Sigstore log.
6. **Optional variable**: `CHARON_TELEPORT_PROXY` overrides the default
   `ext-nv-prd-apps.teleport.sh:443`.
7. **Last, once everything above works**: the repository variable `WOA_NIGHTLY_PUBLISH`, which
   sets what each scheduled nightly publishes. Start at `dry-run`.

   | `WOA_NIGHTLY_PUBLISH` | Each scheduled nightly |
   | --- | --- |
   | unset, or any other value | publishes nothing |
   | `dry-run` | signs, creates the immutable nightly GitHub Release, and runs the Kitmaker dry run; nothing reaches `pypi.nvidia.com` |
   | `release` | the same, then the Kitmaker production release, the index check and `verify` |

## Running it

Each scheduled nightly publishes itself, per `WOA_NIGHTLY_PUBLISH`, to the `nightly` channel: an
immutable prerelease on GitHub, released through Kitmaker to `nvtorch_oot_nightly`, under the
`woa-publish-nightly` environment. Only the cells whose build succeeded are signed; a cell whose
build failed is left out, and the others still publish.

When a cell fails to sign or validate, the others are still released. `select cells to
release` names the missing cell in a warning and in its summary, and `verify` skips it.

The first publication should be a scheduled nightly with `WOA_NIGHTLY_PUBLISH=dry-run`: Kitmaker
fetches and validates every wheel from the release, and nothing reaches `pypi.nvidia.com`. Move to
`release` once a dry run has passed end to end. A dry run is only dry for Kitmaker: its GitHub
Release is the same public, immutable prerelease of signed wheels that `release` creates, so the
known gaps below about what gets signed and shipped apply from the first dry run.

## Releases

`windows-woa-release.yml` builds, tests and publishes a stable PyTorch release's torch, torchaudio
and torchvision wheels, for every Python cell the nightly builds, to `nvtorch_oot`. This
repository allows no manual runs, so there is no button and no input: the workflow runs every day at
08:30 UTC (14:00 IST), reads `.github/woa-release.json`, and does nothing unless that file asks for
a release that has not run yet. Releasing is merging a reviewed PR to the file; the run then waits
for one approval from the `woa-release-approval` environment's required reviewers before it builds,
and from there runs to the end unattended.

```json
{
  "schema_version": 1,
  "publish": "release",
  "attempt": 1,
  "expires": "2027-02-28",
  "justification": "PyTorch 2.16.0 GA for CUDA 13.5",
  "pytorch":     { "version": "2.16.0", "ref": "v2.16.0", "sha": "<40-hex commit>" },
  "torchaudio":  { "version": "2.16.0", "ref": "v2.16.0", "sha": "<40-hex commit>" },
  "torchvision": { "version": "0.31.0", "ref": "v0.31.0", "sha": "<40-hex commit>" }
}
```

| Field | Meaning |
| --- | --- |
| `publish` | `off` (needs no other field), `rehearsal` (draft GitHub Release, nothing published; runs in any repository), or `release` (`NVIDIA/pytorch-windows-ci` only) |
| `version`, `ref`, `sha` | per source: the wheel version, the tag (or branch) it comes from, and the commit the reviewer approved. `prep` refuses the run unless the ref still names that commit and its `version.txt` holds that version (for pytorch, whose release tags keep it, `<version>a0` too); the build checks `version.txt` again |
| `attempt` | any change to the request makes it new; bump this to build an unchanged request again |
| `expires` | the last day the request may run, at most 60 days ahead |
| `justification` | one line, recorded in the release notes |
| `packages` | optional; what the release signs and publishes, default `["torch", "torchaudio", "torchvision"]`, always including `torch`. Every package is still built and tested. Each extension left out is pinned to its `version` above (`torchvision==0.29.2+cu135`), which must already be on `nvtorch_oot`: signing validation and post-publication verification install that wheel beside the new torch. Use `["torch"]` when the extensions' current wheels already serve the new torch |

What `prep` (`scripts/publish/release_request.py`) decides:

| Request | Run |
| --- | --- |
| `publish: off`, or past `expires` | nothing |
| already ran in an earlier run (it leaves a marker artifact, kept 90 days) | nothing; re-run that run's failed jobs, or bump `attempt` |
| `release`, and this repository already has a `woa-v<version>-r*` tag | nothing; a published version can never be replaced. If Kitmaker did not finish, see *When a release stops part-way* below |
| `release` outside `NVIDIA/pytorch-windows-ci` | fails |
| a ref that no longer names its `sha`, or a `version.txt` that disagrees | fails |
| otherwise | builds the nightly's matrix from those commits, with versions `<version>+cu135`, publishes, then tests |

A release cycle:

1. When the release branches are cut, open a PR with `publish: rehearsal` and a release candidate's
   tags (e.g. `v2.16.0-rc1`). The next day's run asks for approval, builds every cell, signs a
   draft release, then runs the tests. Delete the draft afterwards.
2. For the final release, open a PR with the final tags, their commits and `publish: release`.
   The next run asks for approval as soon as `prep` has read the request: check prep's summary
   (channel, versions, commits, what ships) and approve `woa-release-approval`. Everything after
   that is unattended. The build, signing, the signed-wheel validation (its CUDA and extension smoke
   tests, in each cell's `validate` job), the GitHub Release checks and the Kitmaker dry run each
   stop the release on a failure. The full test suite starts only once publication is done, so
   check its summary afterwards.
3. Optionally set `publish` back to `off`. The already-released check and `expires` make it inert
   anyway.

A release run uses the same job and artifact names as the nightly (`test_woa_release_pipeline.py`
holds the two matrices identical), so everything from `resolve` on is the same chain.

### When a release stops part-way

A release publishes every cell or none (Note [A release publishes every cell or none] in
`build_run.py`): if any cell fails to build, sign or validate, publication stops before the GitHub
Release exists. The GitHub Release, once made, is immutable, and its `woa-v<version>-r<run>` tag is
what stops later runs building the version again. So recovery always happens in **the run that
made it**:

1. **Before the GitHub Release exists** (a build, sign, validate or `select` failure, or an
   approval that was rejected or timed out): *Re-run failed jobs* on the run, or bump `attempt`
   for a fresh build.
2. **GitHub Release made, Kitmaker dry run or production failed, the index has none of the files**:
   *Re-run failed jobs* on the same run. The release job finds its own release and carries on, and
   Kitmaker replays the same assets. A failed Kitmaker job can be re-run for GitHub's 30 days: it
   reads the release job's outputs, not artifacts. If the `github release` job itself failed after
   the release was made, its re-run downloads the signed wheels and validation reports again,
   which are kept for **14 days**, so that is the limit for this case.
3. **The index has some of the files but not all**: `kitmaker.py` refuses to continue ("partial
   publication ... resolve manually"). Ask the Kitmaker operators to complete the upload from the
   GitHub Release's assets, then re-run the failed jobs so `check the index` and `verify` run.
   Never build again: a new build has different SHA-256s for the same filenames.

Past those windows there is no automated way back: the tag cannot be undone, and the
request accepts only `X.Y.Z` versions. Finish the index by hand with the Kitmaker operators from the
GitHub Release's assets.


## Evidence

Retained as release assets (the durable copy) and as workflow artifacts:

| File | Contents |
| --- | --- |
| `release-manifest-<cell>.json` | per wheel: filename, version and tags, unsigned and signed SHA-256, per-native-file hashes, source and run identity |
| `signature-report-<cell>.json` | per wheel: every signer subject, issuer, thumbprint, expiry and timestamp authority |
| `validation-<cell>.json` | WoA runner, torch/CUDA versions, GPU name, and the wheel hashes it validated |
| `release-report.json` | release tag, URL, immutability, and each asset's download URL and SHA-256 |
| `kitmaker-dry-run.json` / `kitmaker-production.json` | exact request bodies, release UUIDs, final statuses, index state before and after |
| `pypi-verification-<cell>.json` | what was downloaded back from the index, and its checksums |
| artifact attestations (repository *Attestations*, by digest) | SLSA provenance for every signed wheel, manifest and signature report; `gh attestation verify <wheel> --repo <owner>/<repo>` checks a downloaded wheel |
| release attestation (generated by GitHub on publish) | the immutable release's tag, commit and every asset's digest; `gh release verify-asset <tag> <wheel> --repo <owner>/<repo>` checks a downloaded wheel |

## Known gaps

- **Cutover from the existing publisher.** Another pipeline still publishes each night's WoA
  wheels to `nvtorch_oot_nightly`, under the same filenames this flow produces (and with
  per-version torchaudio and torchvision wheels, which pip prefers over `abi3` or `py3-none`
  ones, so `verify` would download those instead of ours). An index holds one file per
  filename and the Kitmaker dry run refuses one the index already lists at a different SHA-256,
  so that pipeline has to stop publishing WoA wheels before this one starts, dry run included.
  Until this flow reaches `release`, `nvtorch_oot_nightly` gets no new WoA wheels.
- **Release retention.** Every publication, dry run included, adds an immutable prerelease of
  about 1.75 GiB per Python version. Nothing prunes old nightly releases yet.
- **Release write access.** Once a release is published, immutability stops anyone from
  changing or deleting its assets, this repository's own tokens included. GitHub has no
  create-only scope, though: the `contents: write` token the release job holds for those few
  minutes could still delete a whole release (its tag can never be reused), and assets are only
  locked once the draft they are uploaded to is published. A substituted asset cannot pass
  `gh release verify-asset`, because GitHub's release attestation would not list it. That is what
  index-check runs, and anyone can run it on a downloaded wheel. A deletion shows in the
  repository's audit log.
- **Index-side integrity metadata.** `pypi.nvidia.com` serves no signed metadata (no PEP 740
  attestations, no TUF), so a user who installs with plain `pip` relies on the index's own
  `#sha256=` fragments. index-check and `verify` close that gap for this pipeline. For users,
  `gh attestation verify` and `gh release verify-asset` check a downloaded wheel by hand. Having
  the index serve attestations needs its owners.
- **Cutover from the existing release publisher.** Another pipeline also publishes torch,
  torchaudio and torchvision to `nvtorch_oot`. For any release this flow ships, it must leave out
  the cu135 WoA wheels, or the Kitmaker dry run here refuses the filenames it already holds.
- **A release run shares the arm64 pool with the nightly.** It is a full build and test of every
  cell, so that night's nightly queues behind it, or it behind the nightly.
- **The approval comes before the wheels exist.** A release's one approval is on the request, not
  on built wheels: nobody looks at the build or the validation before the immutable GitHub Release
  and the Kitmaker production upload. Those rest on the automated gates above. Putting reviewers
  back on `woa-publish-release` adds a look at the result, at the cost of an approval for each of
  its three jobs.
- **Re-signing NVIDIA-signed DLLs.** The CUDA/cuDNN redistributables arrive already signed, and
  the signing step re-signs every native file (the repack requires every file to change). This
  replaces those signatures, which still needs confirming as intended.
- **Asset size headroom.** The py313 wheel set is ~1.75 GiB against GitHub's 2 GiB per-asset limit.
  Uploads over 90% of it raise a warning; over the limit they fail before anything is created.
- **Recovering a failed nightly publication.** With no manual trigger, the way back is *Re-run
  failed jobs* on that nightly, within the 14 days its wheel artifacts are kept. That also re-runs
  its failed test shards.
- **A cell left out cannot join its release later.** Once a release is published it is immutable,
  so a cell that passes only on a re-run stays out of it. The re-run verifies the existing release
  with the cells it already carries and warns about the late cell, which ships with the next
  build instead.
- **Third-party actions.** The repository allows only selected actions. `azure/login`,
  `azure/artifact-signing-action` and the two `teleport-actions/*` are not on the explicit
  allowlist and rely on the "verified Marketplace creator" rule, which is enabled. A disallowed
  `uses:` would fail the whole nightly at startup, HUD reporting included, even with
  `WOA_NIGHTLY_PUBLISH` unset. If Teleport's actions are ever refused, the fallback is starting
  `tbot` directly.
- **Test binaries in the wheel.** The published torch wheel carries 162 C++ test executables
  under `torch/test/` and 13 more in `torch/bin`: 175 of the 244 native files signed per cell,
  which takes about 10 minutes. Building with `BUILD_TEST=0`, or excluding them from the wheel,
  would cut signing volume to ~70 files per cell and stop shipping test binaries to users.
