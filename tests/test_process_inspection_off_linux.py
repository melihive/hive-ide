"""Process inspection on the platforms with no `/proc`.

Both readers in `pane_lease` used to read `/proc/<pid>/stat` and nothing else,
so on macOS and the BSDs they failed OPEN rather than closed:

* `process_start` returned None for every pid. Every identity guard written as
  `not lease.get("pid_start") or process_start(pid) == lease["pid_start"]` was
  therefore vacuously true, so `LeaseStore.alive` degenerated to a bare
  liveness probe and a recycled pid made a dead lease read as live.
* `process_alive`'s zombie check fell to `except OSError: return True`, so a
  zombie supervisor - which cannot restore a pane - counted as alive.

The first failure that surfaced any of this was neither of those: macOS answers
`killpg` on a group whose leader has gone with EPERM where Linux answers ESRCH,
and only `ProcessLookupError` was caught, so the exception escaped `kill_child`
and took the whole lease `restore()` with it.

The tests below force the no-procfs path by making `_proc_stat` return None,
which is exactly what it does on a machine without `/proc`.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

from hive_ide import pane_lease
from hive_ide.pane_lease import (
    PaneLeases,
    kill_process_group,
    process_alive,
    process_start,
)


@pytest.fixture
def no_procfs(monkeypatch):
    """Make every `/proc` read come back empty, as it does off Linux."""
    monkeypatch.setattr(pane_lease, "_proc_stat", lambda pid: None)


@pytest.fixture
def sleeper():
    """A live child in its own process group, reaped by the fixture."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        yield child
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        child.wait()


def test_a_start_time_is_reported_without_procfs(no_procfs, sleeper):
    """The guard has something to compare, which is the whole point of it."""
    reported = process_start(sleeper.pid)

    assert reported
    # And it is stable: a guard that compared two different readings of the same
    # live process would refuse every operation it gates.
    assert process_start(sleeper.pid) == reported


def test_the_identity_guard_engages_without_procfs(no_procfs, sleeper):
    """A lease whose recorded start does not match is not the same process.

    With `process_start` returning None this comparison could not fail, which
    is how a reused pid read as the original holder.
    """
    recorded = process_start(sleeper.pid)
    assert PaneLeases.kill_child({"child_pid": sleeper.pid, "child_start": "not-it"}) is None
    assert sleeper.poll() is None, "a mismatched record must not kill anything"

    PaneLeases.kill_child({"child_pid": sleeper.pid, "child_start": recorded})
    deadline = time.monotonic() + 10
    while sleeper.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sleeper.poll() is not None, "the matching record should have killed it"


def test_an_unconfirmable_pid_is_left_alone(no_procfs, sleeper):
    """No recorded start time is not permission to signal a process group.

    The pid came out of a lease file that another process wrote; without the
    start time there is nothing tying it to the process running under it now.
    """
    PaneLeases.kill_child({"child_pid": sleeper.pid})

    time.sleep(0.2)
    assert sleeper.poll() is None


def test_a_zombie_is_not_alive_without_procfs(no_procfs):
    """`kill(pid, 0)` succeeds for a zombie, so it cannot be the only question.

    A zombie holds its pid until it is reaped. Off Linux the zombie check used
    to fall through to `return True`, so a dead supervisor's lease read as live
    and `repair` preserved a pane nobody was holding.
    """
    child = subprocess.Popen([sys.executable, "-c", ""])
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            os.kill(child.pid, 0)  # still addressable, i.e. not yet reaped
            if not process_alive(child.pid):
                break
            time.sleep(0.05)
        else:  # pragma: no cover - only on a machine that never reaps
            pytest.fail("the child never became a zombie")
    finally:
        child.wait()


def test_a_live_process_is_alive_without_procfs(no_procfs, sleeper):
    """The counterpart: the zombie check must not call everything dead."""
    assert process_alive(sleeper.pid) is True


def test_an_unreadable_process_is_treated_as_alive(no_procfs, sleeper, monkeypatch):
    """Unknown does nothing: a lease read as live is preserved, not torn down.

    Preserving a lease too long is recoverable. Killing the pane of a session
    someone is working in is not.
    """
    monkeypatch.setattr(pane_lease, "_ps_process", lambda pid: None)

    assert process_alive(sleeper.pid) is True


def test_a_group_already_gone_is_not_an_error(monkeypatch):
    """macOS reports EPERM where Linux reports ESRCH; neither is a failure.

    The unhandled EPERM escaped `kill_child` and failed the lease `restore()`
    that called it, which is the macOS CI failure this phase started from.
    """
    for error in (ProcessLookupError, PermissionError):
        raised = []

        def refuse(pid, sig, _error=error):
            raised.append(pid)
            raise _error(1, "Operation not permitted")

        monkeypatch.setattr(pane_lease.os, "killpg", refuse)
        kill_process_group(4242)

        assert raised == [4242], f"{error.__name__} should have been attempted"


def test_the_supervisor_kills_its_own_group_without_the_guard():
    """The supervisor holds the child's handle, so there is nothing to confirm.

    An unreaped child's pid cannot be recycled, so the lease-file guard has
    nothing to add - and would only refuse the kill, leaving the `child.wait()`
    that follows it with nothing to wait for.
    """
    source = (pane_lease.__file__.rsplit("/", 1)[0]) + "/pane_supervisor.py"
    with open(source, encoding="utf-8") as handle:
        body = handle.read()

    assert "kill_process_group(child.pid)" in body
    assert "PaneLeases.kill_child" not in body
