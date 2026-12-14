"""An unobservable window is not an empty one.

`role_panes` answers in three states by contract - roles, `{}` for absent,
`None` for "could not look" - and its callers are written against all three:
`current_plan` refuses with a different sentence for each, `current_chat`'s
focus-only path reports `panes_unknown`, and `repair` declines to rebuild a
window it could not see. The `None` was partly unreachable: when the fast
`list-panes -s` failed, the fallback asked `windows()`, which collapses its own
failure into `{}` - so two failed listings reported a window that was fine as a
window with nothing in it.

Its docstring named this as accepted debt and set the terms for reopening it:
an incident, not a hunch, and narrowly where it bites. This is that reopening,
at the one call site, with `windows()` left exactly as every other caller reads
it.

Both tmux failures here are real: tmux exits non-zero when it cannot reach the
server and when it cannot find the session, and this file produces each one
rather than asserting a return code into the method. Neither is the unknown,
which is the correction this file carries - the plan task assumed they were. A
frame that is not there is genuinely ABSENT, and that answer is load-bearing:
a persisted plan lease outlives the tmux server, and `PaneLeases.restore()`
reaches its reconstruction path only through `{}` (answering unknown raises
`pane_unobservable`, 503, even under `force`, and the session can never be
repaired). So `has-session` settles which failure happened, and the unknown is
narrowed to what it always meant: a frame that IS there and could not be read.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from hive_ide import __version__
from hive_ide.drivers import bundled_drivers
from hive_ide.errors import CommandOutcome
from hive_ide.frame import Frame
from hive_ide.store import StateStore

pytestmark = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is unavailable"
)


def _source() -> dict:
    return {"kind": "stable", "interpreter": os.sys.executable, "version": __version__}


@pytest.fixture
def frame(tmp_path):
    """A frame whose socket NO server has been started on."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    socket = f"hive-ide-unknown-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    made = Frame(StateStore(tmp_path / "state", workspace), socket=socket)
    try:
        yield made
    finally:
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"], capture_output=True, text=True
        )


def _tmux(frame, *args) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["tmux", "-L", frame.socket, *args], capture_output=True, text=True
    )


def _refuse_listings(monkeypatch) -> None:
    """Both listings refuse; everything else still reaches the real server.

    `has-session` in particular, which is what decides absence from unknown.
    """
    real = Frame.tmux

    def refusing(self, args, **kwargs):
        if args[:1] in (["list-panes"], ["list-windows"]):
            return subprocess.CompletedProcess(
                args, 1, "", "server exited unexpectedly"
            )
        return real(self, args, **kwargs)

    monkeypatch.setattr(Frame, "tmux", refusing)


def _session(store, name="PANES"):
    driver = bundled_drivers()["claude"]
    return store.create_session(
        name=name,
        working_dir=store.workspace_key,
        source=_source(),
        driver=driver.resolve(
            name=name,
            working_dir=str(store.workspace_key),
            conversation_reference="7b4fe520-panes",
        ),
    )


def _tagged_window(frame, session_id: str, roles: tuple[str, ...]) -> dict[str, str]:
    _tmux(frame, "-f", "/dev/null", "new-session", "-d", "-s", frame.target, "sh")
    window = _tmux(
        frame, "display-message", "-p", "-t", frame.target, "#{window_id}"
    ).stdout.strip()
    _tmux(frame, "set-option", "-w", "-t", window, "@hive_ide_session_id", session_id)
    first = _tmux(frame, "list-panes", "-t", window, "-F", "#{pane_id}").stdout.split()[0]
    made: dict[str, str] = {}
    for index, role in enumerate(roles):
        pane = (
            first
            if index == 0
            else _tmux(
                frame, "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", window, "sh"
            ).stdout.strip()
        )
        _tmux(frame, "set-option", "-p", "-t", pane, "@hive_ide_pane", role)
        made[role] = pane
    return made


# -- the two real failures, which are both absence ------------------------


def test_a_socket_with_no_server_is_absence(frame):
    """Failure one: tmux cannot reach the server at all.

    Absent, not unknown, and deliberately so - this is the stopped-server case
    a persisted lease is restored through.
    """
    probe = _tmux(frame, "list-windows", "-t", frame.target)
    assert probe.returncode != 0, "a server exists; this test proves nothing"
    assert "error connecting" in probe.stderr.lower(), probe.stderr

    assert frame.role_panes("s1") == {}


def test_a_server_without_this_frames_session_is_absence(frame):
    """Failure two: the server answers, and cannot find the session."""
    _tmux(frame, "-f", "/dev/null", "new-session", "-d", "-s", "a-decoy", "sh")
    probe = _tmux(frame, "list-windows", "-t", frame.target)
    assert probe.returncode != 0
    assert "can't find session" in probe.stderr.lower(), probe.stderr

    assert frame.exists() is False
    assert frame.role_panes("s1") == {}


