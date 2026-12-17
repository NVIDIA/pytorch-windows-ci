# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""`windows-woa-release.yml` must build and test exactly what the nightly does.

The release workflow copies the nightly's build and test jobs rather than
calling the nightly, which has no `workflow_call` on purpose. Copies drift: a
cell enabled in the nightly but not here would ship a release without that
Python, and a renamed job or artifact would leave build_run.py finding no
cells at all. These tests hold the two in step, allow only the version inputs
to differ, and pin what the release workflow reads from its request.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
sys.path.insert(0, str(ROOT / "scripts" / "publish"))

import build_run  # noqa: E402
import release_request  # noqa: E402

NIGHTLY = "windows-woa-build-test.yml"
RELEASE = "windows-woa-release.yml"
# Inputs only a manually started nightly can set, where it has a manual trigger
# at all; the release workflow passes the value the nightly falls back to.
DISPATCH_ONLY = {
    "runner-base": ("${{ inputs.runner-base || 'woa-arm64' }}", "woa-arm64"),
    "python-versions": ("${{ inputs.python-versions }}", None),
}
# The only build inputs that differ: a release has versions where a nightly has a date.
NIGHTLY_VERSION = {"nightly-date": "${{ needs.prep.outputs.nightly-date }}"}
RELEASE_VERSION = {
    "release-version": "${{ needs.prep.outputs.torch-version }}",
    "torchaudio-release-version": "${{ needs.prep.outputs.torchaudio-version }}",
    "torchvision-release-version": "${{ needs.prep.outputs.torchvision-version }}",
}


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def on(workflow: dict) -> dict:
    # PyYAML parses the bare key `on` as the boolean True.
    return workflow[True]


@pytest.fixture(scope="module")
def nightly() -> dict:
    return load(NIGHTLY)


@pytest.fixture(scope="module")
def release() -> dict:
    return load(RELEASE)


def as_on_the_release_path(with_: dict, drop: dict | None = None) -> dict:
    out = {k: v for k, v in with_.items() if k not in (drop or {})}
    for key, (expression, value) in DISPATCH_ONLY.items():
        if out.get(key) == expression:
            if value is None:
                del out[key]
            else:
                out[key] = value
    return out


def test_the_release_workflow_has_no_hud_reporting(release: dict) -> None:
    assert set(release["jobs"]) == {"prep", "approve", "build", "test", "publication", "test-summary"}


def needs(job: dict) -> list[str]:
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else value


def test_one_approval_comes_before_anything_is_built_or_published(release: dict) -> None:
    """See the approve job's comment."""
    jobs = release["jobs"]
    approve = jobs["approve"]
    assert approve["environment"] == "woa-release-approval"
    assert needs(approve) == ["prep"] and approve["if"] == "needs.prep.outputs.go == 'true'"
    assert approve["runs-on"] == "ubuntu-latest" and approve["permissions"] == {}
    assert "uses" not in approve and "secrets" not in approve
    assert [name for name, job in jobs.items() if "environment" in job] == ["approve"]

    def upstream(name: str) -> set[str]:
        return {n for direct in needs(jobs[name]) for n in {direct, *upstream(direct)}}

    for name in set(jobs) - {"prep", "approve"}:
        assert "approve" in upstream(name), name
    assert "approve" in needs(jobs["build"]) and "approve" in needs(jobs["publication"])
    assert "needs.approve.result == 'success'" in jobs["publication"]["if"]


def test_it_runs_on_a_schedule_and_takes_no_inputs(release: dict) -> None:
    triggers = on(release)
    assert "schedule" in triggers and set(triggers) <= {"schedule", "workflow_dispatch"}
    assert not (triggers.get("workflow_dispatch") or {}).get("inputs")


@pytest.mark.parametrize("job", ["build", "test"])
def test_the_matrix_is_the_nightlys(nightly: dict, release: dict, job: str) -> None:
    assert release["jobs"][job]["strategy"] == nightly["jobs"][job]["strategy"]


@pytest.mark.parametrize("job", ["build", "test", "publication", "test-summary"])
def test_job_names_and_callees_are_the_nightlys(nightly: dict, release: dict, job: str) -> None:
    """build_run.py and select_cells.py find cells by these names."""
    for key in ("name", "uses"):
        assert release["jobs"][job].get(key) == nightly["jobs"][job].get(key), (job, key)


def test_build_gets_the_nightlys_inputs_but_release_versions(nightly: dict, release: dict) -> None:
    expected = as_on_the_release_path(nightly["jobs"]["build"]["with"], drop=NIGHTLY_VERSION) | RELEASE_VERSION
    assert release["jobs"]["build"]["with"] == expected


def test_test_gets_the_nightlys_inputs(nightly: dict, release: dict) -> None:
    assert release["jobs"]["test"]["with"] == as_on_the_release_path(nightly["jobs"]["test"]["with"])


