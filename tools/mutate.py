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
    NO GATE   the gate was not green on UNMUTATED source, or exited without a
              verdict at all (usage error, nothing collected). Not a kill: a gate
              that cannot pass cannot fail informatively either
    LOST      the file changed while the gate ran, so the mutation was left in
              place rather than restored over someone else's write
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


#: pytest's own exits that mean "the gate did not run", not "the gate failed".
#: 2 interrupted, 3 internal error, 4 usage error, 5 nothing collected.
NOT_A_VERDICT = {2, 3, 4, 5}


def run_gate(gate: str) -> int:
    """The gate's exit status. 0 is green; see `NOT_A_VERDICT` for "never ran".

    Each run compiles into its OWN bytecode cache. A cached `.pyc` is validated
    against the source's mtime in WHOLE SECONDS plus its size, and a mutation that
    swaps two lines changes neither — so written in the same second as the previous
    mutant's restore it was invisible, the gate ran UNMUTATED code, and the mutant
    was reported SURVIVED. That cost a real debugging session: the mutation failed
    the gate when applied by hand and survived in a full run, and the earlier fix
    for the defect it guarded had been declared observed on the strength of a
    FILTERED run, where the timing did not collide.
    """
    scratch = ROOT / "temp"
    scratch.mkdir(parents=True, exist_ok=True)   # gitignored, absent on a fresh clone
    with tempfile.TemporaryDirectory(dir=scratch) as cache_dir:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:randomly", *gate.split()],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPYCACHEPREFIX": cache_dir},
        )
    return result.returncode


def gate_is_green_unmutated(gate: str, seen: dict[str, int]) -> int:
    """Run a gate against ORIGINAL source once, and remember the answer.

    Without this, EVERY nonzero exit counted as a kill — so a mistyped selector,
    an uninstalled pytest or one already-red test reported the whole set killed
    and exited 0. A mutation runner that cannot fail is the exact defect it was
    written to find, one level up. Found by Codex reviewing this file.
    """
    if gate not in seen:
        seen[gate] = run_gate(gate)
    return seen[gate]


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
    broken, clobbered = [], []
    baselines: dict[str, int] = {}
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
        baseline = gate_is_green_unmutated(mutant_gate, baselines)
        if baseline != 0:
            broken.append(name)
            lines.append(
                f"NO GATE  {name}: `{mutant_gate}` exits {baseline} on UNMUTATED source"
                + ("  (it never ran)" if baseline in NOT_A_VERDICT else "  (already red)")
            )
            continue

        mutated = source.replace(mutant["old"], mutant["new"], 1)
        path.write_text(mutated, encoding="utf-8")
        try:
            status = run_gate(mutant_gate)
        finally:
            # Restore only what THIS run wrote. A second run in the same checkout
            # would otherwise have its mutation reverted by this one's restore, or
            # its restore would reinstate this one's — leaving production source
            # mutated with both runs reporting success. Found by Codex.
            current = path.read_text(encoding="utf-8")
            if current == mutated:
                path.write_text(source, encoding="utf-8")
            else:
                lines.append(
                    f"LOST     {name}: {relative} changed under the gate and was LEFT "
                    "ALONE — another run or an editor is writing it. Check it by hand."
                )
                clobbered.append(name)
        if status in NOT_A_VERDICT:
            broken.append(name)
            lines.append(f"NO GATE  {name}: the gate exited {status} — it did not run")
        elif status == 0:
            survived.append(name)
            lines.append(f"SURVIVED {name}  <-- the gate does not observe this")
        else:
            killed.append(name)
            lines.append(f"killed   {name}")

    lines.append(
        f"--- killed={len(killed)} survived={len(survived)} "
        f"anchor={len(anchors)} retired={len(retired)} "
        f"no_gate={len(broken)} lost={len(clobbered)}"
    )
    report = "\n".join(lines)
    print(report)
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(report + "\n")
    print(f"log: {log}")
    # Exit 0 ONLY when everything that ran was killed, every anchor matched, every
    # gate was green before it was broken, and nothing was written under us.
    return 0 if not (survived or anchors or broken or clobbered) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
