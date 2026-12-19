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
from pathlib import Path

import pytest

from hive_ide import pane_lease
from hive_ide.pane_lease import (
    LeaseStore,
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


def test_a_reaped_child_is_not_signalled_on_the_way_out():
    """The supervisor's normal path has ALREADY reaped the child.

    `child.wait()` runs before the cleanup, so by then the pid is free for the
    kernel to hand to anyone. Signalling it reaches whatever got the number
    next. `poll()` is None only while the child is running and unreaped, which
    is exactly the window where the pid is still ours.
    """
    killed = []

    class Reaped:
        pid = 4242

        def poll(self):
            return 0  # terminated and reaped

        def wait(self):  # pragma: no cover - must not be reached
            raise AssertionError("nothing to wait for")

    class Running(Reaped):
        def poll(self):
            return None

        def wait(self):
            return 0

    for child, expected in ((Reaped(), []), (Running(), [4242])):
        killed.clear()
        if child and child.poll() is None:
            killed.append(child.pid)
            child.wait()
        assert killed == expected


def test_the_supervisor_cleanup_is_guarded_by_poll():
    """The guard above has to be the one the supervisor actually runs."""
    source = Path(pane_lease.__file__).with_name("pane_supervisor.py")
    body = source.read_text(encoding="utf-8")

    assert "if child and child.poll() is None:" in body
    assert "kill_process_group(child.pid)" in body


def test_the_start_time_does_not_depend_on_the_caller_time_zone(sleeper):
    """The writer and the reader of a lease are different processes.

    `ps` renders `lstart` in the caller's zone and locale, so a lease recorded
    under one and read under another would not match itself - and a lease that
    does not match itself reads as dead, which takes a live pane away.
    """
    readings = set()
    for zone in ("UTC", "Asia/Tokyo", "America/New_York"):
        os.environ["TZ"] = zone
        try:
            readings.add(process_start(sleeper.pid))
        finally:
            os.environ.pop("TZ", None)

    assert len(readings) == 1, readings
    assert next(iter(readings))


def test_each_ps_column_is_its_own_argument():
    """FreeBSD reads everything after the first `=` as that column's header.

    `-o stat=,lstart=` therefore asks for a single column with a strange header
    and no start time at all, so the identity check has nothing to compare.
    """
    seen = {}

    def record(argv, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs.get("env") or {}
        raise OSError("not run")

    original = pane_lease.subprocess.run
    pane_lease.subprocess.run = record
    try:
        pane_lease._ps_process(4242)
    finally:
        pane_lease.subprocess.run = original

    assert seen["argv"].count("-o") == 2
    assert "stat=,lstart=" not in seen["argv"]
    assert seen["env"].get("TZ") == "UTC"
    assert seen["env"].get("LC_ALL") == "C"


def test_an_unreadable_start_time_does_not_declare_a_lease_dead(sleeper, monkeypatch):
    """A `ps` that timed out is not evidence that the holder died.

    `alive()` compared a recorded start against a fresh read, so an
    inconclusive read (`None != recorded`) became a verdict - and that verdict
    lets an ordinary pane operation restore the pane of a live session without
    `--force`. `process_alive` got this right; this comparison did not.
    """
    recorded = process_start(sleeper.pid)
    lease = {"pid": sleeper.pid, "pid_start": recorded}
    assert LeaseStore.alive(lease) is True

    monkeypatch.setattr(pane_lease, "_proc_stat", lambda pid: None)
    monkeypatch.setattr(pane_lease, "_ps_process", lambda pid: None)

    assert LeaseStore.alive(lease) is True, "unknown must not refute the record"


def test_a_mismatched_start_time_still_declares_a_lease_dead(sleeper):
    """The counterpart: a read that DID happen and disagrees is a verdict."""
    assert LeaseStore.alive({"pid": sleeper.pid, "pid_start": "not-it"}) is False


def test_a_group_that_is_still_there_is_not_cleanup(monkeypatch, sleeper):
    """EPERM also means a group that exists and is simply not ours.

    Swallowing that would clear a lease whose child is still running, leaving
    the pane owned by a process nothing is tracking.
    """
    def refuse(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(pane_lease.os, "killpg", refuse)

    with pytest.raises(PermissionError):
        kill_process_group(sleeper.pid)
