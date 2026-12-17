# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for ``release_request.py``.

The schedule fires every day, so what matters most is what makes a run build:
an `off`, expired, already-run or already-released request must do nothing, and
a `release` outside the public repository, or a request whose refs no longer
name the reviewed commits, must fail rather than build.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import urllib.error
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import release_request as rr  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
PUBLIC, ELSEWHERE = "NVIDIA/pytorch-windows-ci", "example/pytorch-windows-ci-copy"
TODAY = date(2027, 1, 20)
SHAS = {"pytorch": "a" * 40, "torchaudio": "b" * 40, "torchvision": "c" * 40}
VERSIONS = {"pytorch": "2.16.0", "torchaudio": "2.16.0", "torchvision": "0.31.0"}
REFS = {"pytorch": "v2.16.0", "torchaudio": "v2.16.0", "torchvision": "v0.31.0"}


def request(**overrides) -> dict:
    data = {
        "schema_version": 1,
        "publish": "release",
        "attempt": 1,
        "expires": "2027-02-15",
        "justification": "PyTorch 2.16.0 GA, cu135",
        **{name: {"version": VERSIONS[name], "ref": REFS[name], "sha": SHAS[name]} for name in rr.SOURCES},
    }
    data.update(overrides)
    return data


def decide(data: dict | None = None, *, repository: str = PUBLIC, run_id: str = "500",
           markers: list[dict] | None = None, tags: list[str] | None = None) -> rr.Decision:
    asked = {}

    def find_markers(name: str) -> list[dict]:
        asked["marker"] = name
        return markers or []

    def find_tags(prefix: str) -> list[str]:
        asked["tags"] = prefix
        return tags or []

    decision = rr.decide(rr.parse(json.dumps(data or request())), today=TODAY, repository=repository,
                         release_repository=PUBLIC, run_id=run_id, markers=find_markers, release_tags=find_tags)
    decide.asked = asked
    return decision


def marker(run_id: int, expired: bool = False) -> dict:
    return {"id": 7, "name": "x", "expired": expired, "workflow_run": {"id": run_id}}


# --------------------------------------------------------------------------
# Shape.
# --------------------------------------------------------------------------


def test_the_committed_request_parses() -> None:
    rr.parse((ROOT / ".github" / "woa-release.json").read_text(encoding="utf-8"))


def test_an_off_request_needs_nothing_else() -> None:
    assert rr.parse('{"schema_version": 1, "publish": "off"}')["publish"] == "off"


@pytest.mark.parametrize("text, message", [
    ("not json", "not valid JSON"),
    ("[]", "JSON object"),
    ('{"schema_version": 2, "publish": "off"}', "schema_version"),
    ('{"schema_version": 1, "publish": "nightly"}', "publish must be one of"),
    ('{"schema_version": 1, "publish": "off", "pubilsh": "release"}', "unknown keys"),
])
def test_malformed_requests_are_refused(text: str, message: str) -> None:
    with pytest.raises(rr.RequestError, match=message):
        rr.parse(text)


@pytest.mark.parametrize("overrides, message", [
    ({"attempt": 0}, "attempt"),
    ({"attempt": True}, "attempt"),
    ({"expires": "15/02/2027"}, "expires"),
    ({"justification": ""}, "justification"),
    ({"justification": "two\nlines"}, "justification"),
    ({"pytorch": {"version": "2.16.0", "ref": "v2.16.0"}}, "pytorch must have exactly"),
    ({"pytorch": {"version": "2.16.0a0", "ref": "v2.16.0", "sha": "a" * 40}}, "pytorch.version"),
    ({"torchvision": {"version": "0.31.0", "ref": "v0.31.0; rm -rf /", "sha": "c" * 40}}, "torchvision.ref"),
    ({"pytorch": {"version": "2.16.0", "ref": "refs/tags/v2.16.0", "sha": "a" * 40}}, "pytorch.ref"),
    ({"torchaudio": {"version": "2.16.0", "ref": "v2.16.0", "sha": "b" * 12}}, "torchaudio.sha"),
])
def test_a_live_request_must_be_complete_and_exact(overrides: dict, message: str) -> None:
    with pytest.raises(rr.RequestError, match=message):
        rr.parse(json.dumps(request(**overrides)))


def test_a_missing_key_is_named() -> None:
    data = request()
    del data["expires"]
    with pytest.raises(rr.RequestError, match="missing 'expires'"):
        rr.parse(json.dumps(data))


def test_the_digest_ignores_formatting_but_not_content() -> None:
    data = request()
    assert rr.digest(rr.parse(json.dumps(data, indent=4))) == rr.digest(rr.parse(json.dumps(data)))
    assert rr.digest(request(attempt=2)) != rr.digest(data)
    assert rr.marker_name(data) == rr.MARKER_PREFIX + rr.digest(data)


