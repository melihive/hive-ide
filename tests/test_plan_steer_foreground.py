"""The plan-pane steer answers to the editor HOLDING the pane, not containing one.

`_pane_has_micro` decides whether `current_plan` steers an open viewer: it types
`set readonly true` and `goto <line>` into the pane. Those are micro's own
commands, so they are only meaningful to a micro that is reading the terminal.
A micro suspended with ctrl-z is still a descendant of the pane while the shell
holds the foreground, and the descendant scan answered True for it - the
commands then reached that shell as typed text.

Pre-existing, and bounded where it was written, but it fires more often since
2026-12-12: a claimed pane the kernel cannot confirm now answers unknown rather
than True, and the steer runs on `verdict is not True`.

The suspended editor here is real: a process really named `micro` is really
started in a real tmux pane and really stopped with ctrl-z, because the whole
distinction is one a faked process list cannot contain - a stopped process looks
exactly like a running one in `ps`, except for the group holding the terminal.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from hive_ide.frame import Frame
from hive_ide.store import StateStore

from conftest import tmux_wait_budget

requires_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is unavailable"
)
requires_bash = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash (job control) is unavailable"
)


def _wait_for(predicate, timeout: float | None = None):
    deadline = time.monotonic() + (tmux_wait_budget() if timeout is None else timeout)
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    return None


STANDIN_SOURCE = """
#include <unistd.h>

/* A stand-in for the plan pane's editor: it holds the terminal and waits. */
int main(void)
{
    for (;;) {
        pause();
    }
    return 0;
}
"""


@pytest.fixture
def editor(tmp_path):
    """A program really called `micro` that holds the terminal it was started in.

    BUILT here, because every stand-in borrowed from the system failed on one
    platform or another - each measured on the release runner's four legs and on
    the fleet's Mac, 2026-12-14:

    - a script called micro is read as `sh` or `python3`: the kernel reports the
      INTERPRETER, and the production code matches the executable's name;
    - a copy of `/bin/sleep` dies on macOS, where the copy loses its code
      signature and the kernel SIGKILLs it on exec (exit -9);
    - re-signing that copy ad hoc fixes macOS and still fails on Linux, where
      the runner's `sleep` is a multi-call coreutils binary that refuses an
      argv[0] it does not know: `coreutils: unknown program 'micro'`;
    - a symlink keeps the signature and is named correctly in `/proc` and `ps`,
      but tmux resolves it and reported the TARGET as the pane's command.

    Twelve lines of C answer all four: the file is ours and is named micro, so
    tmux, `/proc` and `ps` agree; `cc` signs it ad hoc on Darwin as it links;
    and `pause()` cannot end on an input event the test never meant to send -
    the shell it is typed into discards pending input when readline takes the
    terminal (termios with TCSAFLUSH), which is what the readiness sentinel in
    `_shell_is_reading` is for. Nothing the production code reads can tell this
    apart from the real editor: it matches the command NAME, the process group
    and the terminal's foreground group, never what the process does.

    The proof below is part of the fixture, not a comment, and it checks the
    stand-in is STILL RUNNING: an earlier version only asked for its name, and a
    binary that announced `unknown program` and exited was accepted - which on
    the release runner turned three failing tests into three silently skipped
    ones, which is worse. A platform that cannot host the stand-in says so.
    """
    compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if compiler is None:
        pytest.skip("no C compiler to build the stand-in editor")
    source = tmp_path / "micro.c"
    source.write_text(STANDIN_SOURCE, encoding="utf-8")
    binary = tmp_path / "bin" / "micro"
    binary.parent.mkdir(parents=True)
    built = subprocess.run(
        [compiler, "-O0", "-o", str(binary), str(source)],
        capture_output=True, text=True, timeout=180,
    )
    if built.returncode != 0:
        pytest.skip(f"the stand-in editor would not build: {built.stderr.strip()[:300]}")
    try:
        proof = subprocess.Popen([str(binary)])
    except OSError as exc:                                  # noqa: BLE001
        pytest.skip(f"the stand-in editor cannot be executed here: {exc}")
    try:
        reported = _wait_for(lambda: _command_name(proof.pid), timeout=10.0)
        alive = proof.poll() is None
        if reported != "micro" or not alive:
            pytest.skip(
                f"this platform reports the stand-in as {reported!r} "
                f"and it exited with {proof.poll()!r}"
            )
    finally:
        proof.kill()
        proof.wait()
    return binary


@pytest.fixture
def pane(tmp_path):
    """A real tmux pane running an interactive bash, with job control."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    socket = f"hive-ide-fg-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    frame = Frame(StateStore(tmp_path / "state", workspace), socket=socket)
    subprocess.run(
        ["tmux", "-L", socket, "-f", "/dev/null", "new-session", "-d",
         "-s", frame.target, "bash", "--norc", "--noprofile", "-i"],
        capture_output=True, text=True,
    )
    pane_id = subprocess.run(
        ["tmux", "-L", socket, "list-panes", "-a", "-F", "#{pane_id}"],
        capture_output=True, text=True,
    ).stdout.split()[0]
    try:
        yield frame, pane_id
    finally:
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"], capture_output=True, text=True
        )


