"""A tmux control command a wedged server can no longer hang the UI with.

Ten `subprocess.run(..., stdout=DEVNULL, stderr=DEVNULL)` copies across
`sidebar.py`, `newmodal.py` and `optionsmodal.py` sent tmux a control message
and threw the output away. None of them passed a `timeout`, and all of them run
on a keystroke path — the sidebar's click handler, the new-session modal, the
options modal — so an unresponsive server blocked the interface with no bound at
all and the person saw a dead UI rather than a failed action.

The bound is the reason `tmux_cmd.py` exists; the folded `-L` prologue is the
tidy-up that came with it. The exemption matters as much as the bound: a
`display-popup -E` blocks for as long as the person keeps the popup open, so
those two callers pass `timeout=None` on purpose, and a bound applied there
would close a window mid-use.

`test_a_server_that_never_answers...` drives a REAL slow child rather than
asserting on a keyword argument, because the argument is only evidence that the
call was written a certain way, not that anything times out.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from hive_ide import newmodal, optionsmodal, popup, sidebar
from hive_ide.tmux_cmd import CONTROL_TIMEOUT, FAILED, TmuxCommand

UI_MODULES = (sidebar, newmodal, optionsmodal, popup)


def test_the_socket_is_pinned_only_when_there_is_one():
    """An empty socket means "the server this process already belongs to"."""
    assert TmuxCommand.prefix() == ["tmux"]
    assert TmuxCommand.prefix("") == ["tmux"]
    assert TmuxCommand.prefix("hive-ide") == ["tmux", "-L", "hive-ide"]
    assert TmuxCommand.argv(["select-pane", "-t", "@1.1"], socket="s") == [
        "tmux",
        "-L",
        "s",
        "select-pane",
        "-t",
        "@1.1",
    ]


def test_a_control_command_carries_the_bound():
    with patch("hive_ide.tmux_cmd.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0)
        TmuxCommand.fire(["select-window", "-t", "@4"])
    assert run.call_args.kwargs["timeout"] == CONTROL_TIMEOUT


def test_a_server_that_never_answers_reports_failure_instead_of_hanging():
    """End to end, against a real child that outlives the bound."""
    with patch.object(TmuxCommand, "argv", staticmethod(lambda *a, **k: ["sleep", "5"])):
        started = time.monotonic()
        code = TmuxCommand.fire(["select-pane", "-t", "@1.1"], timeout=0.3)
        elapsed = time.monotonic() - started
    assert code == FAILED
    assert elapsed < 3, f"the call waited {elapsed:.1f}s on a 0.3s bound"


def test_a_timeout_is_not_an_oserror_and_is_still_caught():
    """`TimeoutExpired` is a SubprocessError: an `except OSError` would miss it."""
    assert not issubclass(subprocess.TimeoutExpired, OSError)
    with patch(
        "hive_ide.tmux_cmd.subprocess.run",
        side_effect=subprocess.TimeoutExpired(["tmux"], 2.0),
    ):
        assert TmuxCommand.fire(["kill-window"]) == FAILED


def test_a_missing_tmux_binary_reports_failure_instead_of_raising():
    with patch("hive_ide.tmux_cmd.subprocess.run", side_effect=FileNotFoundError("tmux")):
        assert TmuxCommand.fire(["kill-window"]) == FAILED


def test_a_failure_is_never_mistaken_for_a_selection():
    """Callers read `== 0`, so the failure code has to be non-zero."""
    assert FAILED != 0


def _popup_timeouts(method, *args) -> list[object]:
    with patch.object(TmuxCommand, "fire", return_value=0) as fire:
        method(*args)
    return [call.kwargs.get("timeout", "ABSENT") for call in fire.call_args_list]


def test_a_popup_is_exempt_from_the_bound_so_it_outlives_the_keystroke():
    """Bounding `display-popup -E` would close the person's window mid-use."""
    for method in (
        lambda: sidebar.IdeSidebar._launch_new_modal(Path("/tmp"), "repo"),
        lambda: sidebar.IdeSidebar._launch_options_modal(Path("/tmp"), "repo", "A"),
    ):
        timeouts = _popup_timeouts(method)
        assert timeouts == [None], timeouts


def test_every_ui_control_command_goes_through_the_bounded_helper():
    """A raw discard-the-output run in these modules is an unbounded one again.

    The needle is assembled rather than written, so this check cannot match
    itself in its own source.
    """
    needle = "stdout=subprocess." + "DEV" + "NULL"
    for module in UI_MODULES:
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert needle not in source, f"{Path(module.__file__).name} grew a raw fire"


def test_no_ui_module_rebuilds_the_socket_prologue():
    """The three hand-rolled `-L` prologues now have one home."""
    needle = 'tmux = ' + '["tmux"]'
    for module in UI_MODULES:
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert needle not in source, f"{Path(module.__file__).name} rebuilt the prologue"


def test_the_background_cli_is_bounded_too_and_survives_its_own_bound():
    """`_background_cli` captures instead of discarding, so it was not one of
    the ten — but it runs on the same keystroke path with the same fault, and it
    reports a failure rather than raising one."""
    with patch("hive_ide.optionsmodal.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        optionsmodal.IdeOptionsModal._background_cli(Path("/tmp"), ["list"])
    assert run.call_args.kwargs["timeout"] == CONTROL_TIMEOUT

    with patch(
        "hive_ide.optionsmodal.subprocess.run",
        side_effect=subprocess.TimeoutExpired(["tmux"], CONTROL_TIMEOUT),
    ):
        ok, detail = optionsmodal.IdeOptionsModal._background_cli(Path("/tmp"), ["list"])
    assert ok is False and detail
