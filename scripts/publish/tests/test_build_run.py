# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for ``build_run.py``.

This decides whose wheels get our signature. The cases that matter most are the
builds that must never be signable - a relayed PR, a fork, some other workflow -
and the requests that would quietly publish less than was asked for. See Note
[Only our own scheduled or dispatched builds are signable].
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_run as br  # noqa: E402

REPO = "NVIDIA/pytorch-windows-ci"
RUN = 900
BUILD_STARTED, UPLOADED, BUILD_COMPLETED = "2026-10-04T18:16:38Z", "2026-10-04T20:28:42Z", "2026-10-04T20:30:33Z"
WHEEL = "torch-2.14.0.dev20261005+cu135-cp313-cp313-win_arm64.whl"


def artifact_id(label: str) -> int:
    return 11_000 + int(label[3:].rstrip("t")) * 10 + label.endswith("t")


def archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


UPLOAD = archive({WHEEL: b"wheel", "built_pytorch_sha.txt": b"a" * 40})


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cell(label: str) -> dict:
    return {"version": br.label_to_version(label), "label": label,
            "artifact_id": artifact_id(label), "artifact_digest": sha(UPLOAD)}


def run(**overrides) -> dict:
    data = {
        "id": RUN,
        "path": br.BUILD_WORKFLOW,
        "event": "schedule",
        "head_branch": "main",
        "head_sha": "a" * 40,
        "html_url": f"https://github.com/{REPO}/actions/runs/{RUN}",
        "head_repository": {"full_name": REPO},
    }
    data.update(overrides)
    return data


def jobs(*labels: str, failed: tuple[str, ...] = ()) -> list[dict]:
    window = {"started_at": BUILD_STARTED, "completed_at": BUILD_COMPLETED}
    out = [{"name": "resolve pytorch ref", "conclusion": "success"}]
    out += [{"name": f"woa-{label}-cu135-build / build", "conclusion": "success", **window} for label in labels]
    out += [{"name": f"woa-{label}-cu135-build / build", "conclusion": "failure", **window} for label in failed]
    out += [{"name": f"woa-{label}-cu135-arm64-test / test (shard 1/4)", "conclusion": "failure"} for label in labels]
    return out


def artifacts(*labels: str, expired: tuple[str, ...] = (), run_id: int = RUN, created: str = UPLOADED,
              digest: str | None = f"sha256:{sha(UPLOAD)}") -> list[dict]:
    def entry(label: str, is_expired: bool) -> dict:
        return {"id": artifact_id(label), "name": f"woa-{label}-cu135-{run_id}", "expired": is_expired,
                "created_at": created, "digest": digest}

    out = [entry(label, False) for label in labels] + [entry(label, True) for label in expired]
    out.append({"id": 1, "name": f"build-logs-woa-py313-{run_id}-1", "expired": False, "created_at": created})
    return out


def resolve(run_data=None, job_data=None, artifact_data=None, **kwargs):
    kwargs.setdefault("repository", REPO)
    kwargs.setdefault("channel", "nightly")
    kwargs.setdefault("default_branch", "main")
    return br.resolve(run_data or run(), job_data if job_data is not None else jobs("py313"),
                      artifact_data if artifact_data is not None else artifacts("py313"), **kwargs)


@pytest.mark.parametrize("label, version", [("py311", "3.11"), ("py313", "3.13"), ("py314t", "3.14t")])
def test_label_to_version(label: str, version: str) -> None:
    assert br.label_to_version(label) == version


def test_every_cell_that_built_is_eligible_in_version_order() -> None:
    labels = ("py314t", "py311", "py314", "py313", "py312")
    result = resolve(job_data=jobs(*labels), artifact_data=artifacts(*labels))
    assert [c["label"] for c in result["cells"]] == ["py311", "py312", "py313", "py314", "py314t"]
    assert result["cells"][-1] == cell("py314t")
    assert (result["run_id"], result["head_sha"], result["event"]) == (str(RUN), "a" * 40, "schedule")


