"""A CLAIMED `$TMUX_PANE` is corroborated against the kernel before it is believed.

`pane_is_caller` settles its negative answers from the environment, which is
sound: tmux exports `$TMUX` and `$TMUX_PANE` into every pane it creates, so a
caller carrying neither is in no pane at all. Its affirmative answer used to come
from the same place, and that one the environment cannot be trusted with — a
frame launched inside another tmux inherits the outer terminal's `$TMUX_PANE` and
hands the same id to every job it starts, so a job that happens to name a real
pane of this server was told it IS that pane, and every pane repair stopped
rather than touch "its own" pane.

Phase 96 cleared the inheritance, which removed the known source of a wrong id.
These tests remove the trust, so the next source cannot reopen it.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from hive_ide.frame import Frame
from hive_ide.store import StateStore

requires_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is unavailable"
)


@pytest.fixture
def frame(tmp_path):
    """A real tmux server with one pane, and nothing of ours in it."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    socket = f"hive-ide-claim-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    made = Frame(StateStore(tmp_path / "state", workspace), socket=socket)
    subprocess.run(
        ["tmux", "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s",
         made.target, "sh", "-c", "while :; do sleep 30; done"],
        capture_output=True, text=True,
    )
    try:
        yield made
    finally:
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"], capture_output=True, text=True
        )


def _pane(frame) -> tuple[str, str, str]:
    """(pane id, pane pid, pane tty) of the one real pane on this server."""
    fields = subprocess.run(
        ["tmux", "-L", frame.socket, "list-panes", "-a", "-F",
         "#{pane_id} #{pane_pid} #{pane_tty}"],
        capture_output=True, text=True,
    ).stdout.split()
    return fields[0], fields[1], fields[2]


def _claims(monkeypatch, frame, pane_id: str) -> None:
    """The environment of a job that inherited `pane_id` from an outer terminal.

    Indistinguishable from a real pane's own environment, which is the whole
    problem: `$TMUX` from tmux (this server), the marker from the frame, and a
    pane id that is simply a string.
    """
    # `TMUX_TMPDIR` is left exactly as the fixture created the server with:
    # `socket_path()` reads it at call time, so clearing it here would point the
    # frame at a socket directory its own server is not in, and every tmux read
    # below would fail for a reason this test is not about.
    monkeypatch.setenv("TMUX", f"{frame.socket_path()},1,0")
    monkeypatch.setenv("TMUX_PANE", pane_id)
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", frame.socket)


@requires_tmux
def test_a_claim_the_kernel_cannot_confirm_is_not_believed(frame, monkeypatch):
    """The defect, at the layer that can see it.

    The caller names a real pane of this server and the environment agrees on
    every point. The kernel confirms nothing: no ancestor is the pane's own
    process, and none of our descriptors are on its terminal.

    Unknown, not refuted — and that is the whole verdict this needs. `None` is
    exactly as blocking as the `True` it replaces for every destructive helper,
    so nothing is lost; answering `False` here would be the verdict that
    licenses killing the pane, on evidence that cannot carry it (see
    `caller_in_pane`, and the two shapes Codex reproduced against real ptys).
    """
    pane_id, _pid, _tty = _pane(frame)
    _claims(monkeypatch, frame, pane_id)
    monkeypatch.setattr(
        Frame, "caller_ancestry", lambda self: ([999999], "pts/999999")
    )
    monkeypatch.setattr(Frame, "_own_tty_names", lambda self: set())

    assert frame.caller_server() is True, "the environment still agrees"
    assert os.environ["TMUX_PANE"] == pane_id, "and it names this very pane"
    assert frame.pane_is_caller(pane_id) is None, (
        "a claimed pane id the kernel cannot confirm must never answer True: "
        "that verdict is what stops every pane repair"
    )


@requires_tmux
def test_a_caller_under_the_panes_own_process_is_still_the_pane(frame, monkeypatch):
    """The guard must keep working where it matters: a caller running IN the pane
    must never have that pane killed under it. A descendant of the pane is inside
    it whatever it is attached to."""
    pane_id, pid, _tty = _pane(frame)
    _claims(monkeypatch, frame, pane_id)
    monkeypatch.setattr(
        Frame, "caller_ancestry", lambda self, p=int(pid): ([999999, p], None)
    )

    assert frame.pane_is_caller(pane_id) is True
    # And the claim is still read as a claim about ONE pane. That answer comes
    # from the environment, which CAN settle a negative: a caller claiming one
    # pane is not claiming another, and the corroboration below it is only ever
    # asked about the pane the claim names.
    assert frame.pane_is_caller("%999") is False


