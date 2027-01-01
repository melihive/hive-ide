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
        # Both scopes: tmux overlays the session environment on the global one
        # when it builds a job's environment, so clearing one is clearing half.
        assert [
            "set-environment", "-t", frame.target, "-u", name
        ] in asked, name


# -- the end-to-end, against a real second server ----------------------------------


def _job_reader(probe, frame):
    """Run `printenv TMUX_PANE` as a tmux JOB and read back what it saw."""
    counter = iter(range(100))

    def read() -> str | None:
        name = f"job{next(counter)}"
        frame.tmux(["run-shell", f"printenv TMUX_PANE > {probe}/{name}; true"])
        _wait_for(
            lambda: (probe / name).exists(), what=f"the job {name} to answer"
        )
        return (probe / name).read_text(encoding="utf-8").strip() or None

    return read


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
        #    ONE NAME, never the whole environment: these servers inherit the
        #    test runner's own, and a failure message that dumps it would put
        #    whatever tokens CI holds into the log (Codex review, 2026-12-09).
        carried = frame.tmux(
            ["show-environment", "-g", "TMUX_PANE"]
        ).stdout.strip()
        assert carried.startswith("TMUX_PANE=%"), (
            "the inner server did not inherit a pane id, so this test is no "
            f"longer reproducing the reported frame: {carried!r}"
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
            # The reported defect, at the layer this test is about: the job
            # claims to BE a real pane of this server. If that stops
            # reproducing, the assertion after the clearing proves nothing.
            assert frame.caller_pane() == pane
            assert frame.caller_server() is True
            # It no longer SURVIVES as a verdict, which is the second layer:
            # `pane_is_caller` corroborates a claimed pane against the kernel,
            # and this process is in no pane of this server. False (the
            # terminal it is attached to is some other one) and None (no
            # terminal anywhere in its ancestry, as under an agent harness)
            # are both refusals; neither is the True that stopped the repair.
            assert frame.caller_in_pane(pane) is not True
            assert frame.pane_is_caller(pane) is not True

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


def _plan_frame(
    tmp_path, monkeypatch, *, verdict, has_micro=False, server=True,
    caller_pane=None,
):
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
    # A job on the frame claims no pane of it; that is what makes its terminal
    # somebody else's. A caller WITH a pane owns its terminal and keeps the
    # editor, which is the regression the review caught in the first version.
    monkeypatch.setattr(Frame, "caller_pane", lambda self: caller_pane)
    monkeypatch.setattr(Frame, "_editor_argv", lambda self: ["micro"])
    # These callers own a terminal - that is the whole point of the ones below
    # that keep the editor. pytest captures both streams, so it has to be said
    # here, or the no-terminal refusal answers before the caller's identity is
    # ever reached.
    monkeypatch.setattr(Frame, "_caller_has_a_terminal", staticmethod(lambda: True))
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



#: tmux's own answers, measured on 3.8 (`temp/scripts/probe-show-env-cases.sh`).
ABSENT = object()      # "unknown variable: NAME" — never set, or cleared with -u
GONE = object()        # no server, or no such session
UNREADABLE = object()  # anything else: the frame would not answer


def _env_frame(tmp_path, monkeypatch, *, server=None, session=None):
    """A frame whose `show-environment` answers per NAME and per scope.

    Per name because that is what the code asks now: reading the whole
    environment and splitting it on newlines cannot tell a variable from the
    second line of another variable's value.
    """
    scopes = {"server": server or {}, "session": session or {}}

    def fake(self, args, **kw):
        assert args[0] == "show-environment", args
        scope = scopes["session" if args[1] == "-t" else "server"]
        name = args[-1]
        answer = scope.get(name, ABSENT)
        if answer is ABSENT:
            return SimpleNamespace(
                returncode=1, stdout="", stderr=f"unknown variable: {name}"
            )
        if answer is GONE:
            return SimpleNamespace(
                returncode=1, stdout="",
                stderr="error connecting to /tmp/tmux-1000/gone (No such file)",
            )
        if answer is UNREADABLE:
            return SimpleNamespace(
                returncode=1, stdout="", stderr="permission denied"
            )
        return SimpleNamespace(returncode=0, stdout=f"{name}={answer}\n", stderr="")

    monkeypatch.setattr(Frame, "tmux", fake)
    return _frame(tmp_path)


CLEAN = {"findings": [], "unreadable": []}


def test_an_inherited_pane_id_is_a_finding(tmp_path, monkeypatch):
    frame = _env_frame(tmp_path, monkeypatch, server={"TMUX_PANE": "%5"})

    report = frame.foreign_frame_environment()

    assert report is not None
    assert len(report["findings"]) == 1
    assert "%5" in report["findings"][0]
    assert "server" in report["findings"][0]
    assert report["unreadable"] == []


def test_a_pane_id_in_the_SESSION_environment_is_a_finding_too(tmp_path, monkeypatch):
    """The scope a global-only clear and a global-only check both miss.

    Measured: with only the session value set, a `run-shell` still read it while
    `show-environment -g` answered `unknown variable` — so checking one scope
    would call the frame clean while every popup on it still claimed a pane.
    """
    frame = _env_frame(tmp_path, monkeypatch, session={"TMUX_PANE": "%77"})

    report = frame.foreign_frame_environment()

    assert report is not None
    assert len(report["findings"]) == 1
    assert "%77" in report["findings"][0]
    assert "session" in report["findings"][0]


def test_a_value_carrying_a_newline_accuses_nobody(tmp_path, monkeypatch):
    """tmux prints values verbatim, so a value can contain a whole fake line.

    Reading the environment in bulk reported an inherited pane for this input.
    Asking for one name at a time removes the parsing that made it possible.
    """
    frame = _env_frame(
        tmp_path, monkeypatch, server={"EDITOR": "micro\nTMUX_PANE=%5"}
    )

    assert frame.foreign_frame_environment() == CLEAN


def test_a_cleared_variable_is_not_a_finding(tmp_path, monkeypatch):
    """`-u` and "never set" both answer `unknown variable`: the fixed state."""
    frame = _env_frame(tmp_path, monkeypatch)

    assert frame.foreign_frame_environment() == CLEAN


def test_an_empty_value_is_not_an_inherited_pane(tmp_path, monkeypatch):
    """`TMUX_PANE=` names no pane, so it is not evidence of one."""
    frame = _env_frame(tmp_path, monkeypatch, server={"TMUX_PANE": ""})

    assert frame.foreign_frame_environment() == CLEAN


def test_a_tmux_naming_another_server_is_a_finding(tmp_path, monkeypatch):
    frame = _env_frame(
        tmp_path, monkeypatch, server={"TMUX": "/tmp/tmux-1000/somewhere-else,1,0"}
    )

    report = frame.foreign_frame_environment()

    assert report is not None
    assert len(report["findings"]) == 1
    assert "somewhere-else" in report["findings"][0]


def test_a_tmux_naming_this_server_is_fine(tmp_path, monkeypatch):
    frame = _frame(tmp_path)
    own = f"{frame.socket_path()},1,0"
    frame = _env_frame(tmp_path, monkeypatch, server={"TMUX": own})
    monkeypatch.setattr(Frame, "socket_path", lambda self: own.split(",")[0])

    assert frame.foreign_frame_environment() == CLEAN


def test_an_unreadable_tmux_dents_coverage_instead_of_accusing(tmp_path, monkeypatch):
    """A malformed value is not evidence of another server — three states, not two."""
    frame = _env_frame(tmp_path, monkeypatch, server={"TMUX": "nonsense"})

    report = frame.foreign_frame_environment()

    assert report is not None
    assert report["findings"] == []
    assert len(report["unreadable"]) == 1


def test_a_frame_that_will_not_answer_is_not_a_clean_one(tmp_path, monkeypatch):
    """A RUNNING frame refusing the question: unknown, and unknown is not clean.

    `exists()` cannot stand in for this — it maps EVERY non-zero `has-session`
    to False, so a permission error there reads as "no frame" and the check
    would go quiet on exactly the server it could not inspect.
    """
    frame = _env_frame(tmp_path, monkeypatch, server={"TMUX_PANE": UNREADABLE})

    report = frame.foreign_frame_environment()

    assert report is not None
    assert report["findings"] == []
    assert report["unreadable"], "a frame that would not answer reported nothing"


def test_no_frame_at_all_is_absence_rather_than_a_skipped_check(tmp_path, monkeypatch):
    """The third state, and the one the existing verify suite caught me conflating.

    A workspace with no frame open has no server environment to carry. Reporting
    that as a check that could not run would put a permanent `incomplete` on
    every such workspace, and a field that is always set is a field nobody reads.
    """
    frame = _env_frame(tmp_path, monkeypatch, server={"TMUX_PANE": GONE})

    assert frame.foreign_frame_environment() == CLEAN


def test_a_missing_session_does_not_hide_the_server_scope(tmp_path, monkeypatch):
    """"No such session" is absence of one scope, not of the frame."""
    frame = _env_frame(
        tmp_path, monkeypatch,
        server={"TMUX_PANE": "%5"}, session={"TMUX_PANE": GONE},
    )

    report = frame.foreign_frame_environment()

    assert report is not None
    assert len(report["findings"]) == 1, report
    assert "%5" in report["findings"][0]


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


# -- the callers the refusal must NOT take the editor away from --------------------


def test_the_plan_panes_own_shell_still_opens_the_editor(tmp_path, monkeypatch):
    """Quitting the viewer leaves a shell in that pane BY DESIGN.

    `_plan_command` runs `<editor> <path>; exec "$SHELL"`, so a person who quits
    micro is left at a prompt in the plan pane, and `hive-ide plan` there has
    always reopened the file. That caller owns its terminal — it IS the pane —
    and the first version of this guard took that away (Codex review).
    """
    frame, plan = _plan_frame(
        tmp_path, monkeypatch, verdict=True, caller_pane="%5"
    )
    started: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, *a, **k: (
            started.append(list(argv)), SimpleNamespace(returncode=0)
        )[1],
    )

    frame.current_plan({"id": "s1"}, focus=True)

    assert started == [["micro", "+12", str(plan)]], started