def _current(frame, pane_id: str) -> str:
    return frame.tmux(
        ["display-message", "-p", "-t", pane_id, "#{pane_current_command}"]
    ).stdout.strip()


def _content(frame, pane_id: str) -> str:
    return frame.tmux(["capture-pane", "-p", "-t", pane_id]).stdout


def _shell_is_reading(frame, pane_id: str) -> bool:
    """True once the pane's shell has RUN something we typed.

    Keys sent before the shell takes the terminal can be thrown away - readline
    sets termios with TCSAFLUSH, which discards pending input - so a pane that
    exists is not yet a pane that will read. The sentinel is split across two
    quoted halves so only the shell can produce the joined word: the typed line
    itself shows up in the pane's text either way, and matching that would prove
    nothing but that tmux delivered characters. It is retyped until one of them
    runs, because an early attempt is exactly what gets flushed.
    """
    deadline = time.monotonic() + tmux_wait_budget()
    while time.monotonic() < deadline:
        head, tail = "hiveide", uuid.uuid4().hex[:8]
        frame.tmux(["send-keys", "-t", pane_id, f'echo "{head}""{tail}"', "Enter"])
        if _wait_for(lambda: head + tail in _content(frame, pane_id), timeout=1.5):
            return True
    return False


def _start_editor(frame, pane_id: str, editor) -> None:
    """Run the stand-in editor in the pane, once the shell is really reading."""
    if not _shell_is_reading(frame, pane_id):
        pytest.skip(
            f"the pane's shell ran nothing within {tmux_wait_budget():.0f}s; "
            "this pane cannot carry the test"
        )
    frame.tmux(["send-keys", "-t", pane_id, f"{editor}", "Enter"])
    assert _wait_for(lambda: _current(frame, pane_id) == "micro"), (
        f"micro never took the pane; it reads {_current(frame, pane_id)!r}. "
        f"The pane said: {_content(frame, pane_id).strip()[-400:]!r}"
    )