@requires_tmux
def test_the_panes_terminal_as_ps_spells_it_corroborates_the_claim(frame, monkeypatch):
    """`pane_tty` says `/dev/pts/88`, `ps -o tty=` says `pts/88`. Same terminal —
    and a comparison that can never match reads exactly like "somewhere else",
    which here would turn every genuine in-pane caller into a False."""
    pane_id, _pid, tty = _pane(frame)
    monkeypatch.setattr(
        Frame, "caller_ancestry",
        lambda self, t=tty.removeprefix("/dev/"): ([999999], t),
    )
    monkeypatch.setattr(Frame, "_own_tty_names", lambda self: set())
    _claims(monkeypatch, frame, pane_id)

    assert frame.pane_is_caller(pane_id) is True


@requires_tmux
def test_a_descriptor_held_on_the_panes_terminal_corroborates_the_claim(frame, monkeypatch):
    """A detached child keeps the pane's pty on its own descriptors while losing
    the pane from its ancestry. Our own descriptors cannot have been inherited
    from a pane we are not in, so they count on their own."""
    pane_id, _pid, tty = _pane(frame)
    monkeypatch.setattr(
        Frame, "caller_ancestry", lambda self: ([999999], "pts/999999")
    )
    _claims(monkeypatch, frame, pane_id)
    try:
        held = os.open(tty, os.O_RDWR | os.O_NOCTTY)
    except OSError as error:  # pragma: no cover - permissions vary by platform
        pytest.skip(f"cannot open the pane's terminal here: {error}")
    try:
        assert frame.pane_is_caller(pane_id) is True
    finally:
        os.close(held)


@requires_tmux
def test_a_claim_with_no_terminal_anywhere_stays_unknown(frame, monkeypatch):
    """The double-fork hazard, and why `False` needs a positive reading.

    A process that forked out of the pane and lost its terminal looks identical
    to one that was never in it. Reading that as "not this pane" would let it
    replace the pane it is sitting in, which is the incident the guard exists
    for — and unknown is inert, because every destructive helper acts only on an
    exact False.
    """
    pane_id, _pid, _tty = _pane(frame)
    _claims(monkeypatch, frame, pane_id)
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: ([999999], None))
    monkeypatch.setattr(Frame, "_own_tty_names", lambda self: set())

    assert frame.pane_is_caller(pane_id) is None


@requires_tmux
def test_a_held_descriptor_corroborates_without_the_process_table(frame, monkeypatch):
    """The descriptors are asked FIRST, so a `ps` that fails cannot discard them.

    An interactive caller in the pane holds its terminal on stdin whatever the
    process table says, and reading that caller as unsettled turns an ordinary
    `chat` in the agent pane into a focus with no agent started. Found by Codex
    reviewing the first version, which asked for the ancestry first and returned
    unknown the moment it was missing.
    """
    pane_id, _pid, tty = _pane(frame)
    _claims(monkeypatch, frame, pane_id)
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: None)
    try:
        held = os.open(tty, os.O_RDWR | os.O_NOCTTY)
    except OSError as error:  # pragma: no cover - permissions vary by platform
        pytest.skip(f"cannot open the pane's terminal here: {error}")
    try:
        assert frame.pane_is_caller(pane_id) is True
    finally:
        os.close(held)


@requires_tmux
def test_a_process_table_that_will_not_read_stays_unknown(frame, monkeypatch):
    """`caller_ancestry` answers None for a `ps` that failed, an unreadable ppid
    or a walk that ran out of hops. None of those may become a verdict either
    way: nothing was observed."""
    pane_id, _pid, _tty = _pane(frame)
    _claims(monkeypatch, frame, pane_id)
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: None)
    monkeypatch.setattr(Frame, "_own_tty_names", lambda self: set())

    assert frame.pane_is_caller(pane_id) is None


