#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""Read the WoA release request and decide whether this `windows-woa-release` run builds.

`windows-woa-release.yml` has no manual trigger and no inputs. What it releases
is `.github/woa-release.json`, which changes only through a reviewed pull
request. Its daily schedule runs this first, and builds nothing unless the
request asks for a release that has not run yet.

Note [A release is a reviewed commit, not a button]
    The public repository allows no manual runs. A request file on the default
    branch is reviewed like any other change, names the exact commits to build,
    and keeps its history in git. The go-ahead stays with people: the
    `woa-release-approval` environment's required reviewers approve each run,
    once, after this reads the request and before anything is built.

Note [The request names commits, and the refs must agree]
    Each source is given as a ref (normally the release tag) and the full SHA
    the reviewer approved. The ref is resolved again here and must still name
    that SHA, and the SHA's version.txt must hold the requested version. So a
    moved tag, a typo, or a commit from the wrong branch fails within a minute
    on a hosted runner instead of hours into the build. The build checks
    version.txt again against what it actually checked out.

    pytorch keeps the `a0` suffix on its release branches and final tags
    (`v2.15.0` says `2.15.0a0`) and sets the real version at build time, so
    for pytorch `<version>a0` also matches. Its `main` is already a minor
    version ahead, so the number alone still tells the two apart. torchaudio
    and torchvision drop the suffix on their release branches, and must match
    exactly: their `main` carries the next release's number with `a0`.

Note [One run per request]
    The schedule fires every day, and a request stays in the file after it has
    run. A run that goes ahead uploads a marker artifact named for the
    request's digest, and a later run that finds one does nothing, so a request
    builds once whether it then passed or failed. To try again, re-run the
    failed jobs of that run, or change the request: bumping `attempt` is
    enough. A re-run of the same run is not held back by its own marker. The
    marker is kept longer than a request may stay open (`MAX_OPEN_DAYS`), so
    it cannot expire while its request is still live.

Note [A published release is never built again]
    A release that reached the index cannot be replaced: the index keeps one
    file per name, and Kitmaker refuses a different SHA-256 under a name it
    already has. So when this repository already has a `woa-v<version>-r<run>`
    tag, which only a published release creates, a request for that version
    does nothing, whatever its digest.

    The tag is made before Kitmaker runs, so a version can be tagged and still
    missing from the index. Its way forward is "Re-run failed jobs" on the run
    that made the tag, which replays the same assets; a new build would only
    bring different SHA-256s for the same filenames. See "When a release stops
    part-way" in docs/woa-wheel-publishing.md.

Note [A filename the index already has cannot be released]
    The release tag reserves a torch version, but the index keeps one file per
    name for each package on its own. A request can name a torchaudio or
    torchvision version that an earlier release already put on `nvtorch_oot`:
    rebuilt against the new torch, its wheels have those filenames with
    different bytes, and Kitmaker refuses them only after the immutable GitHub
    Release exists, leaving a version that can neither finish nor be built
    again. So prep reads each package's index page, and a release whose
    `<package>-<version>+cu135-` files are already there fails before anything
    is built. That also catches a torch wheel some other pipeline published. A
    rehearsal publishes nothing, so it only warns.

Note [Only the public repository releases]
    A copy of this workflow in another repository - a fork, or one that
    rehearses it - reads the same file. A `release` there would put wheels on
    `nvtorch_oot` under the names this repository needs, permanently. So `publish: release` is refused
    outside `--release-repository`, and only `rehearsal` (a draft GitHub
    Release, nothing published) can run elsewhere.

Note [A request names what it ships]
    The optional `packages` list (default all three, torch always) is what the
    release signs and publishes; see Note [A release may ship torch alone] in
    wheel_repack.py. Every package is still built and tested from the request's
    commits. An extension left out is pinned to the request's version of it,
    which must already be on `nvtorch_oot`: validation installs that wheel
    beside the new torch, so prep refuses a pin the index does not have.
    Only the shipped packages can conflict with the index.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from build_run import BuildRunError, GitHubApi

