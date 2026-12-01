#!/usr/bin/env python3
"""Run a mutation gate: break the code on purpose and require the tests to notice.

A green suite is not evidence that a test observes anything. The only way to know
is to revert the production line a test guards and watch it go red. This runs that
check in bulk: each mutant replaces one exact string in one file, the gate runs,
and the file is restored.

    tools/mutate.py tools/mutants/checkout-cache.json
    tools/mutate.py tools/mutants/checkout-cache.json --check
    tools/mutate.py tools/mutants/checkout-cache.json --filter=horizon

Why this file exists instead of another copy: `temp/scripts/` had THIRTEEN of
these, one per change, each a fresh transcription of the same loop around a
different `MUTANTS` list — mutate-modal-fit, mutate-role-panes, mutate-launch-gate,
launch_target_mutants, checkout_cache_mutants and the rest. The loop is the
reusable part and the list is the data, so the loop lives here and each change
brings its own JSON. The copies also meant every fix to the loop fixed one copy;
the bytecode-cache bug below was found in one of them and was still wrong in the
other twelve.

### The mutants file

    {
      "gate": "tests/test_checkout_cache.py",
      "note": "what this set covers",
      "mutants": [
        {"name": "kebab-case-claim", "file": "hive_ide/x.py",
         "old": "exact source text", "new": "the mutation",
         "gate": "tests/test_x.py::one_test   (optional, overrides the set's)",
         "retired": "why this one no longer has anything to observe"}
      ]
    }

`old` must appear EXACTLY ONCE in the file. Anything else is reported as ANCHOR
and the mutant does not run: source has moved under the mutant and the right
answer is to re-anchor it, never to let it quietly pass.

A `retired` entry is reported and skipped. Retiring is for a mutant whose
behaviour genuinely became unobservable — a dedupe that a later change turned
from a correctness guarantee into a cost reduction, say. It needs a written
reason, because "no test catches this" and "nothing should catch this" look
identical in a results table and are opposites.

### Outcomes

    killed    the gate went red — the behaviour is observed
    SURVIVED  the gate stayed green — the gate does not observe it
    ANCHOR    `old` did not match exactly once — the mutant never ran
    retired   skipped deliberately, with its reason

Exit status is 0 only when every mutant that ran was killed and nothing drifted.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_gate(gate: str) -> bool:
    """True when the gate is GREEN.

    Each run compiles into its OWN bytecode cache. A cached `.pyc` is validated
    against the source's mtime in WHOLE SECONDS plus its size, and a mutation that
    swaps two lines changes neither — so written in the same second as the previous
    mutant's restore it was invisible, the gate ran UNMUTATED code, and the mutant
    was reported SURVIVED. That cost a real debugging session: the mutation failed
    the gate when applied by hand and survived in a full run, and the earlier fix
    for the defect it guarded had been declared observed on the strength of a
    FILTERED run, where the timing did not collide.
    """
    with tempfile.TemporaryDirectory(dir=ROOT / "temp") as cache_dir:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:randomly", *gate.split()],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPYCACHEPREFIX": cache_dir},
        )
    return result.returncode == 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("mutants_file", help="JSON file describing the mutant set")
    parser.add_argument("--check", action="store_true",
                        help="verify every anchor still matches; run no gates")
    parser.add_argument("--filter", default="",
                        help="only mutants whose name contains this fragment")
    parser.add_argument("--gate", default=None,
                        help="override the gate from the mutants file")
    args = parser.parse_args(argv)

    document = json.loads(Path(args.mutants_file).read_text(encoding="utf-8"))
    gate = args.gate or document["gate"]
    selected = [m for m in document["mutants"] if args.filter in m["name"]]
    if not selected:
        print(f"no mutant matches {args.filter!r}", file=sys.stderr)
        return 2

    stem = Path(args.mutants_file).stem.replace(".mutants", "")
    log = ROOT / "logs" / f"{stem}-mutants.log"
    lines = [
        f"=== {datetime.now().isoformat(timespec='seconds')} "
        f"set={Path(args.mutants_file).name} gate={gate} "
        f"selected={len(selected)} check_only={args.check}"
    ]
    anchors, killed, survived, retired = [], [], [], []
    for entry in document.get("retired", ()):
        # Reported, never run: the live list no longer holds these. A retirement
        # whose reason is lost reads exactly like a mutant nobody wrote.
        retired.append(entry["name"])
        lines.append(f"retired  {entry['name']}: {entry['reason']}")

    for mutant in selected:
        name, relative = mutant["name"], mutant["file"]
        # A mutant may name its OWN gate when the set's shared gate would not
        # observe it: one `mutate-terminal` mutant per production line, each
        # pinned to the single test that must go red for it.
        mutant_gate = mutant.get("gate") or gate
        if mutant.get("retired"):
            retired.append(name)
            lines.append(f"retired  {name}: {mutant['retired']}")
            continue
        path = ROOT / relative
        source = path.read_text(encoding="utf-8")
        occurrences = source.count(mutant["old"])
        if occurrences != 1:
            anchors.append(name)
            lines.append(f"ANCHOR   {name} ({relative}): {occurrences} matches")
            continue
        if args.check:
            lines.append(f"ANCHORED {name}")
            continue
        path.write_text(source.replace(mutant["old"], mutant["new"], 1), encoding="utf-8")
        try:
            green = run_gate(mutant_gate)
        finally:
            path.write_text(source, encoding="utf-8")
        if green:
            survived.append(name)
            lines.append(f"SURVIVED {name}  <-- the gate does not observe this")
        else:
            killed.append(name)
            lines.append(f"killed   {name}")

    lines.append(
        f"--- killed={len(killed)} survived={len(survived)} "
        f"anchor={len(anchors)} retired={len(retired)}"
    )
    report = "\n".join(lines)
    print(report)
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(report + "\n")
    print(f"log: {log}")
    return 0 if not survived and not anchors else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