def test_the_tests_wait_for_publication_but_not_on_its_result(nightly: dict, release: dict) -> None:
    """The WoA runners go to the signed-wheel validation first; see the test job's comment."""
    test = release["jobs"]["test"]
    assert test["needs"] == [*nightly["jobs"]["test"]["needs"], "publication"]
    assert test["if"] == nightly["jobs"]["test"]["if"] == "${{ !cancelled() && needs.build.result != 'skipped' }}"
    assert "test" not in str(release["jobs"]["publication"]["needs"])
    assert release["jobs"]["test"]["if"] == nightly["jobs"]["test"]["if"]


def test_the_summary_is_the_nightlys(nightly: dict, release: dict) -> None:
    assert release["jobs"]["test-summary"]["steps"] == nightly["jobs"]["test-summary"]["steps"]


def test_the_resolver_recognises_the_release_builds(release: dict) -> None:
    artifact = release["jobs"]["build"]["with"]["wheel-artifact"].replace(
        "${{ matrix.config.label }}", "py313").replace("${{ github.run_id }}", "900")
    assert build_run._ARTIFACT.match(artifact).groups() == ("py313", "900")
    assert build_run.RELEASE_WORKFLOW == f".github/workflows/{RELEASE}"


def test_prep_provides_what_the_later_jobs_read(release: dict) -> None:
    outputs = set(release["jobs"]["prep"]["outputs"])
    text = yaml.safe_dump({j: release["jobs"][j]["with"] for j in ("build", "test", "publication")})
    read = {part.split()[0] for part in text.split("needs.prep.outputs.")[1:]}
    assert read <= outputs, read - outputs
    step = next(s for s in release["jobs"]["prep"]["steps"] if s.get("id") == "request")
    for output, value in release["jobs"]["prep"]["outputs"].items():
        assert value == f"${{{{ steps.request.outputs.{output} }}}}", output
    script_outputs = set(release_request.outputs(_request(), release_request.Decision(True, "go")))
    assert outputs - {"num-shards"} <= script_outputs
    assert 'echo "num-shards=${NUM_SHARDS}"' in step["run"]


def _request() -> dict:
    return {
        "schema_version": 1, "publish": "release", "attempt": 1, "expires": "2027-02-15", "justification": "x",
        **{name: {"version": "1.2.3", "ref": "v1.2.3", "sha": "a" * 40} for name in release_request.SOURCES},
    }


def test_publication_asks_for_every_cell_of_the_matrix(release: dict) -> None:
    """See Note [A release publishes every cell or none] in build_run.py."""
    matrix = [c["version"] for c in release["jobs"]["build"]["strategy"]["matrix"]["config"]]
    assert release["jobs"]["publication"]["with"]["python-versions"].split(",") == matrix


def test_publication_ships_what_the_request_names(release: dict) -> None:
    """See Note [A request names what it ships] in release_request.py."""
    with_ = release["jobs"]["publication"]["with"]
    assert with_["packages"] == "${{ needs.prep.outputs.packages }}"
    assert with_["companions"] == "${{ needs.prep.outputs.companions }}"


def test_nothing_builds_unless_the_request_says_go(release: dict) -> None:
    assert release["jobs"]["build"]["if"] == "needs.prep.outputs.go == 'true'"
    assert "needs.prep.outputs.go == 'true'" in release["jobs"]["publication"]["if"]


def test_prep_reads_the_committed_request_for_this_run(release: dict) -> None:
    assert (ROOT / release["env"]["RELEASE_REQUEST"]).is_file()
    assert release["env"]["RELEASE_REPOSITORY"] == build_run.RELEASE_REPOSITORY == "NVIDIA/pytorch-windows-ci"
    step = next(s for s in release["jobs"]["prep"]["steps"] if s.get("id") == "request")
    script = " ".join(step["run"].replace("\\\n", " ").split())
    for arg in ('--request "$RELEASE_REQUEST"', '--repository "$GITHUB_REPOSITORY"',
                '--release-repository "$RELEASE_REPOSITORY"', '--run-id "$GITHUB_RUN_ID"'):
        assert arg in script, arg


def test_the_marker_outlives_any_open_request(release: dict) -> None:
    """See Note [One run per request] in release_request.py."""
    (upload,) = [s for s in release["jobs"]["prep"]["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
    assert upload["if"] == "steps.request.outputs.go == 'true'"
    assert upload["with"]["name"] == "${{ steps.request.outputs.marker }}"
    assert upload["with"]["retention-days"] == release_request.MARKER_RETENTION_DAYS > release_request.MAX_OPEN_DAYS


def test_one_release_run_at_a_time(release: dict) -> None:
    assert release["concurrency"] == {"group": "windows-woa-release", "cancel-in-progress": False}