PUBLISH = ("off", "rehearsal", "release")
SOURCES = {
    "pytorch": "pytorch/pytorch",
    "torchaudio": "pytorch/audio",
    "torchvision": "pytorch/vision",
}
KEYS = ("schema_version", "publish", "attempt", "expires", "justification", *SOURCES)
OPTIONAL_KEYS = ("packages",)
# See Note [The request names commits, and the refs must agree].
A0_ON_RELEASE = {"pytorch"}
SOURCE_KEYS = ("version", "ref", "sha")
# The workflow keeps each marker for MARKER_RETENTION_DAYS; see Note [One run per request].
MAX_OPEN_DAYS = 60
MARKER_RETENTION_DAYS = 90
MARKER_PREFIX = "woa-release-request-"
INDEX = "https://pypi.nvidia.com/nvtorch_oot"
PACKAGES = {"pytorch": "torch", "torchaudio": "torchaudio", "torchvision": "torchvision"}
LOCAL_VERSION = "cu135"

_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_JUSTIFICATION = re.compile(r"^[^\x00-\x1f\x7f]{1,300}$")

Runner = Callable[..., subprocess.CompletedProcess]
LsRemote = Callable[[str, str], str]
ReadVersion = Callable[[str, str], str]


class RequestError(ValueError):
    pass


@dataclass(frozen=True)
class Decision:
    go: bool
    reason: str