# --------------------------------------------------------------------------
# Go or no-go.
# --------------------------------------------------------------------------


def test_a_new_release_request_builds() -> None:
    decision = decide()
    assert decision.go
    assert decide.asked == {"marker": rr.marker_name(request()), "tags": "woa-v2.16.0-r"}


def test_off_does_nothing_and_asks_nothing() -> None:
    assert decide({"schema_version": 1, "publish": "off"}) == rr.Decision(False, "the request's `publish` is `off`")
    assert decide.asked == {}


def test_a_release_outside_the_public_repository_is_refused() -> None:
    with pytest.raises(rr.RequestError, match="runs only in NVIDIA/pytorch-windows-ci"):
        decide(repository=ELSEWHERE)


def test_a_rehearsal_runs_anywhere_and_ignores_published_tags() -> None:
    decision = decide(request(publish="rehearsal"), repository=ELSEWHERE, tags=["woa-v2.16.0-r1"])
    assert decision.go
    assert "tags" not in decide.asked


def test_an_expired_request_does_nothing() -> None:
    assert not decide(request(expires="2027-01-19")).go
    assert decide(request(expires="2027-01-20")).go


def test_a_request_cannot_stay_open_longer_than_its_marker_lives() -> None:
    assert rr.MAX_OPEN_DAYS < rr.MARKER_RETENTION_DAYS
    assert decide(request(expires="2027-03-21")).go
    with pytest.raises(rr.RequestError, match="more than 60 days away"):
        decide(request(expires="2027-03-22"))


def test_a_request_that_already_ran_does_nothing() -> None:
    decision = decide(markers=[marker(321)])
    assert not decision.go and "run 321" in decision.reason and "attempt" in decision.reason


def test_a_rerun_is_not_held_back_by_its_own_marker() -> None:
    assert decide(run_id="321", markers=[marker(321)]).go


def test_an_expired_marker_does_not_count() -> None:
    assert decide(markers=[marker(321, expired=True)]).go


def test_a_published_version_is_never_built_again() -> None:
    decision = decide(request(attempt=5), tags=["woa-v2.16.0-r777"])
    assert not decision.go and "woa-v2.16.0-r777" in decision.reason


# --------------------------------------------------------------------------
# The refs must still name the reviewed commits.
# --------------------------------------------------------------------------


def ls_remote_lines(ref: str, sha: str, peeled: str | None = None) -> str:
    lines = [f"{'f' * 40}\trefs/heads/someone/{ref}", f"{sha}\trefs/tags/{ref}"]
    if peeled:
        lines.append(f"{peeled}\trefs/tags/{ref}^{{}}")
    return "\n".join(lines)


def test_resolve_ref_prefers_the_peeled_tag_and_ignores_suffix_matches() -> None:
    assert rr.resolve_ref(ls_remote_lines("v2.16.0", "1" * 40, peeled="2" * 40), "v2.16.0") == "2" * 40
    assert rr.resolve_ref(ls_remote_lines("v2.16.0", "1" * 40), "v2.16.0") == "1" * 40
    assert rr.resolve_ref(f"{'3' * 40}\trefs/heads/release/2.16", "release/2.16") == "3" * 40
    assert rr.resolve_ref(f"{'f' * 40}\trefs/heads/someone/main", "main") == ""


def sources(shas: dict | None = None, versions: dict | None = None) -> dict:
    shas, versions = shas or SHAS, versions or VERSIONS
    by_slug = {slug: name for name, slug in rr.SOURCES.items()}

    def ls_remote(url: str, ref: str) -> str:
        name = by_slug[url.removeprefix("https://github.com/")]
        return ls_remote_lines(ref, "0" * 40, peeled=shas[name])

    def read_version(slug: str, sha: str) -> str:
        assert sha == SHAS[by_slug[slug]]
        return versions[by_slug[slug]] + "\n"

    return {"ls_remote": ls_remote, "read_version": read_version}


def test_matching_sources_pass() -> None:
    assert rr.check_sources(request(), **sources()) == []


def test_a_moved_tag_is_refused() -> None:
    problems = rr.check_sources(request(), **sources(shas={**SHAS, "pytorch": "9" * 40}))
    assert problems == [f"pytorch: v2.16.0 names {'9' * 40}, not {'a' * 40}"]


def test_pytorchs_release_tags_keep_their_a0() -> None:
    """`v2.15.0` says `2.15.0a0`; see Note [The request names commits, and the refs must agree]."""
    assert rr.check_sources(request(), **sources(versions={**VERSIONS, "pytorch": "2.16.0a0"})) == []
    problems = rr.check_sources(request(), **sources(versions={**VERSIONS, "pytorch": "2.17.0a0"}))
    assert problems == ["pytorch: version.txt at aaaaaaaaaaaa says '2.17.0a0', not '2.16.0'"]


