"""A frame launched inside another tmux inherits that server's pane identity.

Reported from a Mac on 2026-12-09: the options modal's "plan pane" row painted
the plan into the popup as a modal instead of reopening the pane. The frame had
been launched from inside a long-lived nursery session six weeks earlier, so its
tmux server carried `TMUX_PANE=%5` in its GLOBAL environment ever since.

Measured on tmux 3.8 (`temp/scripts/probe-popup-env.sh`), and the asymmetry is
the whole bug: tmux sets `TMUX` itself for every job it spawns, so a stale one
never reaches a popup — but it sets NO `TMUX_PANE`, so a `display-popup` and a
`run-shell` read the inherited one. `pane_is_caller` then compared that stale
`%5` against the window's plan pane, which on that frame really was `%5`, and
answered True: "you ARE that pane". Not unknown — a confident wrong answer, so
the steer branch (which wants `not True`) and the respawn branch (which wants a
settled `False`) both stood down, and `current_plan` fell through to a BLOCKING
terminal editor in whatever terminal the caller held. micro draws through
`/dev/tty` rather than stdout, so it rendered perfectly over the frame even
though the modal had captured both pipes.

Three things are pinned here: the inheritance is cleared from the server, the
pane-level `unset` is NOT where it is cleared (that list goes into every pane's
own command, and a pane is entitled to both variables), and an unsettled verdict
can no longer open an editor on top of somebody's screen.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from types import SimpleNamespace

import pytest

from hive_ide.errors import CommandOutcome
from hive_ide.frame import Frame
from hive_ide.store import StateStore

requires_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is unavailable"
)


def _frame(tmp_path, *, socket: str | None = None) -> Frame:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return Frame(
        StateStore(tmp_path / "state", workspace),
        socket=socket or f"hive-ide-inh-{os.getpid()}-{uuid.uuid4().hex[:6]}",
    )


# -- where the clearing belongs ----------------------------------------------------


def test_the_frame_clears_the_two_variables_it_can_inherit():
    assert "TMUX_PANE" in Frame.FRAME_ENV_UNSET
    assert "TMUX" in Frame.FRAME_ENV_UNSET


def test_the_pane_command_prefix_never_unsets_them():
    """The regression this separation exists to prevent.

    `INTERACTIVE_ENV_UNSET` is not a list of "variables to get rid of": every
    name in it is prefixed to each pane's own command as `unset ...`. A pane IS
    entitled to `TMUX` and `TMUX_PANE` — tmux sets them per pane and the tools
    inside read them — so clearing the frame's inheritance through that list
    would break every pane in order to fix a popup.
    """
    assert "TMUX" not in Frame.INTERACTIVE_ENV_UNSET
    assert "TMUX_PANE" not in Frame.INTERACTIVE_ENV_UNSET
    prefix = Frame._interactive_command("run me")
    assert "TMUX" not in prefix, prefix


def test_normalizing_asks_tmux_to_drop_each_of_them(tmp_path, monkeypatch):
    frame = _frame(tmp_path)
    asked: list[list[str]] = []
    monkeypatch.setattr(
        Frame, "tmux", lambda self, args, **kw: asked.append(list(args))
    )

    frame._normalize_frame_environment()

    for name in Frame.FRAME_ENV_UNSET:
        assert ["set-environment", "-g", "-u", name] in asked, name


# -- the end-to-end, against a real second server ----------------------------------


def _wait_for(predicate, *, what: str, seconds: float = 10.0) -> None:
    """Poll a CONDITION, never a clock reading, and always give up."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


