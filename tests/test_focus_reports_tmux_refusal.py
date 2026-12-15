"""A focus that tmux refused is reported as a focus that did not happen.

`current_chat` has three returns that select a pane. The focus-only one, added
2026-12-11, reads `select-pane`'s result and raises when tmux refuses; the two
LAUNCHING ones discarded it and reported `opened` regardless. tmux refuses a
pane that closed between the listing that named it and the selection itself,
which is an ordinary race: `role_panes` lists, the person closes the pane, the
selection arrives.

The two launching paths report rather than raise, and the reasons differ per
path - see the comments at each return in `frame.py`. What they have in common is
that something real already happened (a driver started, or the record was
written awake), so an exception claiming nothing happened would be the worse
lie. `pane_focus` is fixed the same way: its `focused` key answered "there is a
pane to focus", which is a different question.

In `current_chat` the extra keys appear ONLY on a refusal. A success returns
exactly the dict it returned before - `test_protocol` pins two of them by
equality, and widening a success shape was not the fault being fixed.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid

import pytest

from hive_ide import __version__
from hive_ide.drivers import bundled_drivers
from hive_ide.errors import HiveIdeError
from hive_ide.frame import Frame
from hive_ide.store import StateStore

requires_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is unavailable"
)


def _source() -> dict:
    return {"kind": "stable", "interpreter": os.sys.executable, "version": __version__}


def _session(store, name="FOCUS", *, driver_id="claude"):
    driver = bundled_drivers()[driver_id]
    return store.create_session(
        name=name,
        working_dir=store.workspace_key,
        source=_source(),
        driver=driver.resolve(
            name=name,
            working_dir=str(store.workspace_key),
            conversation_reference="7b4fe520-focus",
        ),
    )


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return StateStore(tmp_path / "state", workspace)


class _Reply:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = ""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


class _Tmux:
    """Answers `pane_current_command`, and refuses `select-pane` on demand."""

    def __init__(self, current: str = "claude", *, selects: bool = True):
        self.current = current
        self.selects = selects
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if "#{pane_current_command}" in args:
            return _Reply(self.current)
        if args[:1] == ["select-pane"]:
            if self.selects:
                return _Reply()
            return _Reply(returncode=1, stderr="can't find pane: %4")
        return _Reply()

    def selected(self) -> list[str]:
        return [a[-1] for a in self.calls if a[:1] == ["select-pane"]]


def _agent_pane(monkeypatch, tmux, *, caller: bool | None = False):
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: caller)
    monkeypatch.setattr(Frame, "tmux", tmux)


# -- the pane that is already running an agent -----------------------------


def test_an_existing_pane_tmux_will_not_select_is_not_reported_as_focused(
    store, monkeypatch
):
    record = _session(store)
    record["sleep"] = {"state": "sleeping"}
    store.write("sessions", record["id"], record)
    tmux = _Tmux(current="claude", selects=False)
    _agent_pane(monkeypatch, tmux)

    result = Frame(store, socket="sock").current_chat(record)

    assert result["opened"] == "existing-agent-pane"
    assert result["focused"] is False
    assert "could not be focused" in result["say"]
    assert tmux.selected() == ["%4"], "it never even tried to select"


def test_an_existing_pane_tmux_selects_reports_the_focus_it_got(store, monkeypatch):
    record = _session(store)
    tmux = _Tmux(current="claude")
    _agent_pane(monkeypatch, tmux)

    result = Frame(store, socket="sock").current_chat(record)

    assert result == {
        "session_id": record["id"],
        "driver": "claude",
        "opened": "existing-agent-pane",
    }, "a focus that worked returns exactly what it always returned"
    assert tmux.selected() == ["%4"]


def test_the_record_is_still_written_awake_when_the_focus_is_refused(
    store, monkeypatch
):
    """Why this path reports instead of raising: it mutates first.

    `clear_sleep` has already written the session awake by the time the
    selection is attempted. An exception would tell the caller nothing
    happened, and something did.
    """
    record = _session(store)
    record["sleep"] = {"state": "sleeping"}
    store.write("sessions", record["id"], record)
    _agent_pane(monkeypatch, _Tmux(current="claude", selects=False))

    Frame(store, socket="sock").current_chat(record)

    assert store.find_session(record["id"]).get("sleep") is None


# -- the pane the driver was just respawned into ---------------------------


def test_a_respawned_agent_is_reported_even_when_the_focus_is_refused(
    store, monkeypatch
):
    """The launch happened. Raising here invites a second driver.

    `respawn_agent` started a driver on this session's conversation; a caller
    told "that failed" retries, and the retry attaches a second process to a
    conversation the first one holds - the fault the conversation guard exists
    for. So the launch is reported as the success it is, with the focus named
    separately.
    """
    record = _session(store)
    tmux = _Tmux(current="bash", selects=False)
    _agent_pane(monkeypatch, tmux)
    respawned: list[str] = []
    monkeypatch.setattr(
        Frame,
        "respawn_agent",
        lambda self, rec, pane: (respawned.append(pane), True)[1],
    )

    result = Frame(store, socket="sock").current_chat(record)

    assert respawned == ["%4"], "the driver was not started"
    assert result["opened"] == "agent-pane"
    assert result["focused"] is False
    assert "is running in pane %4" in result["say"]
    assert "not affected" in result["say"]


def test_a_respawned_agent_reports_a_focus_that_worked(store, monkeypatch):
    record = _session(store)
    _agent_pane(monkeypatch, _Tmux(current="bash"))
    monkeypatch.setattr(Frame, "respawn_agent", lambda self, rec, pane: True)

    result = Frame(store, socket="sock").current_chat(record)

    assert result == {
        "session_id": record["id"],
        "driver": "claude",
        "opened": "agent-pane",
    }, "a focus that worked returns exactly what it always returned"


# -- the focus-only path keeps the stricter answer it was given ------------


def test_focus_only_still_raises_rather_than_reporting(store, monkeypatch):
    """Unchanged on purpose: nothing happened there, so nothing is reported.

    The modal reads `ok` to decide whether to close itself, and this path
    neither launches nor writes - an error is the honest shape.

    An UNSETTLED caller verdict, which is what that path now requires: an idle
    agent pane the caller is provably standing outside of is WOKEN by a
    focus-only `chat` (the respawn runs in the pane, over tmux), and a wake that
    tmux then will not focus is reported rather than raised, like the other two
    launching returns. What stayed is the pane this caller may not touch.
    """
    record = _session(store)
    _agent_pane(monkeypatch, _Tmux(current="bash", selects=False), caller=None)

    with pytest.raises(HiveIdeError) as raised:
        Frame(store, socket="sock").current_chat(record, launch=False)

    assert "%4" in str(raised.value)


def test_focus_only_returns_its_unchanged_success_shape(store, monkeypatch):
    """The same return, reached the same way: an unprovable pane, focused."""
    record = _session(store)
    _agent_pane(monkeypatch, _Tmux(current="bash"), caller=None)

    result = Frame(store, socket="sock").current_chat(record, launch=False)

    assert "focused" not in result, "this path proves it by raising instead"
    assert result["agent_running"] is False
    assert result["opened"] == "existing-agent-pane"


# -- and the leased-pane focus command answers the same question -----------


def test_pane_focus_reports_a_refused_selection(store, monkeypatch):
    """`focused` used to mean "a pane was named", which is not the question."""
    from hive_ide import cli

    record = _session(store)
    monkeypatch.setattr(cli, "_current_record", lambda args: (store, record))
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "tmux", _Tmux(selects=False))
    monkeypatch.setattr(
        cli.LeaseStore, "live", lambda self, sid: {"role": "agent", "pane": "%4"}
    )

    class _Args:
        tmux_socket = "sock"
        config = None
        session_id = record["id"]
        state_home = None
        workspace_key = None

    result = cli.cmd_pane_focus(_Args())

    assert result["pane_id"] == "%4"
    assert result["focused"] is False


# -- the race itself, against a real tmux server ---------------------------


@requires_tmux
def test_a_pane_that_closed_after_the_listing_is_refused_by_real_tmux(tmp_path):
    """No stubbed return code: tmux is asked about a pane that is really gone.

    This is the race the two launching paths were blind to - `role_panes` names
    a pane, it closes, the selection arrives - reproduced end to end rather than
    asserted from an injected `returncode`.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    socket = f"hive-ide-focus-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    frame = Frame(StateStore(tmp_path / "state", workspace), socket=socket)
    subprocess.run(
        ["tmux", "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s",
         frame.target, "sh", "-c", "while :; do sleep 30; done"],
        capture_output=True, text=True,
    )
    try:
        # A second pane, so that killing the first leaves the SERVER up: the
        # refusal then has to be about the pane, not about a server that went
        # away with it.
        subprocess.run(
            ["tmux", "-L", socket, "split-window", "-d", "-t", frame.target,
             "sh", "-c", "while :; do sleep 30; done"],
            capture_output=True, text=True,
        )
        listed = subprocess.run(
            ["tmux", "-L", socket, "list-panes", "-a", "-F", "#{pane_id}"],
            capture_output=True, text=True,
        ).stdout.split()
        assert len(listed) == 2, listed
        pane_id = listed[0]
        assert frame.focus_pane(pane_id) is True, "a live pane was not selectable"
        subprocess.run(
            ["tmux", "-L", socket, "kill-pane", "-t", pane_id],
            capture_output=True, text=True,
        )
        still_there = subprocess.run(
            ["tmux", "-L", socket, "list-panes", "-a", "-F", "#{pane_id}"],
            capture_output=True, text=True,
        ).stdout.split()
        assert still_there == [listed[1]], still_there
        assert frame.focus_pane(pane_id) is False
    finally:
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"], capture_output=True, text=True
        )


def test_pane_focus_reports_no_focus_when_the_session_has_no_leased_pane(
    store, monkeypatch
):
    """The other half of the same question: nothing was focused here either.

    This branch sends the person a status-line message and focuses nothing, so
    `focused` is False - it was True for as long as the key answered "a pane was
    named", because `bool(None)` happened to agree with it.
    """
    from hive_ide import cli

    record = _session(store)
    tmux = _Tmux()
    monkeypatch.setattr(cli, "_current_record", lambda args: (store, record))
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "tmux", tmux)
    monkeypatch.setattr(cli.LeaseStore, "live", lambda self, sid: None)

    class _Args:
        tmux_socket = "sock"
        config = None
        session_id = record["id"]
        state_home = None
        workspace_key = None

    result = cli.cmd_pane_focus(_Args())

    assert result["pane_id"] is None
    assert result["focused"] is False
    assert tmux.selected() == [], "a pane was selected with no lease to name one"
    assert any(a[:1] == ["display-message"] for a in tmux.calls)