def test_an_extensions_main_does_not_pass_for_its_next_release() -> None:
    problems = rr.check_sources(request(), **sources(versions={**VERSIONS, "torchvision": "0.31.0a0"}))
    assert problems == ["torchvision: version.txt at cccccccccccc says '0.31.0a0', not '0.31.0'"]


def test_a_commit_off_the_release_branch_is_refused() -> None:
    problems = rr.check_sources(request(), **sources(versions={**VERSIONS, "torchvision": "0.32.0a0"}))
    assert problems == ["torchvision: version.txt at cccccccccccc says '0.32.0a0', not '0.31.0'"]


def test_git_ls_remote_asks_only_for_exact_refs() -> None:
    seen = []

    def runner(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="out", stderr="")

    assert rr.git_ls_remote("https://github.com/pytorch/pytorch", "v2.16.0", runner=runner) == "out"
    assert seen == [["git", "ls-remote", "https://github.com/pytorch/pytorch",
                     "refs/tags/v2.16.0", "refs/tags/v2.16.0^{}", "refs/heads/v2.16.0"]]


def test_raw_version_reads_the_commits_version_file() -> None:
    urls = []

    def opener(url, timeout):
        urls.append(url)
        return io.BytesIO(b"2.16.0\n")

    assert rr.raw_version("pytorch/pytorch", "a" * 40, opener=opener) == "2.16.0\n"
    assert urls == [f"https://raw.githubusercontent.com/pytorch/pytorch/{'a' * 40}/version.txt"]


# --------------------------------------------------------------------------
# What the workflow reads.
# --------------------------------------------------------------------------


def test_outputs_carry_the_commits_not_the_refs() -> None:
    out = rr.outputs(request(), rr.Decision(True, "go"))
    assert out["go"] == "true" and out["channel"] == "release"
    assert (out["pytorch-ref"], out["torchaudio-ref"], out["torchvision-ref"]) == tuple(SHAS.values())
    assert (out["torch-version"], out["torchaudio-version"], out["torchvision-version"]) == ("2.16.0", "2.16.0", "0.31.0")
    assert out["marker"] == rr.marker_name(request())
    assert all("\n" not in value for value in out.values())


def test_a_no_go_outputs_only_the_decision() -> None:
    assert rr.outputs(request(), rr.Decision(False, "nope")) == {"go": "false", "reason": "nope"}


# A request names what it ships.


def test_a_request_ships_all_three_by_default() -> None:
    out = rr.outputs(request(), rr.Decision(True, "go"))
    assert (out["packages"], out["companions"]) == ("torch torchaudio torchvision", "")


def test_a_torch_only_request_pins_the_extensions_it_names() -> None:
    data = rr.parse(json.dumps(request(packages=["torch"])))
    out = rr.outputs(data, rr.Decision(True, "go"))
    assert out["packages"] == "torch"
    assert out["companions"] == "torchaudio==2.16.0+cu135 torchvision==0.31.0+cu135"
    assert rr.digest(data) != rr.digest(request())


@pytest.mark.parametrize("packages", [["torchvision"], ["torch", "torch"], ["torch", "numpy"], "torch", [1]])
def test_packages_must_be_distinct_known_names_including_torch(packages) -> None:
    with pytest.raises(rr.RequestError, match="packages must be"):
        rr.parse(json.dumps(request(packages=packages)))


def test_only_shipped_packages_can_conflict_with_the_index() -> None:
    torch_only = request(packages=["torch"])
    assert rr.index_conflicts(torch_only, list_index=INDEXED.__getitem__) == []


def test_a_companion_must_already_be_on_the_index() -> None:
    torch_only = request(packages=["torch"])
    assert rr.missing_companions(torch_only, list_index=INDEXED.__getitem__) == ["torchvision==0.31.0+cu135"]
    assert rr.missing_companions(request(), list_index=lambda package: []) == []


# A filename the index already has cannot be released.

INDEXED = {
    "torch": ["torch-2.15.0+cu135-cp313-cp313-win_arm64.whl", "torch-2.16.0+cu134-cp313-cp313-win_arm64.whl"],
    "torchaudio": ["torchaudio-2.16.0+cu135-py3-none-win_arm64.whl", "torchaudio-2.16.0rc1+cu135-py3-none-win_arm64.whl"],
    "torchvision": ["torchvision-0.31.0+cu1350-py3-none-win_arm64.whl"],
}


def test_index_conflicts_are_this_requests_cu135_filenames() -> None:
    assert rr.index_conflicts(request(), list_index=INDEXED.__getitem__) == [
        "torchaudio-2.16.0+cu135-py3-none-win_arm64.whl"]
    assert rr.index_conflicts(request(), list_index=lambda package: []) == []


