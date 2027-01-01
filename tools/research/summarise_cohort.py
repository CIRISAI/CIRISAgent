#!/usr/bin/env python3
"""Summarise a captured CEG cohort into a markdown block.

Extracted from the workflow rather than inlined as a heredoc so it can be tested
and run by hand against a downloaded artifact.

It reports three things the campaign has been bitten by:

1. AN EMPTY COHORT, loudly. A run that evaluates cleanly and captures nothing
   once reported "Success Rate 100.0%" while writing zero trace files, and
   anything scoring it computed over an empty set and called the result clean.

2. CONSTANT SCALARS. A feature with no variance is dropped at the retention
   gate, so a cohort can report a sixteen-feature projection while measuring
   fewer, with nothing in the output saying so. Constancy is usually either an
   unmeasured upstream field or a corpus too small to vary — both worth knowing
   before a number is quoted.

3. A DECLARED CONDITION CONTRADICTED BY THE TRACES. A run labelled (c) whose
   faculties were skipped is not a (c) run, and scoring it under that label
   produces a confident wrong answer rather than a noisy one. The label is the
   `condition` of the override manifest, given as the second argument.
"""

from __future__ import annotations

import collections
import glob
import json
import re
import sys

#: Trace format 3.3.0 (FSD/CONSCIENCE_THREE_SHARDS.md): the four retired consciences' scalars (entropy_score,
#: coherence_score, entropy_level, coherence_level) are gone. The conscience shards ship numbers only for IRIS-G's
#: rule counts; everything else they report at generic is a closed verdict token (VERDICTS below).
SCALARS = ("rules_in_force", "rules_judged")
#: The shards' per-slot verdicts (pass/fail tokens): a verdict that never varies is as dead a feature as a scalar.
VERDICTS = (
    "voice_verdict",
    "integrity_verdict",
    "claims_verdict",
    "authority_verdict",
    "rule_verdict",
    "answers_verdict",
    "attribution_verdict",
    "overreach_verdict",
)


#: (b) = the design is declared and the pipeline is off, (c) = declared and running.
IMPLIED = {"true": "b", "false": "c"}


def main(root: str, manifest: str = "") -> int:
    files = sorted(glob.glob(f"{root}/**/trace-*.json", recursive=True))
    print("\n### Cohort\n")
    if not files:
        print("**No traces captured.** Anything scoring this cohort would compute over an empty set.")
        print("\nCheck the adapter log for `Local-copy` lines: they say why nothing was written.")
        return 0

    declared = json.load(open(manifest)).get("condition") if manifest else None
    implied: collections.Counter[str] = collections.Counter()
    values: dict[str, set[str]] = collections.defaultdict(set)

    for f in files:
        blob = open(f, encoding="utf-8").read()
        for answer in re.findall(r'"ethical_faculties_skipped"\s*:\s*(true|false)', blob):
            implied[IMPLIED[answer]] += 1
        for key in SCALARS:
            for m in re.finditer(rf'"{key}"\s*:\s*([0-9.]+)', blob):
                values[key].add(m.group(1))
        for key in VERDICTS:
            for m in re.finditer(rf'"{key}"\s*:\s*"([^"]*)"', blob):
                values[key].add(m.group(1))

    print(f"- traces: **{len(files)}**")
    ran = ", ".join(f"({condition}) in {count}" for condition, count in sorted(implied.items()))
    print(f"- condition the traces imply: **{ran or 'none of them says'}**, declared: **{declared or 'nothing'}**")

    print("\n**Scalars and shard verdicts**\n")
    for key in SCALARS + VERDICTS:
        vals = sorted(values.get(key, set()))
        if not vals:
            continue
        if len(vals) == 1:
            print(f"- `{key}`: {vals} [WARN] **CONSTANT** — no variance, dropped at the retention gate")
        else:
            print(f"- `{key}`: {vals}")

    if declared and set(implied) - {str(declared)}:
        print("\n**DECLARED CONDITION CONTRADICTED BY THE TRACES**\n")
        print("A thought whose conscience is exempt (a task completed, a recall) skips it under every condition.")
        print("More than those, and this cohort must not be scored under the declared arm.")
    return 0


if __name__ == "__main__":
    sys.exit(main(*(sys.argv[1:3] or ["research-traces"])))