def test_a_failed_test_shard_does_not_block_publication() -> None:
    """The run's own conclusion is never consulted - see Note [Per-cell build success, not run success]."""
    result = resolve(run(conclusion="failure"))
    assert [c["label"] for c in result["cells"]] == ["py313"]


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"event": "repository_dispatch"}, "only"),
        ({"event": "pull_request"}, "only"),
        ({"head_repository": {"full_name": "someone/fork"}}, "built 'someone/fork'"),
        ({"path": ".github/workflows/windows-rtx-build-test.yml"}, "not .github/workflows/windows-woa-build-test.yml"),
    ],
)
def test_untrusted_builds_are_never_signable(overrides: dict, message: str) -> None:
    with pytest.raises(br.BuildRunError, match=message):
        resolve(run(**overrides))


def test_a_dispatched_build_is_signable() -> None:
    assert resolve(run(event="workflow_dispatch"))["event"] == "workflow_dispatch"


@pytest.mark.parametrize("workflow, channel", [
    (br.BUILD_WORKFLOW, "rehearsal"), (br.BUILD_WORKFLOW, "nightly"),
    (br.RELEASE_WORKFLOW, "rehearsal"), (br.RELEASE_WORKFLOW, "release"),
])
def test_only_default_branch_builds_are_signable(workflow: str, channel: str) -> None:
    with pytest.raises(br.BuildRunError, match="only main builds are signable"):
        resolve(run(path=workflow, head_branch="feature/x"), channel=channel)
    assert resolve(run(path=workflow), channel=channel)["head_branch"] == "main"


@pytest.mark.parametrize("workflow, channel", [(br.BUILD_WORKFLOW, "release"), (br.RELEASE_WORKFLOW, "nightly")])
def test_a_build_publishes_only_to_its_own_channel(workflow: str, channel: str) -> None:
    """See Note [Each build workflow publishes only to its own channel]."""
    with pytest.raises(br.BuildRunError, match=f"cannot be published to the '{channel}' channel"):
        resolve(run(path=workflow), channel=channel)


@pytest.mark.parametrize("workflow", [br.BUILD_WORKFLOW, br.RELEASE_WORKFLOW])
def test_only_the_public_repository_releases(workflow: str) -> None:
    elsewhere = "example/pytorch-windows-ci-copy"
    with pytest.raises(br.BuildRunError, match=f"only {br.RELEASE_REPOSITORY} publishes to the 'release' channel"):
        resolve(run(path=workflow, head_repository={"full_name": elsewhere}), repository=elsewhere, channel="release")
    assert resolve(run(path=br.RELEASE_WORKFLOW, head_repository={"full_name": elsewhere}),
                   repository=elsewhere, channel="rehearsal")["cells"] == [cell("py313")]


def test_every_build_workflow_can_rehearse() -> None:
    assert all("rehearsal" in channels for channels in br.CHANNELS_BY_WORKFLOW.values())
    assert set(br.CHANNELS_BY_WORKFLOW) == {br.BUILD_WORKFLOW, br.RELEASE_WORKFLOW}


def test_cells_without_a_build_or_an_artifact_are_left_out() -> None:
    result = resolve(
        job_data=jobs("py313", "py312", failed=("py311",)),
        artifact_data=artifacts("py313", "py311", expired=("py312",)) + artifacts("py314", run_id=899),
    )
    assert [c["label"] for c in result["cells"]] == ["py313"]


def cross_jobs(label: str, conclusion: str) -> list[dict]:
    """With `build-host: cross` the native job is skipped and `cross-build` builds and uploads the cell."""
    window = {"started_at": BUILD_STARTED, "completed_at": BUILD_COMPLETED}
    return [{"name": f"woa-{label}-cu135-build / build", "conclusion": "skipped"},
            {"name": f"woa-{label}-cu135-build / cross-build", "conclusion": conclusion, **window}]


def test_a_cross_built_cell_is_eligible() -> None:
    assert resolve(job_data=cross_jobs("py313", "success"))["cells"] == [cell("py313")]


def test_a_failed_cross_build_is_not() -> None:
    with pytest.raises(br.BuildRunError, match="3.13: its build job did not succeed"):
        resolve(job_data=cross_jobs("py313", "failure"), python_versions="3.13")


def release(**kwargs):
    return resolve(run(path=br.RELEASE_WORKFLOW), channel="release", **kwargs)


