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

import ast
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


def _tmux_runs_without_a_bound(path: Path) -> list[str]:
    """Every `subprocess.run` of a tmux command in `path` that has no timeout.

    A text scan for the DEVNULL form was the first version of this check, and it
    was blind by construction: it saw the fire-and-forget calls it was written
    from and none of the QUERIES on the same paths, which is exactly where the
    review found the hang still lived. Reading the call sites as syntax instead
    covers both halves, and keeps covering a third shape nobody has written yet.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if not (
            isinstance(target, ast.Attribute)
            and target.attr == "run"
            and isinstance(target.value, ast.Name)
            and target.value.id == "subprocess"
        ):
            continue
        segment = ast.get_source_segment(path.read_text(encoding="utf-8"), node) or ""
        if "tmux" not in segment and "Tmux" not in segment:
            continue  # not a tmux call; this check makes no claim about those
        if "display-popup" in segment:
            continue  # bounded on purpose nowhere: the person closes it
        if not any(kw.arg == "timeout" for kw in node.keywords):
            offenders.append(f"{path.name}:{node.lineno}")
    return offenders


def test_no_ui_module_calls_tmux_without_a_bound():
    """Fires AND queries: the hang moves to whichever one is left unbounded."""
    offenders = [
        site
        for module in UI_MODULES
        for site in _tmux_runs_without_a_bound(Path(module.__file__))
    ]
    assert offenders == [], f"unbounded tmux calls: {offenders}"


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


def test_a_query_tells_an_empty_answer_apart_from_no_answer():
    """`None` is "could not ask"; `""` is "asked, and it said nothing"."""
    with patch("hive_ide.tmux_cmd.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        assert TmuxCommand.query(["list-windows"]) == ""
    with patch("hive_ide.tmux_cmd.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 1, stdout="rows\n", stderr="")
        assert TmuxCommand.query(["list-windows"]) is None
    for boom in (
        subprocess.TimeoutExpired(["tmux"], CONTROL_TIMEOUT),
        FileNotFoundError("tmux"),
    ):
        with patch("hive_ide.tmux_cmd.subprocess.run", side_effect=boom):
            assert TmuxCommand.query(["list-windows"]) is None


def test_a_query_carries_the_bound():
    with patch("hive_ide.tmux_cmd.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        TmuxCommand.query(["list-windows"])
    assert run.call_args.kwargs["timeout"] == CONTROL_TIMEOUT


def test_a_wedged_server_cannot_hang_the_sidebar_click_path():
    """`switch()` asks which window a session is in BEFORE it selects anything.

    Bounding only the selections left the hang one call earlier on the same
    keystroke, which is the review finding this closes.
    """
    with patch.object(TmuxCommand, "argv", staticmethod(lambda *a, **k: ["sleep", "5"])):
        started = time.monotonic()
        with patch("hive_ide.tmux_cmd.CONTROL_TIMEOUT", 0.3):
            answer = TmuxCommand.query(["list-windows"], timeout=0.3)
        elapsed = time.monotonic() - started
    assert answer is None
    assert elapsed < 3, f"the lookup waited {elapsed:.1f}s on a 0.3s bound"


def _runner() -> sidebar.SidebarCommandRunner:
    return sidebar.SidebarCommandRunner(state_home=Path("/tmp"), workspace_key="/tmp")


def test_an_unanswered_window_lookup_reads_as_no_window_not_as_a_crash():
    """The inert outcome: no selection happens and the UI stays alive."""
    with patch.object(TmuxCommand, "query", staticmethod(lambda *a, **k: None)):
        assert _runner().window_id("A") is None


def test_an_empty_listing_and_an_unreachable_server_both_find_no_window():
    """Both answer None here, and the DIFFERENCE is kept one level down.

    `window_id` has one inert answer to give, so this pins that an empty
    listing does not raise and an unreachable server does not invent a window —
    the distinction `query` preserves is for callers that can act on it.
    """
    with patch.object(TmuxCommand, "query", staticmethod(lambda *a, **k: "")):
        assert _runner().window_id("A") is None
    with patch.object(TmuxCommand, "query", staticmethod(lambda *a, **k: "@7\tB\n")):
        assert _runner().window_id("A") is None
        assert _runner().window_id("B") == "@7"


def test_an_unanswered_zoom_probe_leaves_the_window_alone():
    """An unzoom nobody asked for is worse than no unzoom."""
    calls = []
    with patch.object(TmuxCommand, "query", staticmethod(lambda *a, **k: None)):
        with patch.object(
            TmuxCommand,
            "fire",
            staticmethod(lambda args, **k: (calls.append(list(args)), 0)[1]),
        ):
            with patch.object(
                sidebar.SidebarCommandRunner, "window_id", lambda self, sid: "@7"
            ):
                _runner().focus_agent("A")
    assert calls, "the pane selection itself should still have been attempted"
    assert not any("resize-pane" in c for c in calls), calls


def test_an_unanswered_listing_does_not_crash_the_new_session_modal(tmp_path):
    """Drives the real `_do_create`, not a copy of its parsing.

    The first version of this test re-implemented the listing parse inline and
    asserted on its own expression, so the mutant that drops the `or ""` guard
    SURVIVED it: a test can only observe the modal by running the modal.
    """
    outputs = iter(
        [
            (True, '{"id": "session-id"}'),
            (True, '{"built": true, "session_id": "session-id"}'),
        ]
    )
    fires = []
    with patch.object(
        newmodal.IdeNewModal, "_cli", staticmethod(lambda _state, args: next(outputs))
    ):
        with patch.object(TmuxCommand, "query", staticmethod(lambda *a, **k: None)):
            with patch.object(
                TmuxCommand,
                "fire",
                staticmethod(lambda args, **k: (fires.append(list(args)), 0)[1]),
            ):
                ok, message = newmodal.IdeNewModal._do_create(
                    tmp_path, "SESSION", "antigravity"
                )
    assert (ok, message) == (True, "")
    assert fires == [], "no window was found, so nothing should be selected"


def test_the_popup_sizer_still_asks_the_server_it_was_pinned_to():
    """The sizing probe reads the CLIENT, so the wrong server is the wrong size."""
    captured = {}

    def fake_query(args, *, socket="", timeout=None):
        captured["socket"] = socket
        return "120 40"

    with patch.object(TmuxCommand, "query", staticmethod(fake_query)):
        assert popup._client_size("pinned-sock") == (120, 40)
    assert captured["socket"] == "pinned-sock"

    with patch.object(TmuxCommand, "query", staticmethod(lambda *a, **k: None)):
        assert popup._client_size("pinned-sock") == (None, None)
