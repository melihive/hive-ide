"""A refused plan-pane refresh must not be reported as success (Phase 105).

Two reports of the same shape. `cmd_plan_set` dropped `refresh_plan_pane`'s
result, so a link whose pane still shows the old plan came back as a plain
success. And `current_plan` steers an open viewer with `set readonly true` and
returns the new path with a say that claims it is shown - but no micro command
can change which file is open, so after a relink the pane keeps the old plan.
"""

import contextlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from hive_ide.frame import Frame


class _Viewer(Frame):
    """A frame whose pane holds an editor with a scripted argv."""

    def __init__(
        self,
        argv,
        *,
        editor=("micro", "-readonly", "true"),
        pid=42,
        tree=(42,),
        names=None,
        cwd=None,
    ):
        self._argv, self._editor, self._pid = argv, list(editor), pid
        self._tree, self._names, self._cwd = list(tree), names, cwd

    def _editor_argv(self):
        return self._editor

    def pane_pid(self, pane_id):
        return self._pid

    def _process_tree(self, pid):
        return self._tree

    def _process_command_name(self, pid):
        return self._names.get(pid, "micro") if self._names else "micro"

    def _process_argv(self, pid):
        return self._argv

    def _process_cwd(self, pid):
        return self._cwd


def test_a_viewer_started_on_the_linked_plan_is_reported_as_such():
    frame = _Viewer(["micro", "-readonly", "true", "/plans/a.md"])

    assert frame._plan_viewer_launched_on("%1", Path("/plans/a.md")) is True


def test_a_viewer_started_on_another_file_is_reported_as_such():
    """The relink symptom: the pane is on the old plan and nothing said so."""
    frame = _Viewer(["micro", "-readonly", "true", "/plans/old.md"])

    assert frame._plan_viewer_launched_on("%1", Path("/plans/new.md")) is False


def test_an_unreadable_argv_is_unknown_not_a_mismatch():
    frame = _Viewer(None)

    assert frame._plan_viewer_launched_on("%1", Path("/plans/a.md")) is None


def test_a_pane_with_no_editor_in_its_tree_is_unknown():
    frame = _Viewer(["micro", "/plans/a.md"], names={42: "bash"})

    assert frame._plan_viewer_launched_on("%1", Path("/plans/a.md")) is None


def test_a_pane_whose_pid_will_not_resolve_is_unknown():
    frame = _Viewer(["micro", "/plans/a.md"], pid=None)

    assert frame._plan_viewer_launched_on("%1", Path("/plans/a.md")) is None


def test_a_frame_with_no_editor_configured_is_unknown():
    frame = _Viewer(["micro", "/plans/a.md"], editor=())

    assert frame._plan_viewer_launched_on("%1", Path("/plans/a.md")) is None


def test_the_path_is_matched_through_a_symlink(tmp_path):
    """Every plan under the drive is reached through one, and the argv carries
    whatever spelling the launch used."""
    real = tmp_path / "real.md"
    real.write_text("# plan\n")
    link = tmp_path / "link.md"
    link.symlink_to(real)
    frame = _Viewer(["micro", str(real)])

    assert frame._plan_viewer_launched_on("%1", link) is True


def test_a_flag_answers_no_because_it_names_another_file():
    """`-readonly true` and `+12` are arguments too, and they are answered on
    their merits rather than filtered out by their shape - a guard on the shape
    could only ever turn a correct match into a miss."""
    assert Frame._same_file("-readonly", Path("/plans/a.md")) is False
    assert Frame._same_file("+12", Path("/plans/a.md")) is False
    assert Frame._same_file("", Path("/plans/a.md")) is False


def test_two_editors_in_the_pane_are_unknown_not_a_guess():
    """A suspended viewer and a foreground one can sit in the same pane on
    different files, and this traversal cannot tell which is in front (review)."""
    frame = _Viewer(["micro", "/plans/a.md"], tree=(42, 43))

    assert frame._plan_viewer_launched_on("%1", Path("/plans/a.md")) is None


def test_a_relative_operand_is_resolved_in_the_viewers_directory(tmp_path):
    """`hive-ide plan` can be run from anywhere; resolving the operand against
    the caller's cwd reported both wrong matches and wrong mismatches."""
    plan = tmp_path / "plan.md"
    plan.write_text("# plan\n")
    frame = _Viewer(["micro", "plan.md"], cwd=tmp_path)

    assert frame._plan_viewer_launched_on("%1", plan) is True