@requires_tmux
def test_a_pane_that_will_not_describe_itself_stays_unknown(frame, monkeypatch):
    """A pane id this server does not know, and a server that will not answer:
    both leave the claim uncorroborated rather than refuted."""
    _claims(monkeypatch, frame, "%999")
    monkeypatch.setattr(
        Frame, "caller_ancestry", lambda self: ([999999], "pts/999999")
    )

    assert frame.pane_is_caller("%999") is None

    frame.tmux(["kill-server"])
    assert frame.pane_is_caller("%999") is None


@requires_tmux
def test_a_dead_panes_reported_terminal_corroborates_nothing(frame, monkeypatch):
    """`remain-on-exit` keeps a pane reporting the tty tmux has already closed,
    and the kernel is free to hand that `/dev/pts/N` to the next pane that opens
    one. Matching it would let an unrelated pane's terminal confirm a claim about
    this one — so a dead pane's terminal is not evidence, and with its root
    process gone there is nothing else to read.

    End to end, against what tmux really reports: a dead pane comes back with
    `#{pane_dead}` of 1, an EMPTY `#{pane_pid}` and a live-looking
    `#{pane_tty}` (measured on tmux 3.x). The pid a live pane would be matched
    on is not even there, so the pane description cannot be relied on to refuse
    by itself — which is why the live flag is read first. That both fields are
    refused when a pane DOES report them is asserted against a stub in
    `test_a_dead_pane_is_corroborated_by_neither_its_pid_nor_its_terminal`."""
    frame.tmux(["set-option", "-t", frame.target, "remain-on-exit", "on"])
    frame.tmux(["split-window", "-d", "-t", frame.target, "true"])
    deadline = time.monotonic() + 10.0
    dead: list[str] = []
    while time.monotonic() < deadline and not dead:
        rows = frame.tmux(
            ["list-panes", "-a", "-F", "#{pane_dead}\t#{pane_id}\t#{pane_tty}"]
        ).stdout.splitlines()
        dead = [row for row in rows if row.startswith("1\t")]
        if not dead:
            time.sleep(0.05)
    assert dead, "the pane never reported itself dead"
    _flag, pane_id, tty = dead[0].split("\t")

    _claims(monkeypatch, frame, pane_id)
    monkeypatch.setattr(
        Frame, "caller_ancestry",
        lambda self, t=tty.removeprefix("/dev/"): ([999999], t),
    )

    assert frame.pane_is_caller(pane_id) is None


def _unit_frame(tmp_path, answers):
    """A frame whose tmux is a recorded stub, for the shapes a server cannot make."""
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)  # two frames per test, one workspace
    frame = Frame(StateStore(tmp_path / "state", workspace), socket="hive-ide-unit")
    frame.tmux = lambda args, **kw: subprocess.CompletedProcess(  # type: ignore[assignment]
        args, 0, answers.pop(0), ""
    )
    return frame


def test_a_partial_pane_description_stays_unknown(tmp_path, monkeypatch):
    """Three fields were asked for. Two back is a tmux we do not understand, not
    a pane we may conclude anything about."""
    frame = _unit_frame(tmp_path, ["0\t4242\n"])
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", "hive-ide-unit")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(
        Frame, "caller_ancestry", lambda self: ([999999], "pts/999999")
    )

    assert frame.caller_in_pane("%1") is None


def test_a_pane_pid_that_is_not_a_number_stays_unknown(tmp_path, monkeypatch):
    """With no pid to compare, the terminal alone cannot refute the claim: a
    caller under the pane's own process is the one shape a terminal never
    shows, so answering False here would skip the evidence that protects it."""
    frame = _unit_frame(tmp_path, ["0\t-\t/dev/pts/7\n"])
    monkeypatch.setattr(
        Frame, "caller_ancestry", lambda self: ([999999], "pts/999999")
    )
    monkeypatch.setattr(Frame, "_own_tty_names", lambda self: set())

    assert frame.caller_in_pane("%1") is None


def test_a_pane_with_no_terminal_stays_unknown(tmp_path, monkeypatch):
    """A pane tmux describes without a tty — it has one but will not say, or the
    field is empty — leaves the terminal comparison with nothing on one side."""
    frame = _unit_frame(tmp_path, ["0\t4242\t\n"])
    monkeypatch.setattr(
        Frame, "caller_ancestry", lambda self: ([999999], "pts/999999")
    )
    monkeypatch.setattr(Frame, "_own_tty_names", lambda self: set())

    assert frame.caller_in_pane("%1") is None