def _command_name(pid: int) -> str | None:
    """The executable name behind a pid, asked of `ps` on every platform.

    Deliberately NOT production's `_process_command_name`. Two reasons, and the
    second is the one that matters:

    - it reads `/proc/<pid>/comm` and `/proc/<pid>/cmdline` and nothing else, so
      it answers `None` for everything on macOS - a real gap in the fallback
      walk, tracked as its own task rather than patched from a test;
    - the fixture uses this to decide whether the platform can host the stand-in
      at all, and a precondition that calls the code under test turns a
      regression in that code into a SKIP. The release runner has already shown
      what a silent skip costs: three tests reported as passing-with-3-skipped
      while the behaviour went unobserved. The test's evidence comes from the
      kernel; production is what the assertions measure, never what gathers
      them.

    Darwin's `ps -o comm=` prints the whole path and Linux's prints the name, so
    the answer is reduced to a basename either way.
    """
    probe = subprocess.run(
        ["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=10
    )
    reported = probe.stdout.strip()
    return Path(reported).name if reported else None


def _micro_pids(frame, pane_id: str) -> list[int]:
    pid = frame.pane_pid(pane_id)
    return [
        candidate
        for candidate in frame._process_tree(pid)
        if _command_name(candidate) == "micro"
    ]


@requires_tmux
@requires_bash
def test_a_suspended_editor_is_not_the_pane_s_reader(pane, editor):
    """The whole bug, start to finish, with nothing stubbed."""
    frame, pane_id = pane

    _start_editor(frame, pane_id, editor)
    assert _wait_for(lambda: frame._pane_has_micro(pane_id) is True), (
        "a foreground micro was not read as the pane's reader"
    )

    frame.tmux(["send-keys", "-t", pane_id, "C-z"])
    assert _wait_for(lambda: _current(frame, pane_id) != "micro"), "it stayed in front"

    # It is still THERE - that is the point. The old scan found exactly this and
    # called it a reader.
    assert _micro_pids(frame, pane_id), "the editor exited instead of stopping"
    assert frame._pane_has_micro(pane_id) is False

    # And it comes back: the answer tracks the terminal, it does not latch.
    frame.tmux(["send-keys", "-t", pane_id, "fg", "Enter"])
    assert _wait_for(lambda: _current(frame, pane_id) == "micro"), "fg did not resume"
    assert _wait_for(lambda: frame._pane_has_micro(pane_id) is True), (
        "a resumed micro was not read back as the pane's reader"
    )


@requires_tmux
@requires_bash
def test_the_foreground_group_is_what_separates_them(pane, editor):
    """The fallback branch's own evidence, measured rather than asserted.

    `#{pane_current_command}` answers for a micro the pane's command NAMES; the
    walk is there for one under a wrapper it does not. Both now ask the same
    question, and this is that question against the real processes.
    """
    frame, pane_id = pane
    shell_pid = frame.pane_pid(pane_id)

    _start_editor(frame, pane_id, editor)
    running = _micro_pids(frame, pane_id)
    assert running, "no micro in the tree"
    foreground = Frame._pane_foreground_group(shell_pid)
    groups = Frame._process_groups(running)
    assert foreground is not None
    assert any(groups.get(pid) == foreground for pid in running)

    frame.tmux(["send-keys", "-t", pane_id, "C-z"])
    assert _wait_for(lambda: _current(frame, pane_id) != "micro")
    stopped = _micro_pids(frame, pane_id)
    assert stopped, "the editor exited instead of stopping"
    foreground = Frame._pane_foreground_group(shell_pid)
    groups = Frame._process_groups(stopped)
    assert foreground is not None
    assert not any(groups.get(pid) == foreground for pid in stopped)
    # The shell took the terminal back, which is the whole of the difference.
    assert Frame._process_groups([shell_pid])[shell_pid] == foreground


@requires_tmux
@requires_bash
def test_an_editor_nobody_suspended_is_still_steered(pane, editor):
    """The ordinary case, which must not become collateral damage."""
    frame, pane_id = pane
    _start_editor(frame, pane_id, editor)
    assert _wait_for(lambda: frame._pane_has_micro(pane_id) is True), (
        "the editor holding the pane was not read as its reader"
    )


# -- the unknown answers, which must not authorise typing into a pane ------


def test_an_unreadable_foreground_group_steers_nothing(monkeypatch, tmp_path):
    """ps refusing is unknown, and unknown types nothing into a terminal."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket="sock")
    monkeypatch.setattr(
        Frame, "tmux", lambda self, args, **kw: _Reply("bash")
    )
    monkeypatch.setattr(Frame, "pane_pid", lambda self, pane: 4242)
    monkeypatch.setattr(Frame, "_process_tree", staticmethod(lambda pid: [4242, 4243]))
    monkeypatch.setattr(
        Frame, "_process_command_name", staticmethod(lambda pid: "micro")
    )
    monkeypatch.setattr(
        Frame, "_pane_foreground_group", staticmethod(lambda pid: None)
    )

    assert frame._pane_has_micro("%1") is False


def test_a_process_that_left_the_table_is_not_the_foreground_group(
    monkeypatch, tmp_path
):
    """`_process_groups` simply omits it, and an omission is not a match."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket="sock")
    monkeypatch.setattr(Frame, "tmux", lambda self, args, **kw: _Reply("bash"))
    monkeypatch.setattr(Frame, "pane_pid", lambda self, pane: 4242)
    monkeypatch.setattr(Frame, "_process_tree", staticmethod(lambda pid: [4243]))
    monkeypatch.setattr(
        Frame, "_process_command_name", staticmethod(lambda pid: "micro")
    )
    monkeypatch.setattr(Frame, "_pane_foreground_group", staticmethod(lambda pid: 99))
    monkeypatch.setattr(Frame, "_process_groups", staticmethod(lambda pids: {}))

    assert frame._pane_has_micro("%1") is False


def test_a_micro_under_a_wrapper_that_holds_the_terminal_is_steered(
    monkeypatch, tmp_path
):
    """The fallback's affirmative: the pane's command does not name micro.

    `#{pane_current_command}` says `sh` because a wrapper holds the pane, and
    the micro inside it is in the group the terminal is handing input to. That
    is a reader, and it is steered.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket="sock")
    monkeypatch.setattr(Frame, "tmux", lambda self, args, **kw: _Reply("sh"))
    monkeypatch.setattr(Frame, "pane_pid", lambda self, pane: 4242)
    monkeypatch.setattr(Frame, "_process_tree", staticmethod(lambda pid: [4242, 4243]))
    monkeypatch.setattr(
        Frame,
        "_process_command_name",
        staticmethod(lambda pid: "micro" if pid == 4243 else "sh"),
    )
    monkeypatch.setattr(Frame, "_pane_foreground_group", staticmethod(lambda pid: 77))
    monkeypatch.setattr(
        Frame, "_process_groups", staticmethod(lambda pids: {4243: 77})
    )

    assert frame._pane_has_micro("%1") is True


def test_no_micro_anywhere_never_reaches_the_process_table(monkeypatch, tmp_path):
    """The cheap answer stays cheap: no candidates, no `ps`."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket="sock")
    asked: list[int] = []
    monkeypatch.setattr(Frame, "tmux", lambda self, args, **kw: _Reply("bash"))
    monkeypatch.setattr(Frame, "pane_pid", lambda self, pane: 4242)
    monkeypatch.setattr(Frame, "_process_tree", staticmethod(lambda pid: [4242]))
    monkeypatch.setattr(Frame, "_process_command_name", staticmethod(lambda pid: "bash"))
    monkeypatch.setattr(
        Frame,
        "_pane_foreground_group",
        staticmethod(lambda pid: asked.append(pid) or 1),
    )

    assert frame._pane_has_micro("%1") is False
    assert asked == [], "it read the process table with nothing to ask about"


def test_a_pane_tmux_will_not_name_a_pid_for_steers_nothing(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket="sock")
    monkeypatch.setattr(Frame, "tmux", lambda self, args, **kw: _Reply("bash"))
    monkeypatch.setattr(Frame, "pane_pid", lambda self, pane: None)

    assert frame._pane_has_micro("%1") is False


# -- the group readers themselves -----------------------------------------


def test_a_process_with_no_controlling_terminal_has_no_foreground_group():
    """`tpgid` is -1 there, and -1 is not a group number."""
    probe = subprocess.Popen(
        ["sh", "-c", "sleep 30"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert Frame._pane_foreground_group(probe.pid) is None
    finally:
        probe.kill()
        probe.wait()


def test_this_process_reports_its_own_group():
    groups = Frame._process_groups([os.getpid()])
    assert groups == {os.getpid(): os.getpgid(0)}


def test_no_pids_asks_nothing():
    assert Frame._process_groups([]) == {}


class _Reply:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = ""


def test_a_refused_ps_is_not_a_foreground_group(monkeypatch):
    """A nonzero exit is unknown even when something numeric came with it.

    Same rule as `caller_ancestry`: the process table either answered or it did
    not, and a refusal that happens to print digits is still a refusal.
    """
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "1234", "ps: oops"),
    )

    assert Frame._pane_foreground_group(4242) is None


def test_a_refused_ps_is_not_a_group_mapping_either(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("no ps here")),
    )

    assert Frame._process_groups([4242]) == {}