def test_an_ordinary_outer_tmux_keeps_the_fallback(tmp_path, monkeypatch):
    """Someone in their OWN tmux, not a Hive frame: `$TMUX` without our marker.

    That reads as unknown rather than foreign, and refusing on unknown took the
    editor from a caller sitting in a terminal of its own (Codex review).
    """
    frame, plan = _plan_frame(tmp_path, monkeypatch, verdict=None, server=None)
    started: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, *a, **k: (
            started.append(list(argv)), SimpleNamespace(returncode=0)
        )[1],
    )

    frame.current_plan({"id": "s1"}, focus=True)

    assert started == [["micro", "+12", str(plan)]], started


def test_panes_that_could_not_be_read_are_not_called_absent(tmp_path, monkeypatch):
    """`role_panes` returns None for "could not look", which `or {}` flattened.

    The refusal may not tell the reader this session has no plan pane when all
    it established is that it could not see one.
    """
    frame, _plan = _plan_frame(tmp_path, monkeypatch, verdict=None)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: None)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: pytest.fail("the editor must not run")
    )

    with pytest.raises(CommandOutcome) as refusal:
        frame.current_plan({"id": "s1"}, focus=True)

    payload = refusal.value.payload
    assert payload["panes_unknown"] is True
    assert "could not be read" in payload["message"]
    assert "has no plan pane" not in payload["message"]