def test_a_dead_pane_is_corroborated_by_neither_its_pid_nor_its_terminal(
    tmp_path, monkeypatch
):
    """The dead-pane rule where both halves are observable.

    Real tmux reports no pid for a dead pane, so the end-to-end test above can
    only see the first refusal. The format fields are tmux's business, not our
    contract, and the branch that matters is the one a live descriptor reaches:
    a process holding the pty the kernel has already re-issued would otherwise
    corroborate a claim about the pane that USED to own it.
    """
    # Its reported PID, matched against the ancestry it would be matched against
    # if the pane were live.
    frame = _unit_frame(tmp_path, ["1\t4242\t/dev/pts/7\n"])
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: ([999999, 4242], None))
    monkeypatch.setattr(Frame, "_own_tty_names", lambda self: set())

    assert frame.caller_in_pane("%1") is None, (
        "a dead pane's reported root process was read as corroboration; it has "
        "exited, and the kernel may have re-issued the pid"
    )

    # And its reported terminal, held on one of our own descriptors.
    frame = _unit_frame(tmp_path, ["1\t4242\t/dev/pts/7\n"])
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: ([999999], None))
    monkeypatch.setattr(
        Frame, "_own_tty_names", lambda self: {"/dev/pts/7", "pts/7"}
    )

    assert frame.caller_in_pane("%1") is None, (
        "a descriptor on the pty a dead pane still reports was read as "
        "corroboration, which an unrelated pane can now own"
    )

    # An unrecognised flag is a tmux we do not understand, which is not a live
    # pane: the check is an explicit "0", never "not 1".
    frame = _unit_frame(tmp_path, ["?\t4242\t/dev/pts/7\n"])
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: ([999999, 4242], None))
    monkeypatch.setattr(
        Frame, "_own_tty_names", lambda self: {"/dev/pts/7", "pts/7"}
    )

    assert frame.caller_in_pane("%1") is None


@requires_tmux
def test_a_caller_tmux_really_started_in_the_pane_confirms_itself(frame, tmp_path):
    """The whole thing end to end, with nothing stubbed at all.

    Every other affirmative test here supplies the ancestry or the descriptor
    itself, so none of them observes what a real in-pane caller actually has.
    This one asks a process tmux started in a pane of this server, with the
    environment tmux gave it and the ancestry and descriptors it really runs
    with — the shape that must never read as anything but `True`, because its
    pane is the one a repair would replace under it. Codex asked for it
    reviewing the first version, where every True was supplied by the test.
    """
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os, pathlib, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from hive_ide.frame import Frame\n"
        "from hive_ide.store import StateStore\n"
        "frame = Frame(\n"
        "    StateStore(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])),\n"
        "    socket=sys.argv[4],\n"
        ")\n"
        "mine = os.environ.get('TMUX_PANE', '')\n"
        "pathlib.Path(sys.argv[5]).write_text(\n"
        "    '%s|%r|%r\\n' % (\n"
        "        mine,\n"
        "        frame.pane_is_caller(mine),\n"
        "        frame.caller_in_pane(mine),\n"
        "    )\n"
        ")\n",
        encoding="utf-8",
    )
    answer = tmp_path / "answer"
    command = " ".join(
        shlex.quote(part)
        for part in (
            sys.executable,
            str(probe),
            str(Path(__file__).resolve().parents[1]),
            str(frame.store.home),
            str(frame.store.workspace_key),
            frame.socket,
            str(answer),
        )
    )
    frame.tmux(["split-window", "-d", "-t", frame.target, f"{command}; sleep 30"])
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not answer.exists():
        time.sleep(0.05)
    assert answer.exists(), "the probe never reported from inside the pane"

    pane_id, verdict, corroboration = answer.read_text().strip().split("|")
    assert pane_id.startswith("%"), f"tmux gave the pane no id of its own: {pane_id!r}"
    assert corroboration == "True", (
        "the kernel did not confirm a caller tmux itself started in the pane "
        f"({pane_id}): {corroboration}"
    )
    assert verdict == "True", (
        f"a caller running in {pane_id} was not read as that pane: {verdict}"
    )