def test_the_pane_s_own_command_settles_it_without_the_process_table(
    monkeypatch, tmp_path
):
    """The cheap branch is cheap on purpose.

    `#{pane_current_command}` is already a foreground answer - tmux names the
    process in the terminal's foreground group - so a micro it names needs no
    walk and no `ps`. This is on `current_plan`'s path, which runs on every plan
    open.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket="sock")
    walked: list[int] = []
    monkeypatch.setattr(Frame, "tmux", lambda self, args, **kw: _Reply("micro"))
    monkeypatch.setattr(Frame, "pane_pid", lambda self, pane: 4242)
    monkeypatch.setattr(
        Frame, "_process_tree", staticmethod(lambda pid: walked.append(pid) or [pid])
    )

    assert frame._pane_has_micro("%1") is True
    assert walked == [], "it walked the process table for an answer tmux gave it"


def test_a_group_of_zero_is_no_foreground_group_either(monkeypatch):
    """macOS spells "no controlling terminal" as 0, Linux as -1.

    Measured on both on 2026-12-14: an ssh command with no tty reports `tpgid`
    0 on Darwin and -1 on Linux. The guard is `> 0` so that neither is read as
    a process group, and group 0 never matches a real candidate anyway.
    """
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, " 0\n", ""),
    )

    assert Frame._pane_foreground_group(4242) is None
