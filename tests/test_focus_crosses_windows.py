"""Focusing a pane has to move the client, or it focuses nothing anyone sees.

`focus_pane` was `select-pane -t <pane>` alone. tmux reads that as "make this
the active pane OF ITS OWN WINDOW"; it never changes which window the client is
looking at. Every caller in the package assumed otherwise.

It shows up worst on the wake 4.1.2 restored. The options modal is opened by
RIGHT-CLICKING a sidebar row, and that does not switch to the row's session -
`IdeSidebar.switch` runs on selection, not on the context menu. So the chat row
on a sleeping row relaunched the driver correctly, cleared the sleep flag,
reported success, and left the person staring at the window they were already
on: "I wake up a sleeping session and the IDE does not focus into it".

The same bug is under `prefix + m` (focus the leased pane) and under any `chat`
whose session is not the current window.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from hive_ide import __version__
from hive_ide.drivers import bundled_drivers
from hive_ide.frame import Frame
from hive_ide.store import StateStore


def _source() -> dict:
    return {"kind": "stable", "interpreter": os.sys.executable, "version": __version__}


class _Reply:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = ""


class _Tmux:
    """Records every tmux call; refuses the verbs named in `refuse`."""

    def __init__(self, current: str = "fish", refuse: tuple[str, ...] = ()):
        self.current = current
        self.refuse = refuse
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if "#{pane_current_command}" in args:
            return _Reply(self.current)
        if args and args[0] in self.refuse:
            return _Reply(returncode=1)
        return _Reply()

    def verbs(self) -> list[str]:
        return [call[0] for call in self.calls if call]


@pytest.fixture
def frame(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    built = Frame(store, socket="hive-ide-test-never-started")
    return built


def test_the_window_is_selected_before_the_pane(frame, monkeypatch):
    tmux = _Tmux()
    monkeypatch.setattr(Frame, "tmux", tmux)

    assert frame.focus_pane("%7") is True

    assert tmux.verbs() == ["select-window", "select-pane"]
    assert all(call[-1] == "%7" for call in tmux.calls)


def test_a_window_tmux_will_not_select_is_not_reported_as_focused(frame, monkeypatch):
    """A pane that closed between the listing and here takes its window with it.

    Reported, not guessed: the old code discarded the return code entirely and
    told the caller a focus had happened.
    """
    tmux = _Tmux(refuse=("select-window",))
    monkeypatch.setattr(Frame, "tmux", tmux)

    assert frame.focus_pane("%7") is False
    assert "select-pane" not in tmux.verbs(), "a vanished window has no pane to focus"


def test_a_refused_pane_selection_still_reports_false(frame, monkeypatch):
    """The pre-existing verdict survives: the window moved, the pane did not."""
    tmux = _Tmux(refuse=("select-pane",))
    monkeypatch.setattr(Frame, "tmux", tmux)

    assert frame.focus_pane("%7") is False
    assert tmux.verbs() == ["select-window", "select-pane"]


# -- the pane the caller may not relaunch ----------------------------------


def _awake(store):
    return store.create_session(
        name="CHAT",
        working_dir=store.workspace_key,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT",
            working_dir=str(store.workspace_key),
            conversation_reference="ref-idle",
        ),
    )


def test_an_idle_pane_report_also_brings_its_window(tmp_path, monkeypatch):
    """This return is a SENTENCE about what is in a pane.

    `_focused_idle_pane` is what a focus-only `chat` answers with when it may
    not take the pane - an awake session whose driver exited, or one with
    something still running under the shell. Its whole payload is "the agent
    pane is focused, but ... "; said about a pane in a window the person is not
    looking at, it describes nothing they can see.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = _awake(store)
    tmux = _Tmux(current="bash")
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%9"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    monkeypatch.setattr(Frame, "tmux", tmux)

    result = Frame(store, socket="sock").current_chat(record, launch=False)

    assert result["opened"] == "existing-agent-pane"
    assert [c[0] for c in tmux.calls if c[0].startswith("select")] == [
        "select-window",
        "select-pane",
    ]


def test_an_idle_pane_whose_window_is_gone_is_not_reported_as_focused(
    tmp_path, monkeypatch
):
    """The refusal this path already raised for a pane, now for its window."""
    from hive_ide.errors import HiveIdeError

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = _awake(store)
    tmux = _Tmux(current="bash", refuse=("select-window",))
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%9"})
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    monkeypatch.setattr(Frame, "tmux", tmux)

    with pytest.raises(HiveIdeError):
        Frame(store, socket="sock").current_chat(record, launch=False)

    assert "select-pane" not in tmux.verbs()
