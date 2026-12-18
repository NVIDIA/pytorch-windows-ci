#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""Decide whether a WoA build run's wheels may enter signing, and which cells.

`_woa-sign-publish.yml` signs and publishes the wheels of a build run: the
nightly's or the release workflow's own, while its tests are still running, or
an earlier one by id from `windows-woa-publish.yml` where a repository carries
it. This is the step that
decides whether that run is one whose output we are willing to put our
signature on.

Note [Only our own scheduled or dispatched builds are signable]
    A build started by `repository_dispatch` is the relayed-PR path: it built a
    PyTorch pull request, and its wheels must never be signed or published.
    A run whose head repository is not this one - a
    fork - is excluded the same way, as is any workflow other than the two build
    orchestrators. These are properties of the run as GitHub records them, not of
    anything the run itself wrote, so a build cannot talk its way past them.

Note [Each build workflow publishes only to its own channel]
    The nightly builds `.dev<date>` wheels from upstream `main`; the release
    workflow builds dateless wheels from the commits a reviewed request names
    (release_request.py). Each one's wheels may go to its own channel, or to a
    rehearsal, and nowhere else, so a nightly build can never be put on
    `nvtorch_oot` and a release build never on `nvtorch_oot_nightly`.

    `release` is also refused outside RELEASE_REPOSITORY. A copy of these
    workflows anywhere else - a fork, or a repository that rehearses them with a
    manual publisher taking any run id and channel - would otherwise claim this
    repository's filenames on `nvtorch_oot` for good.

Note [A release publishes every cell or none]
    A nightly may go out without a cell that failed: tomorrow's nightly brings
    it back. A release cannot. Its GitHub Release is immutable, a cell missing
    from it can never join it (Note [A cell cannot join its release late] in
    github_release.py), and release_request.py will not build the version
    again. So a `release` publication refuses a run in which any cell's build
    did not succeed, or a request for fewer cells than built. The release
    workflow also names every cell in `python-versions`, so a cell that fails to
    sign or validate stops select_cells.py the same way. Either way it stops
    before the GitHub Release exists, and "Re-run failed jobs" can try again.

Note [Only default-branch builds are signable, in every channel]
    A dispatched build from a feature branch runs that branch's build scripts,
    which nobody has reviewed. The environments' branch policies cannot stop it
    being signed: they check the ref of the publication run, not of the build.
    So the build's own branch is checked here, for a rehearsal too - a rehearsal
    still signs with the production identity.

Note [Per-cell build success, not run success]
    The run's conclusion also covers the test shards, which run for hours after
    the build and routinely fail on a nightly. Requiring the whole run to pass
    would block nearly every publication on an unrelated flaky test, and the
    nightly's own publication, which runs alongside its tests, could never see
    a concluded run at all. So each
    cell is judged on its own build job: `woa-<label>-cu135-build / build`, or
    `/ cross-build` for a `build-host: cross` run, must have concluded
    `success`, and its wheel artifact must still exist.

Note [Asking for a cell that cannot be published is an error]
    With `--python-versions`, every requested version must be publishable. A
    request for 3.12 when the 3.12 build failed stops here, rather than quietly
    publishing the other cells and leaving someone to notice the gap later.