@requires_tmux
def test_a_frame_started_inside_another_tmux_stops_lending_its_pane_id(tmp_path):
    """Two real servers, because the inheritance is something tmux does, not us.

    The inner server is started from inside a pane of the outer one, exactly as
    the reported frame was started from a nursery session — no environment is
    patched anywhere in this test.
    """
    outer = f"hive-ide-outer-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    frame = _frame(tmp_path)
    probe = tmp_path / "probe"
    probe.mkdir()

    def job(name: str) -> str:
        return f"printenv TMUX_PANE > {probe}/{name}; true"

    def seen(name: str) -> str | None:
        """What the job read, or None when it read nothing at all."""
        path = probe / name
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8").strip() or None

    inner = (
        f"tmux -L {frame.socket} -f /dev/null "
        f"new-session -d -s {frame.target} sleep 120; sleep 120"
    )
    subprocess.run(
        ["tmux", "-L", outer, "-f", "/dev/null", "new-session", "-d", inner],
        capture_output=True, text=True, check=True,
    )
    try:
        _wait_for(frame.exists, what="the inner server to start")

        # 1. The inheritance is real and it is in the GLOBAL environment.
        environment = frame.tmux(["show-environment", "-g"]).stdout
        assert "TMUX_PANE=%" in environment, (
            "the inner server did not inherit a pane id, so this test is no "
            f"longer reproducing the reported frame:\n{environment}"
        )

        # 2. A job on the inner server answers with the OUTER server's pane.
        frame.tmux(["run-shell", job("before")])
        _wait_for(lambda: seen("before") is not None, what="the first job")
        inherited = seen("before")
        assert inherited is not None and inherited.startswith("%")

        # 3. Clearing it is what `bind_keys` does on every frame it touches.
        frame._normalize_frame_environment()

        frame.tmux(["run-shell", job("after")])
        _wait_for(lambda: (probe / "after").exists(), what="the second job")
        assert seen("after") is None, (
            "a job still claims to be a pane of another server: "
            f"{seen('after')!r}"
        )

        # 4. And a real pane still gets its own, which is what makes the clearing
        #    safe: tmux sets `TMUX_PANE` per pane, only never for a job.
        frame.tmux(
            ["split-window", "-d", "-t", frame.target, f"{job('pane')}; sleep 30"]
        )
        _wait_for(lambda: seen("pane") is not None, what="the pane's own id")
        own = seen("pane")
        assert own is not None and own.startswith("%")
        assert own != inherited, (
            "the new pane reported the inherited id, so tmux is not setting its "
            "own and clearing the global one would leave panes blind"
        )
    finally:
        frame.tmux(["kill-server"])
        subprocess.run(
            ["tmux", "-L", outer, "kill-server"], capture_output=True, text=True
        )


@requires_tmux
def test_a_popup_on_a_cleared_frame_is_read_as_a_popup(tmp_path):
    """The verdict itself, end to end: the whole point of clearing the variable.

    `pane_is_caller` reads a caller with no pane on this server as "provably not
    that pane" — which is what licenses the respawn. While the stale id was
    there, that branch never ran: the caller claimed to BE a pane.
    """
    frame = _frame(tmp_path)
    frame.tmux(
        ["-f", "/dev/null", "new-session", "-d", "-s", frame.target, "sleep 120"]
    )
    try:
        pane = frame.tmux(
            ["list-panes", "-t", f"={frame.target}:", "-F", "#{pane_id}"]
        ).stdout.strip().splitlines()[0]
        frame.tmux(["set-environment", "-g", "TMUX_PANE", pane])

        # As the frame's own jobs see it: TMUX from tmux, TMUX_PANE inherited.
        inherited_env = {
            "TMUX": f"{frame.socket_path()},1,0",
            "TMUX_PANE": pane,
            "HIVE_IDE_TMUX_SOCKET": frame.socket,
        }
        with pytest.MonkeyPatch.context() as patch:
            for key, value in inherited_env.items():
                patch.setenv(key, value)
            assert frame.pane_is_caller(pane) is True, (
                "this is the reported defect; if it no longer reproduces, the "
                "test below is not proving anything"
            )

        frame._normalize_frame_environment()

        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("TMUX", f"{frame.socket_path()},1,0")
            patch.setenv("HIVE_IDE_TMUX_SOCKET", frame.socket)
            patch.delenv("TMUX_PANE", raising=False)
            assert frame.pane_is_caller(pane) is False, (
                "a caller with no pane on this server must be provably not this "
                "pane, or the respawn branch can never run"
            )
    finally:
        frame.tmux(["kill-server"])


