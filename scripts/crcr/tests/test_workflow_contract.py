"""Contract tests between the orchestrators and the HUD reporting jobs.

The reporting jobs rename things by hand: they rebuild cell names from a label
list, and they glob for artifacts by a pattern assembled from matrix values.
Nothing in GitHub Actions checks that those strings still agree with the jobs
and uploads they are meant to describe, and the failure is quiet - a pattern
that matches nothing yields a cell with no evidence, and a label list that has
drifted from the matrix either reports the wrong set or aborts at run time.

These tests read the workflows and assert the couplings hold, so the mismatch
surfaces in lint rather than in a nightly.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"

RUN_ID, RUN_ATTEMPT = "17", "2"


def load(name: str) -> dict:
    # `yaml.safe_load` resolves the `&config` / `*arch` anchors the
    # orchestrators use to keep their matrices in step, which is exactly the
    # view these tests need.
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def steps_of(workflow: dict, job: str) -> list[dict]:
    return workflow["jobs"][job]["steps"]


def find_step(steps: list[dict], predicate) -> dict:
    matches = [s for s in steps if predicate(s)]
    assert len(matches) == 1, f"expected exactly one matching step, got {len(matches)}"
    return matches[0]


def upload_artifact_template(reusable: str, job: str = "test") -> str:
    """The `name:` of the test-reports upload in one job of a reusable test workflow."""
    wf = load(reusable)
    for step in wf["jobs"][job].get("steps", []) or []:
        if "upload-artifact" not in str(step.get("uses", "")):
            continue
        name = str(step.get("with", {}).get("name", ""))
        if name.startswith("test-reports-"):
            return name
    raise AssertionError(f"no test-reports upload found in {reusable} job {job!r}")


def substitute(template: str, values: dict[str, str]) -> str:
    """Resolve `${{ ... }}` placeholders, failing loudly on an unknown one."""

    def replace(match: re.Match) -> str:
        expr = match.group(1).strip()
        if expr not in values:
            raise AssertionError(f"unhandled expression in template: ${{{{ {expr} }}}}")
        return values[expr]

    return re.sub(r"\$\{\{(.+?)\}\}", replace, template)


# --------------------------------------------------------------------------
# WoA: the label list drives both HUD rows, so it must equal the live matrix.
# --------------------------------------------------------------------------


def test_woa_python_labels_match_the_enabled_matrix():
    """`PYTHON_LABELS` names every enabled cell, and only enabled cells.

    A commented-out matrix entry produces no job at all, so a label left in
    the list makes `resolve_cell_conclusion.py` abort (it refuses to guess),
    and a cell enabled but unlisted is silently dropped from its HUD row.
    """
    wf = load("windows-woa-build-test.yml")
    declared = str(wf["env"]["PYTHON_LABELS"]).split()
    enabled = [c["label"] for c in wf["jobs"]["build"]["strategy"]["matrix"]["config"]]

    assert declared == enabled, (
        "PYTHON_LABELS and the build matrix have drifted.\n"
        f"  PYTHON_LABELS: {declared}\n"
        f"  matrix labels: {enabled}\n"
        "Enabling or disabling a Python cell must update both, in one commit."
    )


def test_woa_build_and_test_matrices_are_the_same_cells():
    """Both HUD rows are built from one label list, so one matrix must serve both."""
    wf = load("windows-woa-build-test.yml")
    build = [c["label"] for c in wf["jobs"]["build"]["strategy"]["matrix"]["config"]]
    test = [c["label"] for c in wf["jobs"]["test"]["strategy"]["matrix"]["config"]]
    assert build == test


def woa_cells() -> list[dict]:
    return load("windows-woa-build-test.yml")["jobs"]["build"]["strategy"]["matrix"]["config"]


def test_woa_every_cell_declares_a_known_tier():
    tiers = {c["label"]: c.get("tier") for c in woa_cells()}
    unknown = {label: tier for label, tier in tiers.items() if tier not in ("full", "smoke")}
    assert not unknown, f"cells with no valid `tier` (full | smoke): {unknown}"
    assert "full" in tiers.values(), "no cell runs the full suite, so the test row has no counts"


def test_woa_full_test_labels_match_the_full_tier_cells():
    """`FULL_TEST_LABELS` sets how many cells the test row expects shard reports from.

    Listing a smoke cell there reports a phantom missing cell (red row); leaving
    a full cell out drops its shards' shortfall check.
    """
    wf = load("windows-woa-build-test.yml")
    declared = str(wf["env"]["FULL_TEST_LABELS"]).split()
    full = [c["label"] for c in woa_cells() if c.get("tier") == "full"]
    assert declared == full, (
        "FULL_TEST_LABELS and the matrix `tier` fields have drifted.\n"
        f"  FULL_TEST_LABELS: {declared}\n"
        f"  tier == full:     {full}\n"
    )
    assert "${FULL_TEST_LABELS}" in str(woa_reporting_step("selected")["run"]), (
        "the expected-cell count should iterate FULL_TEST_LABELS"
    )


def test_woa_test_job_forwards_the_cell_tier():
    wf = load("windows-woa-build-test.yml")
    passed = str(wf["jobs"]["test"]["with"].get("test-tier", ""))
    assert "matrix.config.tier" in passed, (
        f"test job passes test-tier as {passed!r}; it should come from the matrix cell"
    )


def test_woa_each_reusable_job_runs_for_exactly_one_tier():
    """A job gated on neither tier would run twice as often as intended."""
    jobs = load("_woa-test.yml")["jobs"]
    gates = {name: str(job.get("if", "")) for name, job in jobs.items()}
    assert "inputs.test-tier == 'smoke'" in gates["smoke"]
    for name in ("setup", "test"):
        assert "inputs.test-tier == 'full'" in gates[name], f"{name!r} is not gated to the full tier"
    for name, gate in gates.items():
        tiers = [t for t in ("full", "smoke") if f"inputs.test-tier == '{t}'" in gate]
        assert len(tiers) == 1, f"{name!r} should be gated on exactly one tier, found {tiers}"


def test_woa_smoke_module_is_not_collected_by_lint():
    """Lint runs `pytest scripts` on a GPU-less runner; the smoke module needs a GPU."""
    run = " ".join(
        str(step.get("run", "")) for step in load("_woa-test.yml")["jobs"]["smoke"]["steps"]
    )
    match = re.search(r"oot\\(scripts\\woa-smoke\\[\w.-]+\.py)", run)
    assert match, "smoke job no longer runs a scripts/woa-smoke module"
    module = WORKFLOWS.parents[1] / Path(*match.group(1).split("\\"))
    assert module.is_file(), f"{module} does not exist"
    assert not fnmatch.fnmatch(module.name, "test_*.py")
    assert not fnmatch.fnmatch(module.name, "*_test.py")


def test_woa_shard_count_comes_from_prep():
    """The fan-out and `--expected-shards` must read the same number.

    If the test job fell back to `_woa-test.yml`'s own default, that default
    could move without `prep` following, and the reporting job would expect
    fewer shards than ran - silently losing the missing-shard check.
    """
    wf = load("windows-woa-build-test.yml")
    passed = str(wf["jobs"]["test"]["with"]["num-shards"])
    assert "needs.prep.outputs.num-shards" in passed, (
        f"test job passes num-shards as {passed!r}; it should come from prep"
    )
    assert "needs.prep.outputs.num-shards" in str(
        wf["jobs"]["report-test-crcr"]["steps"]
    ), "report-test-crcr should take --expected-shards from the same prep output"


# --------------------------------------------------------------------------
# WoA: one row aggregates every version, so the glob and the group regex have
# to agree with what `_woa-test.yml` actually uploads.
# --------------------------------------------------------------------------


def woa_artifact_names(labels: list[str], shards: int) -> list[str]:
    template = upload_artifact_template("_woa-test.yml")
    wf = load("windows-woa-build-test.yml")
    build_env = wf["jobs"]["test"]["with"]["build-environment"]
    return [
        substitute(
            template,
            {
                "inputs.build-environment": build_env,
                "inputs.python-label": label,
                "matrix.shard": str(shard),
                "github.run_id": RUN_ID,
                "github.run_attempt": RUN_ATTEMPT,
            },
        )
        for label in labels
        for shard in range(1, shards + 1)
    ]


def woa_reporting_step(step_id: str) -> dict:
    wf = load("windows-woa-build-test.yml")
    return find_step(
        steps_of(wf, "report-test-crcr"), lambda s: s.get("id") == step_id
    )


def test_woa_download_pattern_matches_every_shard_upload():
    download = woa_reporting_step("download")
    pattern = substitute(
        str(download["with"]["pattern"]),
        {"github.run_id": RUN_ID, "github.run_attempt": RUN_ATTEMPT},
    )
    names = woa_artifact_names(["py311", "py313", "py314", "py314t"], shards=4)
    assert names, "no artifact names generated"
    for name in names:
        assert fnmatch.fnmatch(name, pattern), (
            f"reporting job would not download {name!r}\n  pattern: {pattern!r}"
        )


def test_woa_download_pattern_excludes_other_runs_and_attempts():
    """The pattern is the only thing keeping a sibling run's reports out."""
    download = woa_reporting_step("download")
    pattern = substitute(
        str(download["with"]["pattern"]),
        {"github.run_id": RUN_ID, "github.run_attempt": RUN_ATTEMPT},
    )
    template = upload_artifact_template("_woa-test.yml")
    wf = load("windows-woa-build-test.yml")
    foreign = substitute(
        template,
        {
            "inputs.build-environment": wf["jobs"]["test"]["with"]["build-environment"],
            "inputs.python-label": "py313",
            "matrix.shard": "1",
            "github.run_id": "999999",
            "github.run_attempt": RUN_ATTEMPT,
        },
    )
    assert not fnmatch.fnmatch(foreign, pattern)