Note [Sign the build job's own upload, by id]
    Any job in a run can replace that run's artifacts, the WoA test shards
    included, and the attestation check only covers files after signing. So a
    cell's wheel artifact must have been created while its build job ran, and
    the sign job downloads it by the id recorded here. Replacing an artifact
    gives it a new id, so a wheel swapped in after the build job finished fails
    that download instead of being signed - however long afterwards a
    "Re-run failed jobs" restarts signing.

Note [The unsigned files are hashed before signing, on a hosted runner]
    GitHub records an artifact's SHA-256 when its job uploads it. This script
    runs in the resolve job, on a GitHub-hosted runner with no signing identity:
    it downloads each cell's artifact, refuses it unless it hashes to that
    recorded digest, and records the SHA-256 of every file inside. The sign job
    receives those hashes as a job output, which no other job can alter, and
    refuses to ask for a signing token unless its own download matches them. So
    what Azure signs is byte for byte what the build job uploaded.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import IO, Callable

BUILD_WORKFLOW = ".github/workflows/windows-woa-build-test.yml"
RELEASE_WORKFLOW = ".github/workflows/windows-woa-release.yml"
# See Note [Each build workflow publishes only to its own channel].
CHANNELS_BY_WORKFLOW = {
    BUILD_WORKFLOW: ("rehearsal", "nightly"),
    RELEASE_WORKFLOW: ("rehearsal", "release"),
}
RELEASE_REPOSITORY = "NVIDIA/pytorch-windows-ci"
TRUSTED_EVENTS = ("schedule", "workflow_dispatch")
_LABEL = re.compile(r"^py3(\d+)(t?)$")
_ARTIFACT = re.compile(r"^woa-(py3\d+t?)-cu135-(\d+)$")
_BUILD_JOB = re.compile(r"^woa-(py3\d+t?)-cu135-build / (?:cross-)?build$")
_DIGEST = re.compile(r"^sha256:([0-9a-f]{64})$")

Runner = Callable[..., subprocess.CompletedProcess]


class BuildRunError(ValueError):
    pass


def label_to_version(label: str) -> str:
    """`py313` -> `3.13`, `py314t` -> `3.14t`."""
    match = _LABEL.match(label)
    if match is None:
        raise BuildRunError(f"not a python label: {label!r}")
    return f"3.{match.group(1)}{match.group(2)}"


def _timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _build_jobs_upload(label: str, job: dict, artifact: dict) -> int:
    """The artifact's id, if its build job created it. See Note [Sign the build job's own upload, by id]."""
    started, completed = _timestamp(job.get("started_at")), _timestamp(job.get("completed_at"))
    created = _timestamp(artifact.get("created_at"))
    if not (started and completed and created and started <= created <= completed):
        raise BuildRunError(
            f"{label}: wheel artifact {artifact.get('id')} was created {artifact.get('created_at')}, outside its "
            f"build job ({job.get('started_at')} to {job.get('completed_at')}); refusing to sign a replaced artifact"
        )
    return int(artifact["id"])


def _recorded_digest(label: str, artifact: dict) -> str:
    match = _DIGEST.match(str(artifact.get("digest") or ""))
    if match is None:
        raise BuildRunError(f"{label}: wheel artifact {artifact.get('id')} has no SHA-256 recorded by GitHub")
    return match.group(1)


def _sha256(stream: IO[bytes]) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        digest.update(chunk)
    return digest.hexdigest()


def upload_files(cell: dict, archive: Path) -> dict[str, str]:
    """SHA-256 of every file in a cell's artifact archive, which must hash to GitHub's recorded digest.

    See Note [The unsigned files are hashed before signing, on a hosted runner].
    """
    with archive.open("rb") as handle:
        actual = _sha256(handle)
    if actual != cell["artifact_digest"]:
        raise BuildRunError(f"{cell['label']}: artifact {cell['artifact_id']} downloaded as sha256:{actual}, "
                            f"but GitHub recorded sha256:{cell['artifact_digest']} when the build job uploaded it")
    files = {}
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            if not info.is_dir():
                with zf.open(info) as member:
                    files[info.filename] = _sha256(member)
    if not any(name.endswith(".whl") for name in files):
        raise BuildRunError(f"{cell['label']}: artifact {cell['artifact_id']} holds no wheels")
    return files


def resolve(
    run: dict,
    jobs: list[dict],
    artifacts: list[dict],
    *,
    repository: str,
    channel: str,
    default_branch: str,
    python_versions: str = "",
) -> dict:
    """The build run's identity and the cells whose wheels may be signed."""
    run_id = str(run.get("id", ""))
    problems = []
    path = str(run.get("path", ""))
    workflow = next((w for w in CHANNELS_BY_WORKFLOW if path.endswith(w)), None)
    if workflow is None:
        problems.append(f"run {run_id} is {run.get('path')!r}, not {' or '.join(CHANNELS_BY_WORKFLOW)}")
    elif channel not in CHANNELS_BY_WORKFLOW[workflow]:
        problems.append(f"a {workflow} build cannot be published to the {channel!r} channel")
    if channel == "release" and repository != RELEASE_REPOSITORY:
        problems.append(f"only {RELEASE_REPOSITORY} publishes to the 'release' channel, not {repository!r}")
    head_repository = (run.get("head_repository") or {}).get("full_name")
    if head_repository != repository:
        problems.append(f"run {run_id} built {head_repository!r}, not {repository!r}")
    if run.get("event") not in TRUSTED_EVENTS:
        problems.append(f"run {run_id} was triggered by {run.get('event')!r}; only {list(TRUSTED_EVENTS)} builds are signable")
    if run.get("head_branch") != default_branch:
        problems.append(f"only {default_branch} builds are signable, but run {run_id} built {run.get('head_branch')!r}")
    if problems:
        raise BuildRunError("; ".join(problems))

    build_jobs = {m.group(1): j for j in jobs
                  if (m := _BUILD_JOB.match(j.get("name", ""))) and j.get("conclusion") == "success"}
    built = set(build_jobs)
    uploads = {
        m.group(1): a
        for a in artifacts
        if (m := _ARTIFACT.match(a.get("name", ""))) and m.group(2) == run_id and not a.get("expired")
    }
    available = set(uploads)
    eligible = sorted(built & available, key=lambda label: (label_to_version(label).rstrip("t"), label))

    if python_versions.strip():
        wanted = {v.strip() for v in python_versions.split(",") if v.strip()}
        by_version = {label_to_version(label): label for label in eligible}
        missing = sorted(wanted - set(by_version))
        if missing:
            reasons = []
            for version in missing:
                label = "py" + version.replace(".", "")
                if label not in built:
                    reasons.append(f"{version}: its build job did not succeed")
                elif label not in available:
                    reasons.append(f"{version}: its wheel artifact is missing or expired")
                else:
                    reasons.append(f"{version}: not a known cell")
            raise BuildRunError("requested cells cannot be published: " + "; ".join(reasons))
        eligible = [by_version[v] for v in sorted(wanted, key=lambda v: (v.rstrip("t"), v))]

    if channel == "release":
        cells = {m.group(1) for j in jobs if (m := _BUILD_JOB.match(j.get("name", "")))}
        left_out = sorted(cells - set(eligible), key=lambda label: (label_to_version(label).rstrip("t"), label))
        if left_out:
            raise BuildRunError(f"a release publishes every cell or none (see Note [A release publishes every cell "
                                f"or none]), but {', '.join(map(label_to_version, left_out))} would be left out")

    if not eligible:
        raise BuildRunError(f"run {run_id} has no cell with a successful build and an unexpired wheel artifact")
    return {
        "run_id": run_id,
        "head_sha": run.get("head_sha", ""),
        "head_branch": run.get("head_branch", ""),
        "event": run.get("event", ""),
        "html_url": run.get("html_url", ""),
        "cells": [
            {"version": label_to_version(label), "label": label,
             "artifact_id": _build_jobs_upload(label, build_jobs[label], uploads[label]),
             "artifact_digest": _recorded_digest(label, uploads[label])}
            for label in eligible
        ],
    }


def hash_uploads(api: "GitHubApi", cells: list[dict], work_dir: Path) -> None:
    """Add each cell's `files`, one archive on disk at a time."""
    work_dir.mkdir(parents=True, exist_ok=True)
    for cell in cells:
        archive = work_dir / f"{cell['artifact_id']}.zip"
        try:
            api.download(cell["artifact_id"], archive)
            cell["files"] = upload_files(cell, archive)
        finally:
            archive.unlink(missing_ok=True)


class GitHubApi:
    def __init__(self, repository: str, runner: Runner = subprocess.run):
        self.repository = repository
        self._run = runner

    def _get(self, path: str):
        proc = self._run(["gh", "api", path], capture_output=True, text=True)
        if proc.returncode != 0:
            raise BuildRunError(f"gh api {path} failed: {proc.stderr.strip()}")
        return json.loads(proc.stdout)

    def _paged(self, path: str, key: str) -> list[dict]:
        items: list[dict] = []
        for page in range(1, 11):
            chunk = self._get(f"{path}?per_page=100&page={page}").get(key, [])
            items += chunk
            if len(chunk) < 100:
                break
        return items

    def run(self, run_id: str) -> dict:
        return self._get(f"repos/{self.repository}/actions/runs/{run_id}")

    def jobs(self, run_id: str) -> list[dict]:
        return self._paged(f"repos/{self.repository}/actions/runs/{run_id}/jobs", "jobs")

    def artifacts(self, run_id: str) -> list[dict]:
        return self._paged(f"repos/{self.repository}/actions/runs/{run_id}/artifacts", "artifacts")

    def download(self, artifact_id: int, dest: Path) -> None:
        with dest.open("wb") as handle:
            proc = self._run(["gh", "api", f"repos/{self.repository}/actions/artifacts/{artifact_id}/zip"],
                             stdout=handle, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            detail = proc.stderr.decode(errors="replace").strip() if proc.stderr else f"exit {proc.returncode}"
            raise BuildRunError(f"downloading artifact {artifact_id} failed: {detail}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--channel", required=True, choices=("rehearsal", "nightly", "release"))
    parser.add_argument("--default-branch", required=True)
    parser.add_argument("--python-versions", default="")
    parser.add_argument("--work-dir", type=Path, default=Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()),
                        help="where each artifact archive is held while it is hashed")
    parser.add_argument("--github-output", help="append step outputs to this file")
    args = parser.parse_args(argv)
    try:
        if not args.run_id.isdigit():
            raise BuildRunError(f"build run id must be numeric: {args.run_id!r}")
        api = GitHubApi(args.repository)
        result = resolve(
            api.run(args.run_id), api.jobs(args.run_id), api.artifacts(args.run_id),
            repository=args.repository, channel=args.channel,
            default_branch=args.default_branch, python_versions=args.python_versions,
        )
        hash_uploads(api, result["cells"], args.work_dir / "uploads")
    except (BuildRunError, json.JSONDecodeError, OSError, zipfile.BadZipFile) as err:
        print(f"::error title=build run::{err}", file=sys.stderr)
        return 1
    labels = ", ".join(c["label"] for c in result["cells"])
    print(f"build run {result['run_id']} ({result['event']} on {result['head_branch']} @ {result['head_sha']}): {labels}")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"cells={json.dumps(result['cells'], separators=(',', ':'))}\n")
            for key in ("run_id", "head_sha", "head_branch", "event"):
                handle.write(f"{key.replace('_', '-')}={result[key]}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
