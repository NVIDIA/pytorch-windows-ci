#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
"""Choose the cells whose signing and WoA validation both passed; only those are released.

`_woa-sign-publish.yml` signs and validates every cell `build_run.py` resolved,
each in its own matrix leg, then publishes one GitHub Release. This decides
which cells that release carries.

Note [One cell failing does not hold back the others]
    Each Python version is a separate wheel set for a separate interpreter, so
    one of them failing to sign or validate says nothing about the rest. The
    sign matrix runs every cell to completion, and the release takes the cells
    whose `sign` and `validate` jobs both concluded `success`. The others are
    named in a warning and left out; their failed jobs still turn the run red.

Note [Job conclusions decide, not reports]
    A validation report is an artifact, and any job in the run can replace one,
    so a report saying `passed` cannot be what admits a cell. The conclusions
    come from the Jobs API, which GitHub records and no job can alter.
    github_release.py still checks every report against the signed hashes, and
    refuses evidence from any cell not chosen here.

Note [Only a definite failure leaves a cell out]
    A cell is left out only when its jobs finished and one did not succeed. A
    job the API does not list yet, or lists as still running, is waited for and
    then, if it never settles, stops the publication: releasing fewer cells than
    actually passed because of a lagging API would be a silent loss.

Note [Asking for a cell that cannot be released is an error]
    As in build_run.py: with `--python-versions`, every requested cell must
    pass, or nothing is released.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Callable

from build_run import BuildRunError, GitHubApi, label_to_version

_STAGE_JOB = re.compile(r"^(?:.+ / )?woa-(py3\d+t?)-cu135-sign / (sign|validate)$")
STAGES = ("sign", "validate")


class Pending(BuildRunError):
    """A cell's jobs have not all finished; see Note [Only a definite failure leaves a cell out]."""


def stage_jobs(jobs: list[dict]) -> dict[str, dict[str, dict]]:
    """`{label: {stage: job}}` for every sign and validate job in the run."""
    found: dict[str, dict[str, dict]] = {}
    for job in jobs:
        match = _STAGE_JOB.match(job.get("name", ""))
        if match is None:
            continue
        label, stage = match.groups()
        if stage in found.setdefault(label, {}):
            raise BuildRunError(f"{label}: the run has more than one {stage} job")
        found[label][stage] = job
    return found


def decide(cells: list[dict], jobs: list[dict], *, python_versions: str = "") -> tuple[list[dict], dict[str, str]]:
    """The cells to release, and why each other cell is left out."""
    by_label = stage_jobs(jobs)
    selected, held, pending = [], {}, []
    for cell in cells:
        label = cell["label"]
        stages = by_label.get(label, {})
        waiting = [f"no {s} job" for s in STAGES if s not in stages]
        waiting += [f"{s} is {stages[s].get('status')}" for s in STAGES
                    if s in stages and stages[s].get("status") != "completed"]
        if waiting:
            pending.append(f"{label}: {', '.join(waiting)}")
            continue
        failed = [f"{s} concluded {stages[s].get('conclusion')}" for s in STAGES
                  if stages[s].get("conclusion") != "success"]
        if failed:
            held[label] = "; ".join(failed)
        else:
            selected.append(cell)
    if pending:
        raise Pending("; ".join(pending))
    if python_versions.strip() and held:
        raise BuildRunError("requested cells cannot be released: "
                            + "; ".join(f"{label_to_version(label)}: {why}" for label, why in held.items()))
    if not selected:
        raise BuildRunError("no cell both signed and validated: "
                            + "; ".join(f"{label}: {why}" for label, why in held.items()))
    return selected, held


def summary(cells: list[dict], selected: list[dict], held: dict[str, str]) -> str:
    chosen = {c["label"] for c in selected}
    lines = ["### Cells released", "", "| Cell | Released | Why not |", "| --- | --- | --- |"]
    for cell in cells:
        label = cell["label"]
        lines.append(f"| `{label}` | {'yes' if label in chosen else 'no'} | {held.get(label, '')} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, *, sleep: Callable[[float], None] = time.sleep) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", required=True, help="the run holding the sign and validate jobs: this one")
    parser.add_argument("--cells-env", default="CELLS", help="environment variable holding the resolve job's cells")
    parser.add_argument("--python-versions", default="")
    parser.add_argument("--attempts", type=int, default=6)
    parser.add_argument("--poll-seconds", type=float, default=10)
    parser.add_argument("--github-output", help="append step outputs to this file")
    args = parser.parse_args(argv)
    try:
        cells = json.loads(os.environ[args.cells_env])
        api = GitHubApi(args.repository)
        for attempt in range(args.attempts):
            try:
                selected, held = decide(cells, api.jobs(args.run_id), python_versions=args.python_versions)
                break
            except Pending as err:
                if attempt + 1 == args.attempts:
                    raise BuildRunError(f"sign and validate jobs never settled: {err}") from err
                sleep(args.poll_seconds)
    except (BuildRunError, KeyError, json.JSONDecodeError) as err:
        print(f"::error title=release cells::{err}", file=sys.stderr)
        return 1
    for label, why in held.items():
        print(f"::warning title=release cells::{label} is left out of the release: {why}")
    labels = [c["label"] for c in selected]
    print(f"releasing {', '.join(labels)}")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"cells={json.dumps(selected, separators=(',', ':'))}\n")
            handle.write(f"labels={' '.join(labels)}\n")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as handle:
            handle.write(summary(cells, selected, held))
    return 0


if __name__ == "__main__":
    sys.exit(main())