def test_a_release_publishes_every_cell_that_built() -> None:
    """See Note [A release publishes every cell or none]."""
    result = release(job_data=jobs("py313", "py312") + cross_jobs("py314", "success"),
                     artifact_data=artifacts("py313", "py312", "py314"))
    assert [c["label"] for c in result["cells"]] == ["py312", "py313", "py314"]


@pytest.mark.parametrize("job_data, artifact_data, python_versions, left_out", [
    (jobs("py313", failed=("py312",)), artifacts("py313", "py312"), "", "3.12"),
    (jobs("py313") + cross_jobs("py314", "failure"), artifacts("py313", "py314"), "", "3.14"),
    (jobs("py313", "py312"), artifacts("py313", expired=("py312",)), "", "3.12"),
    (jobs("py313", "py312"), artifacts("py313", "py312"), "3.13", "3.12"),
])
def test_a_release_without_every_cell_is_refused(job_data, artifact_data, python_versions: str, left_out: str) -> None:
    with pytest.raises(br.BuildRunError, match=f"every cell or none.*but {left_out} would be left out"):
        release(job_data=job_data, artifact_data=artifact_data, python_versions=python_versions)
    # The same run may still rehearse with what it has.
    assert resolve(run(path=br.RELEASE_WORKFLOW), job_data, artifact_data, channel="rehearsal",
                   python_versions=python_versions)["cells"] == [cell("py313")]


def test_python_versions_selects_a_subset() -> None:
    result = resolve(job_data=jobs("py313", "py312"), artifact_data=artifacts("py313", "py312"), python_versions="3.13")
    assert result["cells"] == [cell("py313")]


@pytest.mark.parametrize("created", ["2026-10-04T20:31:00Z", "2026-10-04T18:16:00Z", None])
def test_an_artifact_its_build_job_did_not_create_is_refused(created: str | None) -> None:
    """See Note [Sign the build job's own upload, by id]: a wheel artifact replaced after the
    build finished - by a test shard, say - must stop publication, not get signed."""
    with pytest.raises(br.BuildRunError, match="py313: wheel artifact 11130 .* refusing to sign a replaced artifact"):
        resolve(artifact_data=artifacts("py313", created=created))


def test_the_window_includes_its_edges() -> None:
    for created in (BUILD_STARTED, BUILD_COMPLETED):
        assert resolve(artifact_data=artifacts("py313", created=created))["cells"][0]["artifact_id"] == 11130


@pytest.mark.parametrize("digest", [None, "", "sha1:" + "0" * 40, "sha256:" + "0" * 63])
def test_an_artifact_without_a_recorded_sha256_is_refused(digest: str | None) -> None:
    with pytest.raises(br.BuildRunError, match="py313: wheel artifact 11130 has no SHA-256 recorded by GitHub"):
        resolve(artifact_data=artifacts("py313", digest=digest))


def test_upload_files_hashes_every_file_of_a_matching_archive(tmp_path: Path) -> None:
    """See Note [The unsigned files are hashed before signing, on a hosted runner]."""
    path = tmp_path / "a.zip"
    path.write_bytes(UPLOAD)
    assert br.upload_files(cell("py313"), path) == {WHEEL: sha(b"wheel"), "built_pytorch_sha.txt": sha(b"a" * 40)}


def test_an_archive_that_is_not_the_recorded_upload_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(archive({WHEEL: b"swapped", "built_pytorch_sha.txt": b"a" * 40}))
    with pytest.raises(br.BuildRunError, match="py313: artifact 11130 downloaded as sha256:.* but GitHub recorded"):
        br.upload_files(cell("py313"), path)


def test_an_archive_without_wheels_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(archive({"built_pytorch_sha.txt": b"a" * 40}))
    with pytest.raises(br.BuildRunError, match="holds no wheels"):
        br.upload_files({**cell("py313"), "artifact_digest": sha(path.read_bytes())}, path)