# -- what `current_plan` does when the verdict is not settled ----------------------


def _plan_frame(tmp_path, monkeypatch, *, verdict, has_micro=False, server=True):
    """A frame whose session has a plan pane holding no viewer."""
    frame = _frame(tmp_path)
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")
    monkeypatch.setattr(Frame, "plan_path", lambda self, record: plan)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"plan": "%5"})
    monkeypatch.setattr(Frame, "ensure_key_bindings", lambda self: False)
    monkeypatch.setattr(Frame, "plan_focus_line", lambda self, path: 12)
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: verdict)
    monkeypatch.setattr(Frame, "_pane_has_micro", lambda self, pane: has_micro)
    monkeypatch.setattr(Frame, "caller_server", lambda self: server)
    monkeypatch.setattr(Frame, "_editor_argv", lambda self: ["micro"])
    monkeypatch.setattr("hive_ide.pane_lease.LeaseStore.live", lambda self, sid: None)
    monkeypatch.setattr("hive_ide.pane_lease.PaneLeases.check", lambda *a, **k: None)
    return frame, plan


@pytest.mark.parametrize("verdict", [True, None])
def test_an_unsettled_verdict_opens_no_editor_and_says_why(
    tmp_path, monkeypatch, verdict
):
    """True is the reported case, None the one the guards were written for.

    Neither may reach the terminal editor: inside the frame that editor lands on
    a terminal that belongs to someone — the popup the options modal is running
    in, a `run-shell`, another pane.
    """
    frame, plan = _plan_frame(tmp_path, monkeypatch, verdict=verdict)
    started: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, *a, **k: started.append(list(argv))
    )

    with pytest.raises(CommandOutcome) as refusal:
        frame.current_plan({"id": "s1"}, focus=True)

    assert started == [], f"an editor was launched anyway: {started}"
    payload = refusal.value.payload
    assert payload["reason"] == "pane_not_settled"
    assert payload["ok"] is False
    assert payload["pane"] == "%5"
    assert refusal.value.exit_code == 2
    # The reader has to be able to act on it, so both the pane and a remedy.
    assert "%5" in payload["message"]
    assert "repair" in payload["message"]
    assert str(plan) in payload["message"]


def test_a_caller_outside_the_frame_still_gets_its_terminal_editor(
    tmp_path, monkeypatch
):
    """The fallback is not removed, it is confined to the case it was written for.

    A plain CLI caller on no tmux server of ours has a terminal of its own, and
    opening the plan in it is the documented behaviour.
    """
    frame, plan = _plan_frame(tmp_path, monkeypatch, verdict=None, server=False)
    started: list[list[str]] = []

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, *a, **k: (
            started.append(list(argv)), SimpleNamespace(returncode=0)
        )[1],
    )

    frame.current_plan({"id": "s1"}, focus=True)

    # `+12` because micro takes a line argument and `focus` asked for one: the
    # unchanged fallback, launched whole rather than merely "something ran".
    assert started == [["micro", "+12", str(plan)]], started


def test_a_settled_verdict_still_respawns_the_pane(tmp_path, monkeypatch):
    """What the clearing restores, and the branch the stale id was standing on."""
    frame, _plan = _plan_frame(tmp_path, monkeypatch, verdict=False)
    calls: list[list[str]] = []

    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda self, args, **kw: (
            calls.append(list(args)), SimpleNamespace(returncode=0, stderr="")
        )[1],
    )
    monkeypatch.setattr(Frame, "safe_working_dir", lambda self, record: str(tmp_path))
    monkeypatch.setattr(Frame, "_environment", lambda self, record, role: [])
    monkeypatch.setattr(Frame, "_plan_command", lambda self, record, line=None: "true")
    monkeypatch.setattr(Frame, "_plan_title", lambda self, record: "Plan")
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: pytest.fail("the editor must not run")
    )

    result = frame.current_plan({"id": "s1"}, focus=True)

    assert result["action"] == "respawned"
    assert any(call[:1] == ["respawn-pane"] for call in calls), calls