class Page:
    def __init__(self, html: str):
        self.html = html

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.html.encode()


def test_index_files_reads_the_simple_page() -> None:
    html = ('<a href="../../files/torch-2.15.0%2Bcu135-cp313-cp313-win_arm64.whl#sha256=ab">x</a>'
            '<a href="torch-2.15.0+cu135-cp314-cp314-win_arm64.whl">y</a>')
    asked = []

    def opener(req, timeout=None):
        asked.append(req.full_url)
        return Page(html)

    assert rr.index_files("torch", opener=opener) == ["torch-2.15.0+cu135-cp313-cp313-win_arm64.whl",
                                                      "torch-2.15.0+cu135-cp314-cp314-win_arm64.whl"]
    assert asked == ["https://pypi.nvidia.com/nvtorch_oot/torch/"]


def test_index_files_is_empty_for_a_new_package_and_fails_otherwise() -> None:
    def raising(code):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, None)
        return opener

    assert rr.index_files("torch", opener=raising(404)) == []
    with pytest.raises(rr.RequestError, match="could not read"):
        rr.index_files("torch", opener=raising(503))


def test_main_refuses_a_release_the_index_already_has_and_a_rehearsal_warns(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(rr.RequestApi, "markers", lambda self, name: [])
    monkeypatch.setattr(rr.RequestApi, "release_tags", lambda self, prefix: [])
    monkeypatch.setattr(rr, "git_ls_remote", sources()["ls_remote"])
    monkeypatch.setattr(rr, "raw_version", sources()["read_version"])
    monkeypatch.setattr(rr, "index_files", INDEXED.__getitem__)
    path, output = tmp_path / "woa-release.json", tmp_path / "out"
    args = ["--request", str(path), "--repository", PUBLIC, "--release-repository", PUBLIC, "--run-id", "500",
            "--today", TODAY.isoformat(), "--github-output", str(output)]

    path.write_text(json.dumps(request()), encoding="utf-8")
    assert rr.main(args) == 1
    assert "::error title=release request::https://pypi.nvidia.com/nvtorch_oot already has torchaudio-2.16.0" in capsys.readouterr().err
    assert not output.exists()

    path.write_text(json.dumps(request(publish="rehearsal")), encoding="utf-8")
    assert rr.main(args) == 0
    assert "::warning title=release request::https://pypi.nvidia.com/nvtorch_oot already has" in capsys.readouterr().out
    assert "go=true" in output.read_text(encoding="utf-8")


def test_main_refuses_a_torch_only_request_whose_companion_the_index_lacks(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(rr.RequestApi, "markers", lambda self, name: [])
    monkeypatch.setattr(rr, "git_ls_remote", sources()["ls_remote"])
    monkeypatch.setattr(rr, "raw_version", sources()["read_version"])
    monkeypatch.setattr(rr, "index_files", INDEXED.__getitem__)
    path, output = tmp_path / "woa-release.json", tmp_path / "out"
    path.write_text(json.dumps(request(publish="rehearsal", packages=["torch"])), encoding="utf-8")
    args = ["--request", str(path), "--repository", ELSEWHERE, "--release-repository", PUBLIC, "--run-id", "500",
            "--today", TODAY.isoformat(), "--github-output", str(output)]
    assert rr.main(args) == 1
    assert "has no wheel for torchvision==0.31.0+cu135" in capsys.readouterr().err
    assert not output.exists()


def test_main_writes_outputs_and_fails_closed(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "woa-release.json"
    path.write_text(json.dumps(request(publish="rehearsal")), encoding="utf-8")
    monkeypatch.setattr(rr.RequestApi, "markers", lambda self, name: [])
    monkeypatch.setattr(rr.RequestApi, "release_tags", lambda self, prefix: [])
    monkeypatch.setattr(rr, "git_ls_remote", sources()["ls_remote"])
    monkeypatch.setattr(rr, "raw_version", sources()["read_version"])
    monkeypatch.setattr(rr, "index_files", lambda package: [])
    output, summary = tmp_path / "out", tmp_path / "summary"
    args = ["--request", str(path), "--repository", ELSEWHERE, "--release-repository", PUBLIC, "--run-id", "500",
            "--today", TODAY.isoformat(), "--github-output", str(output), "--summary", str(summary)]
    assert rr.main(args) == 0
    written = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert written["go"] == "true" and written["channel"] == "rehearsal"
    assert "| torchvision | `0.31.0` from `v0.31.0`" in summary.read_text(encoding="utf-8")

    path.write_text(json.dumps(request()), encoding="utf-8")
    assert rr.main(args) == 1
