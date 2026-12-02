#!/usr/bin/env python3
"""Hold a deferred agent launch until its turn, then exec the driver.

`open` builds every window in the frame, and every non-sleeping window launches
its driver. On a workspace that has grown, that means the whole fleet of agents
starts in the same second: measured on a 17-session workspace, 14
`claude --resume` over 438 MB of transcript plus 28 Hive session-start hooks (one
Hive-runtime call measured at 1.55s alone, fourteen at once at 8.61s), all
competing while the user waits on the ONE window they actually switched to. The
frame was on screen in nine seconds and unusable for a minute.

So a deferred launch waits. Each gated pane is given a `--delay` by `Frame.open`,
which staggers the queue in batches; the pane the user lands on is never gated at
all, so the window that matters starts instantly. **Selecting a gated window
jumps its queue**: the gate watches its own window and execs the moment that
window becomes the active one, so a wait is never something the user can be stuck
behind — the worst case is one poll interval.

Deliberately dependency-free and fail-open. It stands between the user and their
agent, so every failure mode — an unreadable tmux, a missing environment, a bad
delay, a signal — ends in the driver starting anyway. A gate that could refuse to
exec would be a way to lose an agent, and no stagger is worth that.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

__all__ = ["IdeLaunchGate", "PROCESS_MARKER", "main"]

#: How a gate that has not released yet appears in a process table. `verify`
#: needs it to tell a pane that is WAITING from a pane whose agent died: both are
#: a pane with no driver under it. Kept here, as a plain string, so this module
#: still imports nothing but the standard library — it is the first thing that
#: runs in an agent pane, and every import is paid once per pane.
PROCESS_MARKER = "hive_ide.launch_gate"


class IdeLaunchGate:
    """Wait out a deferred launch's turn, or the user's arrival, whichever first."""

    #: How often a waiting pane re-checks whether its window became active. This
    #: is the user's worst-case wait when they switch to a queued window, so it is
    #: short; it costs one tmux query per waiting pane per tick, and the number of
    #: waiters only ever shrinks.
    POLL_SECONDS = 0.5

    #: A delay this long or longer is treated as a mistake and ignored. The gate
    #: exists to spread a burst over seconds, not to park an agent; without a cap,
    #: a bad `--delay` (a unit mix-up, a corrupted command) would strand a pane.
    MAX_DELAY_SECONDS = 120.0

    def __init__(
        self,
        *,
        socket: str | None = None,
        pane: str | None = None,
        sleep=time.sleep,
        now=time.monotonic,
        run=subprocess.run,
    ):
        self.socket = socket or os.environ.get("HIVE_IDE_TMUX_SOCKET") or ""
        self.pane = pane or os.environ.get("TMUX_PANE") or ""
        self._sleep = sleep
        self._now = now
        self._run = run

    def window_is_active(self) -> bool:
        """True when this pane's window is the one tmux is displaying.

        Unknown is NOT active: a tmux that cannot be read must not be taken as the
        user's arrival, or every gated pane would start at once again — the exact
        burst the gate exists to prevent. The delay still bounds the wait, so an
        unreadable tmux costs a stagger, never a launch.
        """
        if not self.socket or not self.pane:
            return False
        try:
            result = self._run(
                [
                    "tmux",
                    "-L",
                    self.socket,
                    "display-message",
                    "-p",
                    "-t",
                    self.pane,
                    "#{window_active}",
                ],
                capture_output=True,
                text=True,
                timeout=2,
            )
        except Exception:
            return False
        if getattr(result, "returncode", 1) != 0:
            return False
        return (result.stdout or "").strip() == "1"

    def will_wait(self, delay) -> bool:
        """True when `delay` is a real wait — the only case worth telling the user about."""
        return self._delay_seconds(delay) > 0

    @classmethod
    def _delay_seconds(cls, delay) -> float:
        """`delay` as seconds, or 0 for anything that is not a sane wait.

        A bad value resolves to "do not wait" rather than to an error: the gate's
        job is to start the driver, and an unparsable delay is a reason to start it
        sooner, never a reason to fail.
        """
        try:
            seconds = float(delay)
        except (TypeError, ValueError):
            return 0.0
        if not seconds > 0 or seconds >= cls.MAX_DELAY_SECONDS:
            return 0.0
        return seconds

    def wait(self, delay: float) -> str:
        """Block until this launch's turn. Returns why it stopped waiting.

        `selected` means the user switched to this window and the queue was
        jumped; `queued` means the delay ran out; `immediate` means there was
        nothing to wait for.
        """
        seconds = self._delay_seconds(delay)
        if not seconds:
            return "immediate"
        deadline = self._now() + seconds
        while True:
            if self.window_is_active():
                return "selected"
            remaining = deadline - self._now()
            if remaining <= 0:
                return "queued"
            self._sleep(min(self.POLL_SECONDS, remaining))


def _frozen_launch(session: str | None, declared: str | None) -> dict | None:
    """The launch this pane's frame froze for the gate, or None when there is none.

    `HIVE_IDE_LAUNCH_JSON` carries the whole launch — its kind, its driver and
    every conversation its command names — because the one scalar fact the older
    protocol carries cannot re-ask the question. An attach's argv holds an
    ABBREVIATED reference, so the full one reaches the gate only here; and
    ownership is keyed on `(driver, reference)`, which a `switch-driver` during
    the wait would otherwise have the gate answer from the reloaded record.

    Two things make a payload this pane's own, and both are checked, because the
    gate `exec`s the driver with its own environment still set: a tmux server
    started from an agent pane passes this on to panes it spawns later, and a
    pane whose frame speaks only the scalar protocol would otherwise prefer that
    inherited payload over the answer its own frame gave it.

    - the SESSION it was frozen for has to be this pane's;
    - and where the scalar names a conversation, the payload has to agree with
      it. A frame that writes the payload writes both from one selection, so
      disagreement means they came from different launches.

    Anything unreadable, malformed, from a version this gate does not know, not
    frozen for this pane, or disagreeing with the scalar resolves to None —
    which falls back to the scalar protocol below, exactly as if the frame had
    never set it. This module stands between the user and their agent: an
    unparsable payload is a reason to check less, never a reason to lose a
    launch.

    `json` is imported HERE rather than at module scope: this is the first thing
    that runs in an agent pane and every import is paid once per pane, while this
    function only ever runs at the end of a wait.
    """
    import json

    raw = os.environ.get("HIVE_IDE_LAUNCH_JSON")
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return None
    kind, driver, names = payload.get("kind"), payload.get("driver"), payload.get("names")
    if not isinstance(kind, str) or not kind:
        return None
    if payload.get("session") != session or not session:
        return None     # frozen for another pane, or inherited from one
    if not isinstance(names, list) or not names:
        return None     # asked and answered: this launch joins no conversation
    if not all(isinstance(name, str) and name for name in names):
        return None
    if declared and names[0] != declared:
        return None     # the two variables disagree; the scalar is the older
    # A driver is what the OWNERSHIP key needs, and a record can be missing one.
    # Rejecting the whole payload for that threw away the frozen names with it
    # and left the process check — which needs no driver at all — with nothing to
    # ask about. An absent driver means no owner lookup, and nothing more.
    return {
        "kind": kind,
        "driver": driver if isinstance(driver, str) else "",
        "names": names,
    }


def _release_refusal(frame, record, target, *, owned: bool) -> str | None:
    """Why this launch must not start after all, from the guards that can say so.

    Each one fails open on its OWN error rather than through one handler around
    both: a store that cannot be scanned for an owner must not take the PROCESS
    check with it, which is both the older guard and the evidence more likely to
    be there. A definite refusal from either stops the release.

    `owned` is false wherever the ownership key is not frozen — see
    `held_conversation_reason`. The holder check needs only a reference, so it
    runs in every pairing.
    """
    from .errors import HeldConversationError

    if owned:
        try:
            frame.refuse_owned_conversation(record, target)
        except HeldConversationError as exc:
            return str(exc) or "its conversation belongs to another session"
        except Exception:
            pass
    try:
        frame.refuse_held_conversation(record, target)
    except HeldConversationError as exc:
        return str(exc) or "its conversation is held by another process"
    except Exception:
        pass
    return None


def held_conversation_reason(reference: str | None = None) -> str | None:
    """Why this launch must NOT start after all, re-checked at release.

    `prepare_agent_launch` cleared this pane's conversation before the window was
    built, which for a staggered launch is many seconds before the driver
    actually starts. Another terminal resuming that conversation inside the wait
    would otherwise get a second driver on it — the "frozen session" fault the
    guard exists for: the orphan keeps the conversation, the fresh `--resume`
    never paints, and the pane holds its stale frame. The wait widened that
    window from an instant to seconds, so the check is made again at the end of
    it.

    What the FROZEN command joins is stated by the frame in the pane's
    environment, never re-derived here: re-deriving asks about a session that may
    have moved on during the wait, while the command about to be `exec`ed has
    not. It arrives in the ENVIRONMENT rather than as an argument because the
    frame and the gate can be different versions: a session pinned to an older
    package source runs an older gate, whose parser would exit 2 on an argument
    it has never seen — after the shell has already `exec`ed it, so the pane
    would close with no agent. An unknown environment variable is ignored
    instead, which is what lets the protocol grow.

    Three readings, newest first:

    - `HIVE_IDE_LAUNCH_JSON` — the whole launch (`_frozen_launch`). Both guards
      run: the KIND keeps an attach's background-host exemption, so it is legal
      against its own host and still refused by an unrelated holder, and the
      frozen DRIVER lets ownership be asked about the pair this launch has — and
      where a record has no driver at all, the process check still runs on the
      frozen names while ownership simply does not apply.
    - `HIVE_IDE_LAUNCH_REFERENCE` — one conversation, from a frame that speaks
      only the scalar protocol. HOLDERS only: the driver half of the ownership
      key is not frozen in that pairing, and a `switch-driver` during the wait
      would have the owner lookup ask about a pair the launch never had. The
      variable being ABSENT and being EMPTY still mean different things — absent
      means an older frame said nothing, where the record is asked exactly as
      that frame's own gate asked it, and empty means the frame considered the
      question and there is none.
    - neither — the record is asked, as above. Its selection is now PLURAL where
      the stored command names more than one conversation; that widens a
      record-derived check deliberately, and widening is not the thing this
      protocol protects against.

    Fails OPEN in every direction except a definite refusal. No environment, no
    record, an unreadable process table or any error at all means launch: a
    missed collision costs one confusing pane, and a false refusal costs the user
    an agent for no reason.
    """
    try:
        from .frame import LAUNCH_RESUME, LAUNCH_UNKNOWN, Frame, LaunchTarget
        from .store import StateStore

        declared = (
            reference
            if reference is not None
            else os.environ.get("HIVE_IDE_LAUNCH_REFERENCE")
        )
        # An explicit argument IS the scalar protocol: a caller stating one
        # reference, which is how `main` is driven in a test.
        session = os.environ.get("HIVE_IDE_SESSION_ID")
        frozen = _frozen_launch(session, declared) if reference is None else None
        if frozen is None and declared == "":
            return None
        store = StateStore(
            os.environ["HIVE_IDE_STATE_HOME"], os.environ["HIVE_IDE_WORKSPACE_KEY"]
        )
        record = store.find_session(os.environ["HIVE_IDE_SESSION_ID"])
        if record is None:
            return None
        frame = Frame(store, socket=os.environ.get("HIVE_IDE_TMUX_SOCKET") or "")
        if frozen is not None:
            primary, rest = frozen["names"][0], tuple(frozen["names"][1:])
            # A destination stays a destination: where the frame could not
            # establish one it froze what the command CARRIES, and reading that
            # back as `reference` would state a landing place nothing proved.
            unknown = frozen["kind"] == LAUNCH_UNKNOWN
            return _release_refusal(
                frame,
                record,
                LaunchTarget(
                    frozen["kind"],
                    frozen["driver"] or None,
                    None if unknown else primary,
                    primary if unknown else None,
                    (),
                    rest,
                ),
                owned=True,
            )
        if declared is None:
            # An older frame carried no answer. Ask the record the way that
            # frame's own gate did — by handing the check no target at all, so it
            # makes its own selection and keeps the background-host exemption
            # that goes with it. Labelling the command a RESUME here instead
            # refused a queued `claude attach` against the very host it was
            # queued to join (review round 7).
            return _release_refusal(frame, record, None, owned=False)
        return _release_refusal(
            frame,
            record,
            LaunchTarget(
                LAUNCH_RESUME,
                (record.get("driver") or {}).get("id"),
                declared,
                None,
                (),
            ),
            owned=False,
        )
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    """Wait, then REPLACE this process with the driver command.

    Never returns on success: the pane's process has to become the driver itself,
    so the frame's pane inspection, the pane lease and every hook see exactly what
    they would have seen with no gate in front of them.
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--delay", default="0")
    parser.add_argument("--label", default=os.environ.get("HIVE_IDE_SESSION") or "")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("hive-ide: the launch gate was given no command to run.", file=sys.stderr)
        return 2
    try:
        gate = IdeLaunchGate()
        if gate.will_wait(args.delay):
            # One line, so a queued pane is never a blank pane the user has to
            # guess about, and it says the way out.
            label = args.label or "this session"
            print(
                f"hive-ide: {label} is queued to start, so the window you opened "
                "is not competing with the rest of the frame.\n"
                "          Select this window to start it now.",
                flush=True,
            )
        gate.wait(args.delay)
        held = held_conversation_reason()
        if held:
            # Starting the driver now would duplicate it on a conversation
            # something else took during the wait. The pane carries the reason,
            # because that is where the person looking at the empty column is,
            # and `verify` reports the session as having no agent — which is
            # exactly what it has.
            print(f"\n  hive-ide: no agent — {held}\n", flush=True)
            command = ["sh", "-c", 'exec "${SHELL:-/bin/sh}"']
    except (Exception, KeyboardInterrupt):
        # Fail open, and `KeyboardInterrupt` explicitly: a user who hits Ctrl-C
        # in a queued pane means "start it now", not "throw the agent away" —
        # and it is not an `Exception`, so it used to escape this handler and
        # close the pane.
        pass
    os.execvp(command[0], command)
    return 1  # unreachable: execvp either replaces this process or raises


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