def test_building_a_frame_clears_what_its_server_was_born_with(tmp_path, monkeypatch):
    """`bind_keys` is not on every path that creates a server.

    `repair` reaches creation through `ensure` and `wake` through `build`, and
    neither binds on the way (Codex review). Creation is the one moment they all
    pass through, so the clearing has to happen there too.
    """
    frame = _frame(tmp_path)
    cleared: list[bool] = []
    monkeypatch.setattr(Frame, "exists", lambda self: False)
    monkeypatch.setattr(Frame, "_environment", lambda self, record, role: [])
    monkeypatch.setattr(Frame, "_sidebar_command", lambda self, record: ["sh"])
    monkeypatch.setattr(
        Frame, "_normalize_frame_environment", lambda self: cleared.append(True)
    )
    monkeypatch.setattr(
        Frame,
        "_finish_build",
        lambda self, record, target, working_dir, **kw: {"window": target},
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda self, args, **kw: SimpleNamespace(
            returncode=0, stdout="@1\n", stderr=""
        ),
    )
    monkeypatch.setattr(Frame, "safe_working_dir", lambda self, record: str(tmp_path))
    monkeypatch.setattr(
        Frame, "_refresh_source_if_needed", lambda self, *a, **k: None
    )

    frame.build({"id": "s1", "name": "S", "working_dir": str(tmp_path)})

    assert cleared, "a newly created server kept whatever terminal started it"


@requires_tmux
def test_a_session_scoped_pane_id_is_cleared_as_well(tmp_path):
    """The scope a global-only clear leaves behind, on a real server.

    Measured on tmux 3.8 (`temp/scripts/probe-show-env-cases.sh`): with only the
    SESSION value set, a job still reads it while `show-environment -g` answers
    `unknown variable`. So a global-only clear fixes nothing a popup can tell,
    and a global-only check calls the frame clean while it does (Codex review).
    """
    frame = _frame(tmp_path)
    probe = tmp_path / "probe"
    probe.mkdir()
    frame.tmux(
        ["-f", "/dev/null", "new-session", "-d", "-s", frame.target, "sleep 120"]
    )
    try:
        read = _job_reader(probe, frame)
        frame.tmux(["set-environment", "-t", frame.target, "TMUX_PANE", "%77"])

        assert read() == "%77", (
            "the session scope no longer reaches a job, so this test is not "
            "reproducing the mechanism it was written for"
        )
        # And the global scope is clean the whole time, which is what made this
        # survivable: the check would have reported nothing.
        assert frame._environment_value("TMUX_PANE")[0] == "absent"

        frame._normalize_frame_environment()

        assert read() is None, "a job still reads the session-scoped pane id"
        assert frame.foreign_frame_environment() == CLEAN
    finally:
        frame.tmux(["kill-server"])