def woa_smoke_artifact_names(labels: list[str]) -> list[str]:
    template = upload_artifact_template("_woa-test.yml", job="smoke")
    wf = load("windows-woa-build-test.yml")
    build_env = wf["jobs"]["test"]["with"]["build-environment"]
    return [
        substitute(
            template,
            {
                "inputs.build-environment": build_env,
                "inputs.python-label": label,
                "github.run_id": RUN_ID,
                "github.run_attempt": RUN_ATTEMPT,
            },
        )
        for label in labels
    ]


def test_woa_smoke_reports_stay_out_of_the_hud_counts():
    """The test row counts full-suite shards only; smoke checks must not inflate it."""
    download = woa_reporting_step("download")
    pattern = substitute(
        str(download["with"]["pattern"]),
        {"github.run_id": RUN_ID, "github.run_attempt": RUN_ATTEMPT},
    )
    labels = [c["label"] for c in woa_cells()]
    for name in woa_smoke_artifact_names(labels):
        assert not fnmatch.fnmatch(name, pattern), (
            f"HUD download would pick up smoke report {name!r}\n  pattern: {pattern!r}"
        )


def test_woa_smoke_reports_still_reach_the_test_summary():
    wf = load("windows-woa-build-test.yml")
    download = find_step(
        steps_of(wf, "test-summary"),
        lambda s: "download-artifact" in str(s.get("uses", "")),
    )
    pattern = str(download["with"]["pattern"])
    for name in woa_smoke_artifact_names([c["label"] for c in woa_cells()]):
        assert fnmatch.fnmatch(name, pattern), f"test-summary would miss {name!r}"