def test_hash_uploads_downloads_each_artifact_and_removes_it(tmp_path: Path) -> None:
    requested = []

    def runner(command, stdout, **_):
        requested.append(command)
        stdout.write(UPLOAD)
        return subprocess.CompletedProcess(command, 0, None, b"")

    cells = [cell("py313"), cell("py314t")]
    br.hash_uploads(br.GitHubApi(REPO, runner=runner), cells, tmp_path / "uploads")
    assert requested == [["gh", "api", f"repos/{REPO}/actions/artifacts/{artifact_id(label)}/zip"]
                         for label in ("py313", "py314t")]
    assert all(c["files"][WHEEL] == sha(b"wheel") for c in cells)
    assert list((tmp_path / "uploads").iterdir()) == []


def test_a_failed_download_is_an_error_and_leaves_nothing_behind(tmp_path: Path) -> None:
    def runner(command, stdout, **_):
        stdout.write(b"partial")
        return subprocess.CompletedProcess(command, 1, None, b"HTTP 410: artifact expired")

    with pytest.raises(br.BuildRunError, match="downloading artifact 11130 failed: HTTP 410"):
        br.hash_uploads(br.GitHubApi(REPO, runner=runner), [cell("py313")], tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "requested, message",
    [
        ("3.13,3.11", "3.11: its build job did not succeed"),
        ("3.12", "3.12: its wheel artifact is missing or expired"),
    ],
)
def test_requesting_an_unpublishable_cell_is_an_error(requested: str, message: str) -> None:
    with pytest.raises(br.BuildRunError, match=message):
        resolve(job_data=jobs("py313", "py312", failed=("py311",)),
                artifact_data=artifacts("py313", expired=("py312",)), python_versions=requested)


def test_a_run_with_nothing_publishable_is_an_error() -> None:
    with pytest.raises(br.BuildRunError, match="no cell"):
        resolve(job_data=jobs(failed=("py313",)), artifact_data=artifacts("py313"))


def test_github_api_pages_through_jobs() -> None:
    pages = {1: [{"name": f"j{i}"} for i in range(100)], 2: [{"name": "last"}]}

    def runner(command, **_):
        page = int(command[2].rsplit("page=", 1)[1])
        return subprocess.CompletedProcess(command, 0, json.dumps({"jobs": pages[page]}), "")

    assert len(br.GitHubApi(REPO, runner=runner).jobs("900")) == 101


def test_main_writes_the_matrix_for_the_workflow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(br.GitHubApi, "run", lambda self, _id: run())
    monkeypatch.setattr(br.GitHubApi, "jobs", lambda self, _id: jobs("py313", "py314t"))
    monkeypatch.setattr(br.GitHubApi, "artifacts", lambda self, _id: artifacts("py313", "py314t"))
    monkeypatch.setattr(br.GitHubApi, "download", lambda self, _id, dest: dest.write_bytes(UPLOAD))
    output = tmp_path / "out"
    assert br.main(["--run-id", str(RUN), "--repository", REPO, "--channel", "nightly", "--default-branch", "main",
                    "--work-dir", str(tmp_path), "--github-output", str(output)]) == 0
    lines = dict(line.split("=", 1) for line in output.read_text().splitlines())
    files = {WHEEL: sha(b"wheel"), "built_pytorch_sha.txt": sha(b"a" * 40)}
    assert json.loads(lines["cells"]) == [{**cell("py313"), "files": files}, {**cell("py314t"), "files": files}]
    assert lines["run-id"] == str(RUN)


def test_main_publishes_nothing_when_a_download_does_not_match(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(br.GitHubApi, "run", lambda self, _id: run())
    monkeypatch.setattr(br.GitHubApi, "jobs", lambda self, _id: jobs("py313"))
    monkeypatch.setattr(br.GitHubApi, "artifacts", lambda self, _id: artifacts("py313"))
    monkeypatch.setattr(br.GitHubApi, "download", lambda self, _id, dest: dest.write_bytes(b"not the upload"))
    output = tmp_path / "out"
    assert br.main(["--run-id", str(RUN), "--repository", REPO, "--channel", "nightly", "--default-branch", "main",
                    "--work-dir", str(tmp_path), "--github-output", str(output)]) == 1
    assert "but GitHub recorded" in capsys.readouterr().err
    assert not output.exists()


def test_main_rejects_a_non_numeric_run_id(capsys) -> None:
    assert br.main(["--run-id", "12;rm", "--repository", REPO, "--channel", "nightly", "--default-branch", "main"]) == 1
    assert "::error title=build run::" in capsys.readouterr().err
