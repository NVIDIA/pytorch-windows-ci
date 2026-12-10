# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for ``select_cells.py``.

This decides which Python versions a release carries once signing and
validation have run. The cases that matter are the two ways it can be wrong:
holding every version back because one failed, and letting in a version that
did not pass. See Note [One cell failing does not hold back the others].
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import select_cells as sc  # noqa: E402
from build_run import BuildRunError, GitHubApi  # noqa: E402

REPO = "NVIDIA/pytorch-windows-ci"
LABELS = ("py311", "py312", "py313", "py314", "py314t")


def cell(label: str) -> dict:
    return {"version": sc.label_to_version(label), "label": label, "artifact_id": 1, "artifact_digest": "d" * 64,
            "files": {f"torch-{label}.whl": "a" * 64}}


CELLS = [cell(label) for label in LABELS]


def job(label: str, stage: str, conclusion: str | None = "success", status: str = "completed") -> dict:
    return {"name": f"sign and publish / woa-{label}-cu135-sign / {stage}", "status": status, "conclusion": conclusion}


def jobs(**overrides: tuple[str, str]) -> list[dict]:
    """Every cell signed and validated, except `label=(sign, validate)` conclusions."""
    out = [{"name": "sign and publish / resolve build run", "status": "completed", "conclusion": "success"},
           {"name": "woa-py313-cu135-arm64-test / test (shard 1/4)", "status": "completed", "conclusion": "failure"}]
    for label in LABELS:
        signed, validated = overrides.get(label, ("success", "success"))
        out += [job(label, "sign", signed), job(label, "validate", validated)]
    return out


def labels(cells: list[dict]) -> list[str]:
    return [c["label"] for c in cells]


def test_every_cell_that_passed_is_released() -> None:
    selected, held = sc.decide(CELLS, jobs())
    assert labels(selected) == list(LABELS) and held == {}


@pytest.mark.parametrize("failed, outcome, reason", [
    ("py314t", ("success", "failure"), "validate concluded failure"),
    ("py311", ("failure", "skipped"), "sign concluded failure; validate concluded skipped"),
    ("py313", ("success", "cancelled"), "validate concluded cancelled"),
])
def test_a_failed_cell_is_left_out_and_the_rest_are_released(failed: str, outcome: tuple, reason: str) -> None:
    selected, held = sc.decide(CELLS, jobs(**{failed: outcome}))
    assert labels(selected) == [label for label in LABELS if label != failed]
    assert held == {failed: reason}


def test_the_selected_cells_carry_their_resolved_files() -> None:
    """verify installs from these, so they must be the resolve job's records untouched."""
    selected, _ = sc.decide(CELLS, jobs(py312=("success", "failure")))
    assert selected == [c for c in CELLS if c["label"] != "py312"]


def test_nothing_is_released_when_no_cell_passed() -> None:
    failed = {label: ("success", "failure") for label in LABELS}
    with pytest.raises(BuildRunError, match="no cell both signed and validated"):
        sc.decide(CELLS, jobs(**failed))


@pytest.mark.parametrize("requested", ["3.14t", "3.13,3.14t"])
def test_a_requested_cell_that_failed_releases_nothing(requested: str) -> None:
    """See Note [Asking for a cell that cannot be released is an error]."""
    with pytest.raises(BuildRunError, match=r"requested cells cannot be released: 3\.14t: validate concluded failure"):
        sc.decide(CELLS, jobs(py314t=("success", "failure")), python_versions=requested)


def test_a_request_whose_cells_all_passed_is_released() -> None:
    requested = [cell("py313")]
    selected, held = sc.decide(requested, jobs(py314t=("success", "failure")), python_versions="3.13")
    assert labels(selected) == ["py313"] and held == {}


@pytest.mark.parametrize("listing, waiting", [
    ([j for j in jobs() if j["name"] != job("py312", "validate")["name"]], "py312: no validate job"),
    ([job("py312", "validate", None, "in_progress") if j["name"] == job("py312", "validate")["name"] else j
      for j in jobs()], "py312: validate is in_progress"),
])
def test_an_unsettled_cell_is_waited_for_not_left_out(listing: list[dict], waiting: str) -> None:
    """See Note [Only a definite failure leaves a cell out]."""
    with pytest.raises(sc.Pending, match=waiting):
        sc.decide(CELLS, listing)


def test_a_duplicated_job_is_refused() -> None:
    with pytest.raises(BuildRunError, match="more than one validate job"):
        sc.decide(CELLS, jobs() + [job("py313", "validate")])


@pytest.mark.parametrize("name, expected", [
    ("sign and publish / woa-py314t-cu135-sign / validate", ("py314t", "validate")),
    ("woa-py313-cu135-sign / sign", ("py313", "sign")),
    ("sign and publish / woa-py313-cu135-verify / verify", None),
    ("woa-py313-cu135-arm64-test / test (shard 1/4)", None),
    ("woa-py313-cu135-build / build", None),
])
def test_only_sign_and_validate_jobs_count(name: str, expected: tuple | None) -> None:
    match = sc._STAGE_JOB.match(name)
    assert (match.groups() if match else None) == expected


def run_main(tmp_path: Path, monkeypatch, listings: list[list[dict]], *extra: str) -> tuple[int, dict[str, str]]:
    calls = iter(listings)
    monkeypatch.setattr(GitHubApi, "jobs", lambda self, run_id: next(calls))
    monkeypatch.setenv("CELLS", json.dumps(CELLS))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    out = tmp_path / "out"
    code = sc.main(["--repository", REPO, "--run-id", "4242", "--github-output", str(out), *extra],
                   sleep=lambda _: None)
    lines = dict(line.split("=", 1) for line in out.read_text().splitlines()) if out.exists() else {}
    return code, lines


def test_main_writes_the_released_cells_and_warns_about_the_rest(tmp_path: Path, monkeypatch, capsys) -> None:
    code, lines = run_main(tmp_path, monkeypatch, [jobs(py314t=("success", "failure"))])
    assert code == 0
    assert lines["labels"] == "py311 py312 py313 py314"
    assert labels(json.loads(lines["cells"])) == ["py311", "py312", "py313", "py314"]
    assert "::warning title=release cells::py314t is left out of the release: validate concluded failure" in \
        capsys.readouterr().out


def test_main_waits_for_a_lagging_listing(tmp_path: Path, monkeypatch) -> None:
    lagging = [j for j in jobs() if j["name"] != job("py311", "validate")["name"]]
    code, lines = run_main(tmp_path, monkeypatch, [lagging, lagging, jobs()])
    assert code == 0 and lines["labels"] == " ".join(LABELS)


def test_main_gives_up_on_jobs_that_never_settle(tmp_path: Path, monkeypatch, capsys) -> None:
    lagging = [j for j in jobs() if j["name"] != job("py311", "validate")["name"]]
    code, lines = run_main(tmp_path, monkeypatch, [lagging] * 3, "--attempts", "3")
    assert code == 1 and lines == {}
    assert "never settled: py311: no validate job" in capsys.readouterr().err


def test_main_fails_closed_when_nothing_passed(tmp_path: Path, monkeypatch) -> None:
    failed = {label: ("success", "failure") for label in LABELS}
    code, lines = run_main(tmp_path, monkeypatch, [jobs(**failed)])
    assert code == 1 and lines == {}
