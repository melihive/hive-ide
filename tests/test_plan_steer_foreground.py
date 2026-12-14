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

requires_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is unavailable"
)
requires_bash = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash (job control) is unavailable"
)


def _wait_for(predicate, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    return None


@pytest.fixture
def editor(tmp_path):
    """A program really called `micro` that sits reading its terminal.

    A copy of `cat`, not a script: `/proc/<pid>/comm` and `ps -o comm=` report
    the EXECUTABLE's name, so a `#!/bin/sh` wrapper called micro would be read
    as `sh` - and the production code matches on that name.
    """
    source = shutil.which("cat")
    if source is None:
        pytest.skip("cat is unavailable")
    binary = tmp_path / "bin" / "micro"
    binary.parent.mkdir(parents=True)
    shutil.copy2(source, binary)
    binary.chmod(0o755)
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


def _micro_pids(frame, pane_id: str) -> list[int]:
    pid = frame.pane_pid(pane_id)
    return [
        candidate
        for candidate in frame._process_tree(pid)
        if Frame._process_command_name(candidate) == "micro"
    ]


@requires_tmux
@requires_bash
def test_a_suspended_editor_is_not_the_pane_s_reader(pane, editor):
    """The whole bug, start to finish, with nothing stubbed."""
    frame, pane_id = pane

    frame.tmux(["send-keys", "-t", pane_id, f"{editor}", "Enter"])
    assert _wait_for(lambda: _current(frame, pane_id) == "micro"), "micro never ran"
    assert frame._pane_has_micro(pane_id) is True

    frame.tmux(["send-keys", "-t", pane_id, "C-z"])
    assert _wait_for(lambda: _current(frame, pane_id) != "micro"), "it stayed in front"

    # It is still THERE - that is the point. The old scan found exactly this and
    # called it a reader.
    assert _micro_pids(frame, pane_id), "the editor exited instead of stopping"
    assert frame._pane_has_micro(pane_id) is False

    # And it comes back: the answer tracks the terminal, it does not latch.
    frame.tmux(["send-keys", "-t", pane_id, "fg", "Enter"])
    assert _wait_for(lambda: _current(frame, pane_id) == "micro"), "fg did not resume"
    assert frame._pane_has_micro(pane_id) is True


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

    frame.tmux(["send-keys", "-t", pane_id, f"{editor}", "Enter"])
    assert _wait_for(lambda: _current(frame, pane_id) == "micro")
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
    frame.tmux(["send-keys", "-t", pane_id, f"{editor}", "Enter"])
    assert _wait_for(lambda: _current(frame, pane_id) == "micro")
    assert frame._pane_has_micro(pane_id) is True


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
