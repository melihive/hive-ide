"""The options modal's `chat` row never launches a driver in its own popup.

It does still wake a sleeping session: that relaunch happens in the session's
own agent pane, over tmux, and 4.1.0 blocked it along with the one that mattered
- so every sleeping session on the fleet answered the row with "the pane is
focused, but no agent is running in it" and could only be woken by typing
`hive-ide chat` into the pane by hand (`repair` leaves a sleeping session's
exited driver pane alone by design). The line `--focus-only` draws is between a
driver started HERE and a driver started THERE, not between focusing and
launching.

The fault the flag was added for: the action ran `cli chat`, and
`current_chat` only takes its focus branch while the caller is *not* the agent
pane: on a `True` verdict it falls through to running the recorded argv in the
foreground. Inside `display-popup`, with both pipes captured by the modal's own
runner, that is a driver starting in the popup and holding it for as long as the
agent lives. Codex reproduced it with the launch stubbed and read back
`opened="terminal"`.

Clearing the inherited `TMUX_PANE` (the same change set's first layer) removes
the known source of that wrong `True`. This is the second layer, and it does not
rely on a verdict at all: the modal says what it wants. The fallback itself stays
legitimate — a person in a driverless agent pane's own shell is told by the frame
to run `hive-ide chat`, and that must still start the agent.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from hive_ide import __version__
from hive_ide.cli import build_parser
from hive_ide.drivers import bundled_drivers
from hive_ide.errors import CommandOutcome, HiveIdeError, UsageError
from hive_ide.frame import Frame
from hive_ide.newmodal import IdeNewModal
from hive_ide.optionsmodal import IdeOptionsModal
from hive_ide.store import StateStore


def _source() -> dict:
    return {"kind": "stable", "interpreter": os.sys.executable, "version": __version__}


def _session(store, name="CHAT", *, driver_id="claude", reference="7b4fe520-chat"):
    driver = bundled_drivers()[driver_id]
    return store.create_session(
        name=name,
        working_dir=store.workspace_key,
        source=_source(),
        driver=driver.resolve(
            name=name,
            working_dir=str(store.workspace_key),
            conversation_reference=reference,
        ),
    )


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return StateStore(tmp_path / "state", workspace)


class _Reply:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = ""


class _Tmux:
    """Records every tmux call and answers `pane_current_command`."""

    def __init__(self, current: str = "claude"):
        self.current = current
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if "#{pane_current_command}" in args:
            return _Reply(self.current)
        return _Reply()

    def focused(self) -> list[str]:
        return [a[-1] for a in self.calls if a[:1] == ["select-pane"]]


@pytest.fixture
def no_launch(monkeypatch):
    """Nothing in these tests may actually run a driver."""
    launched: list[list[str]] = []

    def fake_run(argv, **kwargs):
        launched.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        Frame, "prepare_agent_launch", lambda self, rec, **kw: self.select_launch(rec)
    )
    return launched


# -- the modal asks for focus, in the command it actually runs --------------


def test_the_modal_chat_row_asks_the_cli_for_focus_only(monkeypatch, tmp_path):
    """The flag is in the argv the row runs, not merely available to it."""
    seen: list[list[str]] = []
    monkeypatch.setattr(
        IdeNewModal,
        "_cli",
        staticmethod(lambda skill_dir, args: (seen.append(list(args)), (True, ""))[1]),
    )

    IdeOptionsModal._command(tmp_path, "sess-1", "chat")

    assert seen, "the row ran no command"
    assert "--focus-only" in seen[0]
    assert "chat" in seen[0]


def test_the_plan_row_is_left_alone(monkeypatch, tmp_path):
    """Only `chat` gains the flag: `plan` has its own refusal inside the frame."""
    seen: list[list[str]] = []
    monkeypatch.setattr(
        IdeNewModal,
        "_cli",
        staticmethod(lambda skill_dir, args: (seen.append(list(args)), (True, ""))[1]),
    )

    IdeOptionsModal._command(tmp_path, "sess-1", "plan")

    assert "--focus-only" not in seen[0]


# -- a wrong True no longer reaches the launch -----------------------------


def test_a_caller_claiming_the_agent_pane_is_focused_not_launched(
    store, monkeypatch, no_launch
):
    """The reported shape: the popup's verdict says it IS the agent pane.

    Before this, `verdict is not True` sent it past the focus branch and the
    recorded argv ran in the popup.
    """
    record = _session(store)
    tmux = _Tmux(current="claude")
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: True)
    monkeypatch.setattr(Frame, "tmux", tmux)

    result = Frame(store, socket="sock").current_chat(record, launch=False)

    assert result["opened"] == "existing-agent-pane"
    assert tmux.focused() == ["%4"]
    assert no_launch == [], "a driver was started for a caller that asked to focus"


def test_an_intentional_chat_from_the_agent_pane_still_launches(
    store, monkeypatch, no_launch
):
    """The legitimate fallback, unchanged — this is why the fix is a flag.

    A person whose shell IS the agent pane runs `hive-ide chat` to start the
    agent, which is what the frame tells them to do when the pane is driverless.
    Refusing that would have broken the documented recovery.
    """
    record = _session(store)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: True)
    monkeypatch.setattr(Frame, "tmux", _Tmux(current="claude"))

    result = Frame(store, socket="sock").current_chat(record)

    assert result["opened"] == "terminal"
    assert no_launch, "the intentional launch was refused"
    # Not `no_launch[0]`: the launch selection scans for conversation holders
    # with `ps` before it runs anything.
    assert any(argv[0] == "claude" for argv in no_launch), no_launch


def test_an_ordinary_focus_is_untouched_by_the_flag(store, monkeypatch, no_launch):
    """A settled "not the caller" verdict behaves the same either way."""
    record = _session(store)
    record["sleep"] = {"state": "sleeping"}
    store.write("sessions", record["id"], record)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    monkeypatch.setattr(Frame, "tmux", _Tmux(current="claude"))

    frame = Frame(store, socket="sock")
    assert frame.current_chat(record, launch=False)["opened"] == "existing-agent-pane"
    assert frame.current_chat(record)["opened"] == "existing-agent-pane"
    assert no_launch == []
    # A pane with a live agent in it is awake either way — the half the
    # driverless path deliberately does not do.
    assert store.find_session(record["id"]).get("sleep") is None


# -- and where there is no pane, it refuses rather than opening anywhere ----


def test_focus_only_refuses_when_the_session_has_no_agent_pane(
    store, monkeypatch, no_launch
):
    record = _session(store)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(Frame, "tmux", _Tmux())

    with pytest.raises(CommandOutcome) as refusal:
        Frame(store, socket="sock").current_chat(record, launch=False)

    assert refusal.value.exit_code == 2
    assert refusal.value.payload["reason"] == "no_agent_pane"
    assert refusal.value.payload["panes_unknown"] is False
    assert "no agent pane to focus" in refusal.value.payload["message"]
    assert "hive-ide repair" in refusal.value.payload["message"]
    assert no_launch == []


def test_unreadable_panes_are_reported_as_unknown_not_as_absent(
    store, monkeypatch, no_launch
):
    """`role_panes` returning None is "could not look", a third answer.

    Reported as its own reason so the message does not tell someone their
    session has no agent pane when the truth is that nothing could be read.
    """
    record = _session(store)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: None)
    monkeypatch.setattr(Frame, "tmux", _Tmux())

    with pytest.raises(CommandOutcome) as refusal:
        Frame(store, socket="sock").current_chat(record, launch=False)

    assert refusal.value.payload["reason"] == "panes_unknown"
    assert refusal.value.payload["panes_unknown"] is True
    assert "could not be read" in refusal.value.payload["message"]
    assert no_launch == []


def test_a_sleeping_session_is_woken_in_its_own_agent_pane(
    store, monkeypatch, no_launch
):
    """The regression 4.1.0 shipped: the chat row stopped waking sleepers.

    An idle shell pane with the ORDINARY popup verdict - not the caller. The row
    is the only way a person has to wake a sleeping session without typing
    `hive-ide chat` into the pane themselves, and `repair` leaves a sleeping
    session's exited driver pane alone by design, so blocking the respawn here
    left no way back at all.

    What `launch=False` must still buy is asserted alongside: the driver is
    relaunched over tmux, IN the agent pane, and nothing is started in the
    caller's own terminal - which inside `display-popup` would be the popup.
    """
    record = _session(store)
    record["sleep"] = {"state": "sleeping"}
    store.write("sessions", record["id"], record)
    tmux = _Tmux(current="bash")
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    monkeypatch.setattr(Frame, "tmux", tmux)

    result = Frame(store, socket="sock").current_chat(record, launch=False)

    respawned = [c for c in tmux.calls if c[:1] == ["respawn-pane"]]
    assert respawned, f"the sleeping session was not woken: {tmux.calls}"
    assert "%4" in respawned[0], "something other than the agent pane was respawned"
    assert result["opened"] == "agent-pane"
    assert tmux.focused() == ["%4"]
    # The driver, specifically: `no_launch` records every `subprocess.run`, and
    # the respawn path legitimately shells out to `ps` to read the process tree.
    assert not [a for a in no_launch if a[:1] == ["claude"]], (
        f"a driver was started in the caller's own terminal: {no_launch}"
    )
    # Awake on disk. A record still marked asleep is read as "no agent here" by
    # everything downstream, including the row the person would click next.
    assert (store.find_session(record["id"]).get("sleep") or {}).get("state") != (
        "sleeping"
    )


def test_an_unprovable_pane_is_focused_and_never_killed(store, monkeypatch, no_launch):
    """The guarantee `launch=False` keeps: an unsettled verdict kills nothing.

    `respawn_agent` refuses unless the pane is provably NOT the caller's, and it
    refuses before it kills anything. The focus-only caller then does what it
    can - focus the pane and say what is in it - instead of taking a shell that
    may be the person's own.
    """
    record = _session(store)
    record["sleep"] = {"state": "sleeping"}
    store.write("sessions", record["id"], record)
    tmux = _Tmux(current="bash")
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    # Unknown, not False: tri-state, and only an exact False lets a respawn kill.
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: None)
    monkeypatch.setattr(Frame, "tmux", tmux)

    result = Frame(store, socket="sock").current_chat(record, launch=False)

    assert not [c for c in tmux.calls if c[:1] == ["respawn-pane"]], (
        "a pane that could not be proved idle was killed"
    )
    assert result["agent_running"] is False
    assert result["opened"] == "existing-agent-pane"
    assert "no agent is running in it" in result["say"]
    assert tmux.focused() == ["%4"]
    assert not [a for a in no_launch if a[:1] == ["claude"]], no_launch
    # Still asleep: this return leaves no agent running, and the record must not
    # say otherwise.
    assert (store.find_session(record["id"]).get("sleep") or {}).get("state") == (
        "sleeping"
    )


def test_a_woken_pane_tmux_will_not_focus_still_reports_the_agent(
    store, monkeypatch, no_launch
):
    """A refused selection after a successful wake is reported, never raised.

    The driver is already running in the pane by then: raising would tell the
    caller nothing happened, and a retry starts a second driver on the
    conversation this one holds.
    """
    record = _session(store)

    class _NoFocus(_Tmux):
        def __call__(self, args, **kwargs):
            reply = super().__call__(args, **kwargs)
            if args[:1] == ["select-pane"]:
                return _Reply("", returncode=1)
            return reply

    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    monkeypatch.setattr(Frame, "tmux", _NoFocus(current="bash"))

    result = Frame(store, socket="sock").current_chat(record, launch=False)

    assert result["opened"] == "agent-pane"
    assert result["focused"] is False
    assert "The agent is not affected" in result["say"]


def test_a_launching_caller_is_still_warned_when_it_may_be_in_the_pane(
    store, monkeypatch, no_launch
):
    """The pre-existing warning the focus-only branch now sits beside.

    An UNSETTLED verdict with an idle shell pane: `respawn_agent` refuses to
    kill a pane it cannot prove is not the caller's, and the launching caller is
    told to run `chat` from somewhere else. Wrapping that raise in `if launch:`
    is exactly the kind of edit that can silently drop it, and mutation said
    nothing here observed it.
    """
    record = _session(store)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    # Unknown, not False: tri-state, and only an exact False lets a respawn kill.
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: None)
    monkeypatch.setattr(Frame, "tmux", _Tmux(current="bash"))

    with pytest.raises(UsageError) as refusal:
        Frame(store, socket="sock").current_chat(record)

    assert "may be running" in str(refusal.value)
    assert "from another pane" in str(refusal.value)
    assert no_launch == [], "it warned and launched anyway"



def test_a_launching_caller_still_relaunches_an_idle_pane(
    store, monkeypatch, no_launch
):
    """The other half of the same branch: `chat` meant as a launch still is one.

    Gating the respawn on `launch` must not cost the ordinary relaunch of a
    pane whose agent exited, which is what `chat` is for.
    """
    record = _session(store)
    tmux = _Tmux(current="bash")
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    monkeypatch.setattr(Frame, "tmux", tmux)

    result = Frame(store, socket="sock").current_chat(record)

    assert result["opened"] == "agent-pane"
    assert [c for c in tmux.calls if c[:1] == ["respawn-pane"]], tmux.calls


def test_a_focus_that_tmux_refuses_is_not_reported_as_focused(
    store, monkeypatch, no_launch
):
    """The pane closed between the listing and the selection.

    The modal reads `ok` to decide whether to close itself, so a focus that
    silently failed leaves the person looking at an unchanged screen.
    """
    record = _session(store)

    class _Failing(_Tmux):
        def __call__(self, args, **kwargs):
            reply = super().__call__(args, **kwargs)
            if args[:1] == ["select-pane"]:
                return _Reply("", returncode=1)
            return reply

    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    # The path that returns WITHOUT an agent running, which is the one whose
    # whole value is the focus: nothing else happened, so a focus that did not
    # happen either must not come back as a success. (After a successful wake
    # the same refusal is reported rather than raised - the agent is running by
    # then - which `test_a_woken_pane_tmux_will_not_focus_still_reports_the_agent`
    # holds.)
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: None)
    monkeypatch.setattr(Frame, "tmux", _Failing(current="bash"))

    with pytest.raises(HiveIdeError):
        Frame(store, socket="sock").current_chat(record, launch=False)


def test_focus_only_never_consults_the_driver_or_writes_the_record(
    store, monkeypatch
):
    """Focusing needs no executable on PATH and changes nothing on disk.

    The CLI's launch preparation refuses when the driver is missing from the
    caller's own PATH and canonicalizes the stored launch argv under the lock.
    From a popup that meant "focus the agent pane" failing because the driver
    was not on the popup's PATH — and a read-only request rewriting the record.
    Codex round 1.
    """
    from hive_ide import cli

    record = _session(store)
    before = store.find_session(record["id"])

    def _no_registry(*a, **kw):
        raise AssertionError("focus-only consulted the driver registry")

    monkeypatch.setattr(cli, "configured_registry", _no_registry)
    monkeypatch.setattr(
        Frame, "current_chat", lambda self, rec, **kw: {"ok": True, "kwargs": kw}
    )

    args = build_parser().parse_args(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            str(store.workspace_key),
            "chat",
            f"--session-id={record['id']}",
            "--focus-only",
        ]
    )

    assert args.handler(args)["kwargs"] == {"launch": False}
    assert store.find_session(record["id"]) == before, "a focus request wrote"


# -- the flag is wired from the command line through to the frame ----------


def test_the_cli_flag_reaches_the_frame(store, monkeypatch, tmp_path):
    record = _session(store, driver_id="term", reference=None)
    seen: dict = {}
    monkeypatch.setattr(
        Frame,
        "current_chat",
        lambda self, rec, **kwargs: seen.setdefault("kwargs", kwargs) or {"ok": True},
    )

    base = [
        "--state-home",
        str(store.home),
        "--workspace-key",
        str(store.workspace_key),
    ]
    parser = build_parser()

    args = parser.parse_args([*base, "chat", f"--session-id={record['id']}"])
    args.handler(args)
    assert seen["kwargs"] == {"launch": True}, "the default must still launch"

    seen.clear()
    args = parser.parse_args(
        [*base, "chat", f"--session-id={record['id']}", "--focus-only"]
    )
    args.handler(args)
    assert seen["kwargs"] == {"launch": False}
