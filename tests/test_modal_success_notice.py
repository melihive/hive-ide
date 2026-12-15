"""A row that succeeded with something to say says it.

The chat row focuses the session's agent pane. When no agent is running there
it returns a `say` explaining that the pane is focused and how to start one -
and nobody ever read it: the row passed `--quiet`, which suppresses the CLI's
own output, and the modal dropped `detail` on success, surfacing it only
through `_bail` on failure. Clicking `chat` on a session whose agent had exited
focused an idle shell and explained nothing.

Nothing new carries the message. `chat` is in `QUIET_SUCCESS_COMMANDS`, so the
CLI already prints the result's `say` and nothing else - the row stops
suppressing it - and `_notice` is `_bail`'s sibling, the screen a popup needs
because `display-popup -E` closes the moment its command exits. A row with
nothing to say still closes silently.

Asserted at the modal boundary, which is where the bug was: the frame's return
carried the sentence all along.
"""
from __future__ import annotations

from pathlib import Path

from hive_ide.newmodal import IdeNewModal
from hive_ide.optionsmodal import IdeOptionsModal

IDLE_PANE_SAY = (
    "The agent pane is focused, but no agent is running in it. "
    "Run `hive-ide chat` from that pane to start one."
)


def test_the_chat_row_no_longer_suppresses_the_cli_output(monkeypatch, tmp_path):
    """`--quiet` is what threw the sentence away before the modal saw it."""
    seen: list[list[str]] = []
    monkeypatch.setattr(
        "hive_ide.optionsmodal.IdeNewModal._cli",
        staticmethod(lambda skill_dir, args: (seen.append(list(args)), (True, ""))[1]),
    )
    monkeypatch.setattr("hive_ide.optionsmodal.IdeNewModal._tmux_socket", "socket")

    IdeOptionsModal._command(tmp_path, "sess-1", "chat")

    assert "--quiet" not in seen[0]
    assert seen[0][0] == "chat"
    assert "--focus-only" in seen[0]


def test_every_other_row_stays_quiet(monkeypatch, tmp_path):
    """The change is one row's. A silent success stays silent everywhere else.

    EVERY other action, read off `_command` itself rather than a list of four
    that happened to come to mind: cross-model review pointed out that a
    hand-picked subset lets `--quiet` fall off `plan-modal`, `scratchpad`,
    `rename` or `plan-clear` without failing anything. A row added later is
    covered the moment it is dispatched.
    """
    seen: list[list[str]] = []
    monkeypatch.setattr(
        "hive_ide.optionsmodal.IdeNewModal._cli",
        staticmethod(lambda skill_dir, args: (seen.append(list(args)), (True, ""))[1]),
    )
    monkeypatch.setattr(
        "hive_ide.optionsmodal.IdeOptionsModal._background_cli",
        staticmethod(lambda skill_dir, args: (seen.append(list(args)), (True, ""))[1]),
    )
    monkeypatch.setattr("hive_ide.optionsmodal.IdeNewModal._tmux_socket", "socket")

    dispatched = _dispatched_actions()
    assert "chat" in dispatched, "the one row this test exempts is gone"
    for action in dispatched - {"chat"}:
        IdeOptionsModal._command(tmp_path, "sess-1", action, name="NEW NAME")

    assert len(seen) == len(dispatched) - 1, (sorted(dispatched), seen)
    assert all(args[0] == "--quiet" for args in seen), seen


def _dispatched_actions() -> set[str]:
    """Every action `_command` branches on, read from its source.

    A test that lists them by hand goes stale the first time a row is added,
    and silently: the row it forgot is the one with the bug.
    """
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(IdeOptionsModal._command)))
    found: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "action"
            and len(node.comparators) == 1
            and isinstance(node.comparators[0], ast.Constant)
            and isinstance(node.comparators[0].value, str)
        ):
            found.add(node.comparators[0].value)
    assert found, "no dispatched actions were found; the parse is wrong"
    return found


def test_a_successful_row_with_a_message_shows_it(capsys):
    """The gate: the sentence reaches the person who clicked the row."""
    code = IdeOptionsModal._after_command("chat", True, IDLE_PANE_SAY + "\n")

    out = capsys.readouterr().out
    assert code == 0, "a success must not be reported as a failure"
    assert "no agent is running in it" in out
    assert "press any key to close" in out, "the popup would close before it was read"
    assert "Cannot open" not in out, "a success rendered as a failure"


def test_a_successful_row_with_nothing_to_say_closes_silently(capsys):
    code = IdeOptionsModal._after_command("plan", True, "")

    assert code == 0
    assert capsys.readouterr().out == "", "an ordinary success grew a screen"


def test_whitespace_is_not_a_message(capsys):
    """`_cli` joins both pipes, so a trailing newline is the common case."""
    code = IdeOptionsModal._after_command("plan", True, "\n  \n")

    assert code == 0
    assert capsys.readouterr().out == ""


def test_a_failing_row_still_bails_with_its_detail(capsys):
    code = IdeOptionsModal._after_command("repair", False, "it went wrong")

    out = capsys.readouterr().out
    assert code == 1
    assert "Could not run session action 'repair'" in out
    assert "it went wrong" in out


def test_a_failing_row_with_no_output_still_says_something(capsys):
    code = IdeOptionsModal._after_command("repair", False, "")

    out = capsys.readouterr().out
    assert code == 1
    assert "command failed without output" in out


def test_the_notice_names_what_happened_rather_than_what_did_not(capsys):
    """`_bail` says "Cannot open"; this is its sibling, not a copy of it."""
    IdeNewModal._notice("something happened")

    out = capsys.readouterr().out
    assert "Done" in out
    assert "something happened" in out


def test_the_cli_really_prints_that_sentence_without_quiet(tmp_path, capsys, monkeypatch):
    """The other end of the row's argv, so the two halves cannot drift apart.

    `chat` is in `QUIET_SUCCESS_COMMANDS`: without `--quiet` the CLI prints the
    result's `say` and nothing else. If that list ever stops holding `chat`,
    this row would start printing the whole JSON payload into the notice, and
    this is the test that says so.
    """
    import os
    import subprocess

    from hive_ide import __version__, cli
    from hive_ide.drivers import bundled_drivers
    from hive_ide.frame import Frame
    from hive_ide.store import StateStore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["claude"]
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source={
            "kind": "stable",
            "interpreter": os.sys.executable,
            "version": __version__,
        },
        driver=driver.resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="7b4fe520-notice",
        ),
    )

    class _Reply:
        def __init__(self, stdout: str = ""):
            self.stdout = stdout
            self.returncode = 0
            self.stderr = ""

    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%4"})
    # Unknown, not False. An idle agent pane the caller is provably standing
    # outside of is WOKEN by this row, and a woken pane has no such sentence to
    # print; the sentence belongs to the pane a focus-only caller may not kill,
    # which is the one whose verdict never settled.
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: None)
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda self, args, **kw: _Reply("bash" if "#{pane_current_command}" in args else ""),
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""),
    )

    code = cli.main(
        [
            "--state-home",
            str(tmp_path / "state"),
            "--workspace-key",
            str(workspace),
            "chat",
            f"--session-id={record['id']}",
            "--focus-only",
        ]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert out.strip() == IDLE_PANE_SAY, out
    assert "{" not in out, "the payload leaked into the modal's notice"