# -- and the unknown: a frame that IS there, that nobody could read --------


def test_a_live_frame_whose_listings_both_fail_is_unknown(frame, monkeypatch):
    """The hole itself.

    `list-panes -s` fails, so the fallback asks `windows()` - which collapses
    its own failure into `{}`, and a live window nobody could read was reported
    as a window with nothing in it. The refusals and the rebuild all read that
    as absence.

    The listings are refused rather than tmux-generated: a responsive server
    that will not answer two listings is a transient the test cannot conjure.
    Everything the DECISION rests on is real - `has-session` is answered by the
    live server, and the window underneath really exists.
    """
    _tagged_window(frame, "s1", ("agent", "plan"))
    assert frame.exists() is True
    _refuse_listings(monkeypatch)

    assert frame.role_panes("s1") is None


def test_a_session_the_fallback_could_look_up_and_not_find_is_absence(
    frame, monkeypatch
):
    """The fallback's own absence: `list-windows` worked and named no window.

    Only the fast listing failed here, so the evidence of absence is real - a
    successful `list-windows` that does not carry this session. That stays `{}`,
    and must: it is what licenses a rebuild for a session whose window is gone
    from a frame that is otherwise healthy.
    """
    _tagged_window(frame, "s1", ("agent",))
    real = Frame.tmux

    def refuse_pane_listings(self, args, **kwargs):
        if args[:1] == ["list-panes"]:
            return subprocess.CompletedProcess(args, 1, "", "server exited unexpectedly")
        return real(self, args, **kwargs)

    monkeypatch.setattr(Frame, "tmux", refuse_pane_listings)

    assert frame.role_panes("nosuch") == {}
    # The same failure, for a session the listing DOES name, is unknown: the
    # per-window pane listing is the one that could not be read.
    assert frame.role_panes("s1") is None


def test_a_window_tmux_can_see_is_still_absence(frame):
    """The answer that must NOT become unknown: a listing that worked."""
    made = _tagged_window(frame, "s1", ("agent",))

    assert frame.role_panes("nosuch") == {}
    assert frame.role_panes("s1") == made


def test_windows_keeps_the_collapsed_answer_every_other_caller_reads(frame):
    """The fix is narrow on purpose: one call site, not a fleet-wide rebuild."""
    assert frame.windows() == {}
    assert frame._windows_observed() is None

    _tagged_window(frame, "s1", ("agent",))

    assert set(frame.windows()) == {"s1"}
    assert frame._windows_observed() == frame.windows()


# -- the callers that refuse on the answer ---------------------------------


def test_focus_only_chat_reports_unknown_panes_not_a_missing_pane(
    frame, monkeypatch
):
    """`current_chat(launch=False)` separates the two in its own payload."""
    record = _session(frame.store)
    _tagged_window(frame, record["id"], ("plan",))
    _refuse_listings(monkeypatch)

    with pytest.raises(CommandOutcome) as raised:
        frame.current_chat(record, launch=False)

    payload = raised.value.payload
    assert payload["reason"] == "panes_unknown"
    assert payload["panes_unknown"] is True
    assert "could not be read" in payload["message"]


def test_focus_only_chat_still_says_no_agent_pane_when_it_could_look(frame):
    """The same refusal, the other reason, from a window tmux really listed."""
    record = _session(frame.store)
    _tagged_window(frame, record["id"], ("plan",))

    with pytest.raises(CommandOutcome) as raised:
        frame.current_chat(record, launch=False)

    payload = raised.value.payload
    assert payload["reason"] == "no_agent_pane"
    assert payload["panes_unknown"] is False


def test_the_plan_refusal_says_unknown_rather_than_absent(frame, monkeypatch):
    """`current_plan`'s `elif roles is None` branch, reached for real.

    The caller here is a job on this frame's server claiming no pane of it - a
    popup, a hook - which is the shape that must never be handed a blocking
    editor. Its identity comes from the environment, as it does in production;
    the unobservable window underneath it is the real failure.
    """
    plan = Path(str(frame.store.workspace_key)) / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")
    record = _session(frame.store)
    record["plan"] = {"path": str(plan), "active_task": None}
    frame.store.write("sessions", record["id"], record)
    _tagged_window(frame, record["id"], ("plan",))
    _refuse_listings(monkeypatch)
    monkeypatch.setenv("TMUX", f"{frame.socket_path()},1,0")
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", frame.socket)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    assert frame.caller_server() is True
    assert frame.caller_pane() is None

    with pytest.raises(CommandOutcome) as raised:
        frame.current_plan(record)

    message = raised.value.payload["message"]
    assert "could not be read" in message, message
    assert "no plan pane" not in message, "unknown was reported as absence"