def parse(text: str) -> dict:
    """The request, checked for shape. A request that is `off` needs nothing else."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as err:
        raise RequestError(f"the request is not valid JSON: {err}") from None
    if not isinstance(data, dict):
        raise RequestError("the request must be a JSON object")
    unknown = sorted(set(data) - set(KEYS) - set(OPTIONAL_KEYS))
    if unknown:
        raise RequestError(f"unknown keys in the request: {unknown}")
    if data.get("schema_version") != 1:
        raise RequestError(f"schema_version must be 1, got {data.get('schema_version')!r}")
    if data.get("publish") not in PUBLISH:
        raise RequestError(f"publish must be one of {list(PUBLISH)}, got {data.get('publish')!r}")
    if data["publish"] == "off":
        return data

    problems = [f"missing {key!r}" for key in KEYS if key not in data]
    if problems:
        raise RequestError("; ".join(problems))
    attempt = data["attempt"]
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        problems.append(f"attempt must be a positive integer, got {attempt!r}")
    try:
        date.fromisoformat(str(data["expires"]))
    except ValueError:
        problems.append(f"expires must be a YYYY-MM-DD date, got {data['expires']!r}")
    if not isinstance(data["justification"], str) or not _JUSTIFICATION.match(data["justification"].strip()):
        problems.append("justification must be one line of 1-300 printable characters")
    for name in SOURCES:
        source = data[name]
        if not isinstance(source, dict) or set(source) != set(SOURCE_KEYS):
            problems.append(f"{name} must have exactly {list(SOURCE_KEYS)}")
            continue
        if not _VERSION.match(str(source["version"])):
            problems.append(f"{name}.version must be X.Y.Z, got {source['version']!r}")
        if not _REF.match(str(source["ref"])) or str(source["ref"]).startswith("refs/"):
            problems.append(f"{name}.ref is not a plain branch or tag name (e.g. v2.16.0): {source['ref']!r}")
        if not _SHA.match(str(source["sha"])):
            problems.append(f"{name}.sha must be a full 40-hex commit SHA, got {source['sha']!r}")
    if "packages" in data:
        named = data["packages"]
        known = set(PACKAGES.values())
        if (not isinstance(named, list) or not all(isinstance(p, str) for p in named)
                or len(set(named)) != len(named) or not set(named) <= known or "torch" not in named):
            problems.append(f"packages must be a list of distinct names from {sorted(known)} that includes "
                            f"torch, got {named!r}; see Note [A request names what it ships]")
    if problems:
        raise RequestError("; ".join(problems))
    return data


def shipped(request: dict) -> list[str]:
    """The packages the release publishes, in the order of `PACKAGES`."""
    named = request.get("packages", list(PACKAGES.values()))
    return [package for package in PACKAGES.values() if package in named]


def companions(request: dict) -> list[str]:
    """Exact pins of the extensions not shipped; see Note [A request names what it ships]."""
    return [f"{package}=={request[name]['version']}+{LOCAL_VERSION}"
            for name, package in PACKAGES.items() if package not in shipped(request)]


def digest(request: dict) -> str:
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def marker_name(request: dict) -> str:
    return MARKER_PREFIX + digest(request)


def decide(
    request: dict,
    *,
    today: date,
    repository: str,
    release_repository: str,
    run_id: str,
    markers: Callable[[str], list[dict]],
    release_tags: Callable[[str], list[str]],
) -> Decision:
    """Whether this run builds. `markers` and `release_tags` are only asked when it matters."""
    publish = request["publish"]
    if publish == "off":
        return Decision(False, "the request's `publish` is `off`")
    if publish == "release" and repository != release_repository:
        raise RequestError(f"publish: release runs only in {release_repository}, not {repository}; "
                           "use `rehearsal` here. See Note [Only the public repository releases].")
    expires = date.fromisoformat(request["expires"])
    if expires < today:
        return Decision(False, f"the request expired on {expires}")
    if expires > today + timedelta(days=MAX_OPEN_DAYS):
        raise RequestError(f"expires {expires} is more than {MAX_OPEN_DAYS} days away; "
                           "see Note [One run per request]")

    earlier = sorted({
        str((m.get("workflow_run") or {}).get("id"))
        for m in markers(marker_name(request))
        if not m.get("expired") and str((m.get("workflow_run") or {}).get("id")) != run_id
    })
    if earlier:
        return Decision(False, f"this request already ran in run {', '.join(earlier)}; re-run that run's "
                               "failed jobs, or bump `attempt` to build it again")

    version = request["pytorch"]["version"]
    if publish == "release":
        tags = release_tags(f"woa-v{version}-r")
        if tags:
            return Decision(False, f"{version} is already released ({', '.join(sorted(tags))}); if its Kitmaker "
                                   "steps did not finish, re-run the failed jobs of the run that made it")
    return Decision(True, f"building torch {version} for the `{publish}` channel")


def resolve_ref(lines: str, ref: str) -> str:
    """The commit `ref` names in `git ls-remote` output, preferring a peeled tag.

    Only an exact ref name counts, as in scripts/source-refs/resolve_ref.sh:
    ls-remote patterns also match any ref that merely ends in the name.
    """
    refs = {}
    for line in lines.splitlines():
        parts = line.split()
        if len(parts) == 2:
            refs.setdefault(parts[1], parts[0])
    for name in (f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}", f"refs/heads/{ref}"):
        if name in refs:
            return refs[name]
    return ""


def check_sources(request: dict, *, ls_remote: LsRemote, read_version: ReadVersion) -> list[str]:
    """See Note [The request names commits, and the refs must agree]."""
    problems = []
    for name, slug in SOURCES.items():
        source = request[name]
        resolved = resolve_ref(ls_remote(f"https://github.com/{slug}", source["ref"]), source["ref"])
        if resolved != source["sha"]:
            problems.append(f"{name}: {source['ref']} names {resolved or 'nothing'}, not {source['sha']}")
            continue
        found = read_version(slug, source["sha"]).strip()
        accepted = {source["version"], source["version"] + "a0"} if name in A0_ON_RELEASE else {source["version"]}
        if found not in accepted:
            problems.append(f"{name}: version.txt at {source['sha'][:12]} says {found!r}, not {source['version']!r}")
    return problems


def index_conflicts(request: dict, *, list_index: Callable[[str], list[str]]) -> list[str]:
    """See Note [A filename the index already has cannot be released]."""
    found = []
    for name, package in PACKAGES.items():
        if package in shipped(request):
            prefix = f"{package}-{request[name]['version']}+{LOCAL_VERSION}-"
            found += [filename for filename in list_index(package) if filename.startswith(prefix)]
    return sorted(found)


def missing_companions(request: dict, *, list_index: Callable[[str], list[str]]) -> list[str]:
    """The companion pins the index has no wheel for; see Note [A request names what it ships]."""
    missing = []
    for pin in companions(request):
        package, _, version = pin.partition("==")
        if not any(filename.startswith(f"{package}-{version}-") for filename in list_index(package)):
            missing.append(pin)
    return missing


def index_files(package: str, opener=urllib.request.urlopen) -> list[str]:
    """The filenames `INDEX` lists for `package`; none if it has no page yet."""
    page = f"{INDEX}/{package}/"
    request = urllib.request.Request(page, headers={"Accept": "text/html", "Cache-Control": "no-cache"})
    try:
        with opener(request, timeout=60) as response:
            html = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return []
        raise RequestError(f"could not read {page}: {err}") from None
    except OSError as err:
        raise RequestError(f"could not read {page}: {err}") from None
    return [urllib.parse.unquote(href.partition("#")[0].rsplit("/", 1)[-1])
            for href in re.findall(r'href="([^"]+)"', html)]


def git_ls_remote(url: str, ref: str, runner: Runner = subprocess.run) -> str:
    proc = runner(["git", "ls-remote", url, f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}", f"refs/heads/{ref}"],
                  capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RequestError(f"git ls-remote {url} failed: {proc.stderr.strip()}")
    return proc.stdout


def raw_version(slug: str, sha: str, opener=urllib.request.urlopen) -> str:
    url = f"https://raw.githubusercontent.com/{slug}/{sha}/version.txt"
    try:
        with opener(url, timeout=60) as response:
            return response.read().decode()
    except OSError as err:
        raise RequestError(f"could not read {url}: {err}") from None


class RequestApi(GitHubApi):
    def markers(self, name: str) -> list[dict]:
        return self._get(f"repos/{self.repository}/actions/artifacts?name={name}&per_page=100").get("artifacts", [])

    def release_tags(self, prefix: str) -> list[str]:
        refs = self._get(f"repos/{self.repository}/git/matching-refs/tags/{prefix}")
        return [r["ref"].removeprefix("refs/tags/") for r in refs]


def outputs(request: dict, decision: Decision) -> dict[str, str]:
    out = {"go": str(decision.go).lower(), "reason": decision.reason}
    if decision.go:
        out |= {
            "channel": request["publish"],
            "marker": marker_name(request),
            "justification": request["justification"].strip(),
            "torch-version": request["pytorch"]["version"],
            "pytorch-ref": request["pytorch"]["sha"],
            "torchaudio-version": request["torchaudio"]["version"],
            "torchaudio-ref": request["torchaudio"]["sha"],
            "torchvision-version": request["torchvision"]["version"],
            "torchvision-ref": request["torchvision"]["sha"],
            "packages": " ".join(shipped(request)),
            "companions": " ".join(companions(request)),
        }
    return out


def summary(request: dict, decision: Decision) -> str:
    lines = ["## WoA release request", "", f"**{'Building' if decision.go else 'Nothing to do'}**: {decision.reason}", ""]
    if request["publish"] != "off":
        lines += ["| field | value |", "| --- | --- |",
                  f"| publish | `{request['publish']}` |",
                  f"| attempt | `{request['attempt']}` |",
                  f"| expires | `{request['expires']}` |",
                  f"| request digest | `{digest(request)}` |",
                  f"| ships | `{' '.join(shipped(request))}` |"]
        for name in SOURCES:
            source = request[name]
            lines.append(f"| {name} | `{source['version']}` from `{source['ref']}` @ `{source['sha']}` |")
        if pins := companions(request):
            lines.append(f"| companions | `{' '.join(pins)}` |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--release-repository", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--today", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    parser.add_argument("--github-output", help="append step outputs to this file")
    parser.add_argument("--summary", help="append a markdown summary to this file")
    args = parser.parse_args(argv)
    try:
        request = parse(args.request.read_text(encoding="utf-8"))
        api = RequestApi(args.repository)
        decision = decide(request, today=args.today, repository=args.repository,
                          release_repository=args.release_repository, run_id=args.run_id,
                          markers=api.markers, release_tags=api.release_tags)
        if decision.go:
            problems = check_sources(request, ls_remote=git_ls_remote, read_version=raw_version)
            if problems:
                raise RequestError("; ".join(problems))
            if conflicts := index_conflicts(request, list_index=index_files):
                message = (f"{INDEX} already has {', '.join(conflicts)}; see Note [A filename the index already "
                           "has cannot be released] in scripts/publish/release_request.py")
                if request["publish"] == "release":
                    raise RequestError(message)
                print(f"::warning title=release request::{message}")
            if missing := missing_companions(request, list_index=index_files):
                raise RequestError(f"{INDEX} has no wheel for {', '.join(missing)}, which the release would be "
                                   "validated beside; see Note [A request names what it ships]")
    except (RequestError, BuildRunError, OSError) as err:
        print(f"::error title=release request::{err}", file=sys.stderr)
        return 1
    print(f"::notice title=release request::{decision.reason}")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            for key, value in outputs(request, decision).items():
                handle.write(f"{key}={value}\n")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write(summary(request, decision))
    return 0


if __name__ == "__main__":
    sys.exit(main())