def test_woa_group_regex_recovers_the_python_label():
    """Grouped aggregation depends on reading the version back off the dir name.

    If this stops matching, every shard lands in one unlabelled group and the
    versions are unioned on test identity again - understating the totals sent
    upstream by roughly the number of cells.
    """
    summarize = woa_reporting_step("results")
    run = str(summarize["run"])
    match = re.search(r"--group-regex\s+'([^']+)'", run)
    assert match, "could not find --group-regex in the summarize step"
    group_re = re.compile(match.group(1))

    labels = ["py311", "py312", "py313", "py314", "py314t"]
    for name in woa_artifact_names(labels, shards=4):
        found = group_re.search(name)
        assert found, f"group regex did not match {name!r}"
        expected = next(l for l in labels if f"-{l}-" in name)
        assert found.group("group") == expected, (
            f"{name!r} -> {found.group('group')!r}, expected {expected!r}"
        )


def test_woa_group_regex_keeps_py314_and_py314t_apart():
    """`py314` is a prefix of `py314t`; the row must not merge them."""
    summarize = woa_reporting_step("results")
    match = re.search(r"--group-regex\s+'([^']+)'", str(summarize["run"]))
    group_re = re.compile(match.group(1))

    seen = {
        group_re.search(name).group("group")
        for name in woa_artifact_names(["py314", "py314t"], shards=1)
    }
    assert seen == {"py314", "py314t"}