# -- verify reports the condition --------------------------------------------------


def _environment_frame(tmp_path, monkeypatch, stdout, *, returncode=0, running=True):
    frame = _frame(tmp_path)
    result = SimpleNamespace(returncode=returncode, stdout=stdout)
    # `exists` is stubbed separately from the reply, because "no frame" and "the
    # frame would not answer" are different states and this check reports them
    # differently.
    monkeypatch.setattr(Frame, "exists", lambda self: running)
    monkeypatch.setattr(Frame, "tmux", lambda self, args, **kw: result)
    return frame


def test_an_inherited_pane_id_is_a_finding(tmp_path, monkeypatch):
    frame = _environment_frame(tmp_path, monkeypatch, "TMUX_PANE=%5\nEDITOR=micro\n")

    report = frame.foreign_frame_environment()

    assert report is not None
    assert len(report["findings"]) == 1
    assert "%5" in report["findings"][0]
    assert report["unreadable"] == []


def test_a_cleared_variable_is_not_a_finding(tmp_path, monkeypatch):
    """`show-environment` prints a removed name as `-NAME`, which is the fixed state."""
    frame = _environment_frame(tmp_path, monkeypatch, "-TMUX_PANE\n-TMUX\n")

    report = frame.foreign_frame_environment()

    assert report == {"findings": [], "unreadable": []}


def test_a_tmux_naming_another_server_is_a_finding(tmp_path, monkeypatch):
    frame = _environment_frame(
        tmp_path, monkeypatch, "TMUX=/tmp/tmux-1000/somewhere-else,1,0\n"
    )

    report = frame.foreign_frame_environment()

    assert report is not None
    assert len(report["findings"]) == 1
    assert "somewhere-else" in report["findings"][0]


def test_a_tmux_naming_this_server_is_fine(tmp_path, monkeypatch):
    frame = _frame(tmp_path)
    stdout = f"TMUX={frame.socket_path()},1,0\n"
    monkeypatch.setattr(Frame, "exists", lambda self: True)
    monkeypatch.setattr(
        Frame, "tmux", lambda self, args, **kw: SimpleNamespace(
            returncode=0, stdout=stdout
        )
    )

    assert frame.foreign_frame_environment() == {"findings": [], "unreadable": []}


def test_an_unreadable_tmux_dents_coverage_instead_of_accusing(tmp_path, monkeypatch):
    """A malformed value is not evidence of another server — three states, not two."""
    frame = _environment_frame(tmp_path, monkeypatch, "TMUX=nonsense\n")

    report = frame.foreign_frame_environment()

    assert report is not None
    assert report["findings"] == []
    assert len(report["unreadable"]) == 1


def test_an_environment_that_cannot_be_read_is_not_a_clean_one(tmp_path, monkeypatch):
    """A RUNNING frame that will not answer: unknown, and unknown is not clean."""
    frame = _environment_frame(tmp_path, monkeypatch, "", returncode=1)

    assert frame.foreign_frame_environment() is None


def test_no_frame_at_all_is_absence_rather_than_a_skipped_check(tmp_path, monkeypatch):
    """The third state, and the one the existing verify suite caught me conflating.

    A workspace with no frame open has no server environment to carry. Reporting
    that as a check that could not run would put a permanent `incomplete` on
    every such workspace, and a field that is always set is a field nobody reads.
    """
    frame = _environment_frame(tmp_path, monkeypatch, "", returncode=1, running=False)

    assert frame.foreign_frame_environment() == {"findings": [], "unreadable": []}