def test_a_relative_operand_without_a_directory_is_not_claimed(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("# plan\n")
    frame = _Viewer(["micro", "plan.md"], cwd=None)

    assert frame._plan_viewer_launched_on("%1", plan) is False


def test_an_option_value_is_not_read_as_the_file():
    """Only the last operand is considered, where `_plan_command` puts the file:
    `-readonly true` has a value that is a perfectly good relative filename."""
    frame = _Viewer(["micro", "-readonly", "true"], cwd=Path("/plans"))

    assert frame._plan_viewer_launched_on("%1", Path("/plans/true")) is True
    assert frame._plan_viewer_launched_on("%1", Path("/plans/a.md")) is False


def test_a_symlink_loop_does_not_abort_the_command(tmp_path, monkeypatch):
    """On Python 3.10-3.12 `Path.resolve` raises RuntimeError, not OSError, for a
    symlink loop - and this is a report, so it must not take a whole `plan`
    command down with it for a plan that is perfectly fine.

    The exception is raised directly rather than through a real loop, because
    the interpreter this suite runs on resolves one without complaint while the
    package supports >= 3.10. A real loop is checked too, for whatever the
    running interpreter does with it.
    """
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    assert Frame._same_file(str(loop), tmp_path / "plan.md") is False

    def explode(self, *args, **kwargs):
        raise RuntimeError("Symlink loop from ...")

    monkeypatch.setattr(Path, "resolve", explode)
    assert Frame._same_file("/plans/a.md", Path("/plans/b.md")) is False


def test_the_say_leads_with_the_mismatch():
    said = Frame._plan_steer_say(
        Path("/plans/new.md"), stale=False, launched_on=False
    )

    assert "not started on /plans/new.md" in said
    assert "--force" in said
    assert "Steered" not in said


def test_the_say_does_not_claim_a_file_it_could_not_read():
    """The say is the only field the ordinary CLI prints, so `None` cannot be
    reported with the wording used for a verified file - which is every steer on
    macOS, where there is no `/proc` to read the argv from (review)."""
    said = Frame._plan_steer_say(Path("/plans/a.md"), stale=False, launched_on=None)

    assert "Could not read which file" in said
    assert "--force" in said


def test_the_say_names_the_launch_not_the_screen():
    """An editor can open a second file without its argv changing, so `True`
    means "started on this plan" and the wording claims only that (review)."""
    said = Frame._plan_steer_say(Path("/plans/a.md"), stale=False, launched_on=True)

    assert said == (
        "Steered the plan pane's open viewer, started on /plans/a.md (readonly)."
    )


def test_a_refused_refresh_is_carried_into_the_result(tmp_path, monkeypatch):
    """`plan-set` reported a link whose pane was never refreshed as success."""
    from hive_ide import cli

    record = {"id": "s1", "plan": {"path": "old.md", "active_task": None}}
    written = {}

    class _Store:
        home = tmp_path

        def write(self, kind, key, value):
            written[key] = value

    monkeypatch.setattr(cli, "_context", lambda args: (_Store(), {}))
    monkeypatch.setattr(cli, "_session", lambda store, sid, name: record)
    monkeypatch.setattr(cli, "_socket", lambda store, socket: "probe")
    monkeypatch.setattr(cli, "_config_file", lambda args: None)
    monkeypatch.setattr(Frame, "resolve_plan_path", staticmethod(lambda p, r: Path(p)))
    monkeypatch.setattr(
        Frame, "__init__", lambda self, store, **kw: setattr(self, "store", store)
    )
    monkeypatch.setattr("hive_ide.cli.PaneLeases.check", lambda self, sid, force=False: None)
    monkeypatch.setattr(Frame, "refresh_plan_pane", lambda self, rec, force=False: False)

    import argparse

    args = argparse.Namespace(
        session_id="s1", path="new.md", active_task=None, clear=False,
        tmux_socket=None, force=False, defer_pane=False, config=None,
    )
    result = cli.cmd_plan_set(args)

    assert result["pane_refresh_refused"] is True
    assert result["plan"]["path"] == "new.md"
    assert written["s1"]["plan"]["path"] == "new.md"


def test_a_refresh_that_happened_says_nothing_extra(tmp_path, monkeypatch):
    from hive_ide import cli

    record = {"id": "s1", "plan": {"path": "old.md", "active_task": None}}

    class _Store:
        home = tmp_path

        def write(self, kind, key, value):
            pass

    monkeypatch.setattr(cli, "_context", lambda args: (_Store(), {}))
    monkeypatch.setattr(cli, "_session", lambda store, sid, name: record)
    monkeypatch.setattr(cli, "_socket", lambda store, socket: "probe")
    monkeypatch.setattr(cli, "_config_file", lambda args: None)
    monkeypatch.setattr(Frame, "resolve_plan_path", staticmethod(lambda p, r: Path(p)))
    monkeypatch.setattr(
        Frame, "__init__", lambda self, store, **kw: setattr(self, "store", store)
    )
    monkeypatch.setattr("hive_ide.cli.PaneLeases.check", lambda self, sid, force=False: None)
    monkeypatch.setattr(Frame, "refresh_plan_pane", lambda self, rec, force=False: True)

    import argparse

    args = argparse.Namespace(
        session_id="s1", path="new.md", active_task=None, clear=False,
        tmux_socket=None, force=False, defer_pane=False, config=None,
    )

    assert "pane_refresh_refused" not in cli.cmd_plan_set(args)


# -- finding 5: the blocking editor a caller cannot survive ----------------------


class _Store:
    """`current_plan` takes the workspace mutation lock; nothing here needs more."""

    @contextlib.contextmanager
    def mutation_lock(self):
        yield


class _Fallback(Frame):
    """A frame with no plan pane, so `current_plan` reaches its last resort."""

    def __init__(self, tmp_path, *, terminal):
        self.store = _Store()
        self._plan = tmp_path / "plan.md"
        self._plan.write_text("# plan\n")
        self._terminal = terminal

    def plan_path(self, record):
        return self._plan

    def role_panes(self, session_id):
        return {}

    def caller_server(self):
        return False

    def caller_pane(self):
        return None

    def _editor_argv(self):
        return ["micro"]

    def _caller_has_a_terminal(self):
        return self._terminal


def _no_lease(monkeypatch):
    monkeypatch.setattr("hive_ide.pane_lease.LeaseStore.live", lambda self, sid: None)
    monkeypatch.setattr("hive_ide.pane_lease.PaneLeases.check", lambda *a, **k: None)


def test_a_caller_without_a_terminal_is_not_handed_a_blocking_editor(
    tmp_path, monkeypatch
):
    """The reported hang. An agent runs its commands on pipes, so the editor
    started here never draws, never gets a keystroke and never exits."""
    from hive_ide.frame import CommandOutcome

    _no_lease(monkeypatch)
    monkeypatch.setattr(
        "hive_ide.frame.subprocess.run",
        lambda *a, **k: pytest.fail("a blocking editor was started"),
    )
    frame = _Fallback(tmp_path, terminal=False)

    with pytest.raises(CommandOutcome) as refusal:
        frame.current_plan({"id": "s1"})

    payload = refusal.value.payload
    assert payload["reason"] == "editor_refused"
    assert payload["refused_by"] == "no_terminal"
    assert payload["ok"] is False
    assert "no terminal for" in payload["message"]


def test_a_caller_can_refuse_the_editor_even_with_a_terminal(tmp_path, monkeypatch):
    """What the report asked for: a caller that must not be blocked says so."""
    from hive_ide.frame import CommandOutcome

    _no_lease(monkeypatch)
    monkeypatch.setattr(
        "hive_ide.frame.subprocess.run",
        lambda *a, **k: pytest.fail("a blocking editor was started"),
    )
    frame = _Fallback(tmp_path, terminal=True)

    with pytest.raises(CommandOutcome) as refusal:
        frame.current_plan({"id": "s1"}, editor=False)

    payload = refusal.value.payload
    assert payload["refused_by"] == "caller"
    assert "the caller refused" in payload["message"]


def test_a_caller_with_a_terminal_still_gets_its_editor(tmp_path, monkeypatch):
    """The refusal must not take the editor from a person who asked for it."""
    _no_lease(monkeypatch)
    started = []
    monkeypatch.setattr(
        "hive_ide.frame.subprocess.run",
        lambda argv, *a, **k: started.append(list(argv))
        or SimpleNamespace(returncode=0),
    )
    frame = _Fallback(tmp_path, terminal=True)

    assert frame.current_plan({"id": "s1"})["opened"] == "terminal"
    assert started == [["micro", str(frame._plan)]]


@pytest.mark.parametrize(
    "stdin, stdout, expected",
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (None, True, False),
    ],
    ids=["both", "no stdout", "no stdin", "stdin absent"],
)
def test_a_terminal_means_both_ends(monkeypatch, stdin, stdout, expected):
    """A full-screen editor reads keystrokes AND draws, so one end is not enough.

    An absent stream is not a terminal either - an agent harness can hand a
    command a closed stdin.
    """
    monkeypatch.setattr(
        "hive_ide.frame.sys",
        SimpleNamespace(
            stdin=None if stdin is None else SimpleNamespace(isatty=lambda: stdin),
            stdout=SimpleNamespace(isatty=lambda: stdout),
        ),
    )

    assert Frame._caller_has_a_terminal() is expected


def test_a_stream_that_will_not_answer_is_not_a_terminal(monkeypatch):
    """`isatty` raises on a closed file, and this question cannot be the thing
    that takes a command down."""

    def explode():
        raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(
        "hive_ide.frame.sys",
        SimpleNamespace(
            stdin=SimpleNamespace(isatty=explode),
            stdout=SimpleNamespace(isatty=lambda: True),
        ),
    )

    assert Frame._caller_has_a_terminal() is False