# --------------------------------------------------------------------------
# RTX: one row per cell, so each pattern must be scoped to its own cell.
# --------------------------------------------------------------------------


def rtx_cells() -> list[tuple[dict, dict]]:
    wf = load("windows-rtx-build-test.yml")
    matrix = wf["jobs"]["report-test-crcr"]["strategy"]["matrix"]
    return [(c, a) for c in matrix["config"] for a in matrix["arch"]]


def rtx_artifact_name(config: dict, arch: dict, shard: int) -> str:
    template = upload_artifact_template("_rtx-test.yml")
    wf = load("windows-rtx-build-test.yml")
    build_env = substitute(
        str(wf["jobs"]["test"]["with"]["build-environment"]),
        {"matrix.arch.name": arch["name"]},
    )
    return substitute(
        template,
        {
            "inputs.build-environment": build_env,
            "inputs.python-label": config["python"]["label"],
            "inputs.cuda-label": config["cuda"]["label"],
            "inputs.arch-name": arch["name"],
            "matrix.shard": str(shard),
            "github.run_id": RUN_ID,
            "github.run_attempt": RUN_ATTEMPT,
        },
    )


def rtx_download_pattern(config: dict, arch: dict) -> str:
    wf = load("windows-rtx-build-test.yml")
    download = find_step(
        steps_of(wf, "report-test-crcr"), lambda s: s.get("id") == "download"
    )
    return substitute(
        str(download["with"]["pattern"]),
        {
            "matrix.arch.name": arch["name"],
            "matrix.config.python.label": config["python"]["label"],
            "matrix.config.cuda.label": config["cuda"]["label"],
            "github.run_id": RUN_ID,
            "github.run_attempt": RUN_ATTEMPT,
        },
    )


@pytest.mark.parametrize("config,arch", rtx_cells())
def test_rtx_download_pattern_matches_its_own_shards(config, arch):
    pattern = rtx_download_pattern(config, arch)
    for shard in range(1, 6):
        name = rtx_artifact_name(config, arch, shard)
        assert fnmatch.fnmatch(name, pattern), (
            f"cell would not download its own {name!r}\n  pattern: {pattern!r}"
        )


def test_rtx_download_patterns_do_not_cross_cells():
    """One row per cell means disjoint globs; an overlap would double-count."""
    cells = rtx_cells()
    assert len(cells) > 1
    for config, arch in cells:
        pattern = rtx_download_pattern(config, arch)
        for other_config, other_arch in cells:
            if (other_config, other_arch) == (config, arch):
                continue
            for shard in range(1, 6):
                foreign = rtx_artifact_name(other_config, other_arch, shard)
                assert not fnmatch.fnmatch(foreign, pattern), (
                    f"{pattern!r} also matches another cell's {foreign!r}"
                )