def test_verify_fails_on_the_finding_and_names_the_socket(tmp_path, monkeypatch):
    from hive_ide import cli

    monkeypatch.setattr(
        Frame,
        "foreign_frame_environment",
        lambda self: {"findings": ["TMUX_PANE=%5 is inherited"], "unreadable": []},
    )
    block = cli._verify_frame_environment(Frame.__new__(Frame))

    assert block["frame_env_findings"] == ["TMUX_PANE=%5 is inherited"]
    assert block["incomplete"] == []
    assert "frame_env_findings" in cli._VERIFY_OK_FINDINGS, (
        "a finding nothing weighs into `ok` is a finding verify reports green"
    )


def test_verify_reports_an_unreadable_environment_as_incomplete(tmp_path, monkeypatch):
    from hive_ide import cli

    monkeypatch.setattr(Frame, "foreign_frame_environment", lambda self: None)

    block = cli._verify_frame_environment(Frame.__new__(Frame))

    assert block["frame_env_findings"] == []
    assert len(block["incomplete"]) == 1
    assert "frame environment" in block["incomplete"][0]


def test_an_empty_value_is_not_an_inherited_pane(tmp_path, monkeypatch):
    """`TMUX_PANE=` names no pane, so it is not evidence of one.

    Found by mutation: dropping the emptiness guard left the `-NAME` test green,
    because that form carries no `=` at all and was caught by the other half.
    """
    frame = _environment_frame(tmp_path, monkeypatch, "TMUX_PANE=\nTMUX=\n")

    assert frame.foreign_frame_environment() == {"findings": [], "unreadable": []}


def test_a_session_with_no_plan_pane_refuses_inside_the_frame(tmp_path, monkeypatch):
    """The same editor, the same popup, one precondition different.

    Found by mutation: a guard that also required a plan pane left this case
    opening an editor into whatever terminal the caller held, which is the
    reported defect with the pane absent instead of unsettled.
    """
    frame, plan = _plan_frame(tmp_path, monkeypatch, verdict=None)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    started: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, *a, **k: started.append(list(argv))
    )

    with pytest.raises(CommandOutcome) as refusal:
        frame.current_plan({"id": "s1"}, focus=True)

    assert started == [], f"an editor was launched anyway: {started}"
    assert refusal.value.payload["reason"] == "no_plan_pane"
    assert refusal.value.payload["pane"] is None
    assert str(plan) in refusal.value.payload["message"]


def test_cmd_verify_actually_runs_the_frame_environment_check(tmp_path, monkeypatch):
    """The block has to be in the list `cmd_verify` merges, not merely exist.

    Found by mutation: every other test here calls `_verify_frame_environment`
    directly, so deleting its line from `cmd_verify` changed nothing they could
    see — which is the shape of a check that ships switched off.
    """
    from hive_ide import cli
    from hive_ide.holders import ConversationHolders

    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(cli, "_refresh_workspace_sources", lambda store: None)
    monkeypatch.setattr(Frame, "verify_user_config", lambda self: [])
    monkeypatch.setattr(Frame, "exists", lambda self: True)
    monkeypatch.setattr(Frame, "attached_clients", lambda self: [])
    monkeypatch.setattr(Frame, "unmanaged_sessions", lambda self: [])
    monkeypatch.setattr(Frame, "half_built_windows", lambda self: [])
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(cli.HookInstaller, "verify", lambda self: [])
    monkeypatch.setattr(
        Frame,
        "foreign_frame_environment",
        lambda self: {"findings": ["TMUX_PANE=%5 is inherited"], "unreadable": []},
    )

    import argparse

    result = cli.cmd_verify(
        argparse.Namespace(
            workspace_key=str(tmp_path / "workspace"),
            state_home=str(tmp_path / "state"),
            config=str(tmp_path / "config.json"),
            stable_python=None,
        )
    )

    assert result["frame_env_findings"] == ["TMUX_PANE=%5 is inherited"]
    assert result["ok"] is False, "verify stayed green with a foreign pane id"
