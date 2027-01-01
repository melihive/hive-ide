"""Repair must never kill the pane it runs in, and must repair no more than it has to.

Most tests here drive a real tmux server on an isolated `-L` socket (a server
name, not a path; the server's state and panes live under the test's tmp_path),
the way `test_tmux_integration.py` does. A few are plain unit tests of the
caller-identity verdicts, the repair log and a transport-level tmux stub. The
incident these pin: the Hive skill ran `repair` from inside the agent pane; a
plan pane whose cwd had been deleted made repair rebuild the whole window, which
killed the agent that invoked it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from hive_ide import __version__
from hive_ide.cli import main
from hive_ide.drivers import CommandDriver, DriverRegistry, bundled_drivers
from hive_ide.errors import HiveIdeError, StateError
from hive_ide.frame import Frame
from hive_ide.repair import SessionRepair
from hive_ide.store import StateStore

from conftest import tmux_wait_budget


pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is unavailable")


def _source() -> dict:
    return {"kind": "stable", "interpreter": sys.executable, "version": __version__}


def _wait_for(predicate, *, timeout: float | None = None, interval: float = 0.05):
    """Poll a condition on the live tmux server; the terminal condition is the
    predicate itself, never wall-clock freshness.

    The deadline scales with machine load (`tmux_wait_budget`) from the same 5s
    base it always used, so an idle machine behaves exactly as before and only a
    loaded one gets longer. Three tests here are load-flaky and one of them cost a
    release attempt; a flat budget is a false failure waiting for a busy machine.
    This widens no assertion — the predicate still has to come true.
    """
    deadline = time.monotonic() + (tmux_wait_budget(5.0) if timeout is None else timeout)
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            return value
        time.sleep(interval)


def _pane_cwd(frame: Frame, pane_id: str) -> str:
    return frame.tmux(
        ["display-message", "-p", "-t", pane_id, "#{pane_current_path}"]
    ).stdout.strip()


def _window_ids(frame: Frame) -> list[str]:
    return frame.tmux(
        ["list-windows", "-t", frame.target, "-F", "#{window_id}"]
    ).stdout.split()


def _pane_started(frame: Frame, session_id: str, role: str) -> bool:
    """Has this session's `role` pane exec'd its own command yet?

    tmux returns from `new-window` / `split-window` before the pane's child has
    exec'd: for that moment `#{pane_pid}` is still a forked copy of the tmux
    SERVER, whose environment is whatever the test process had when the server
    started. When the suite itself runs inside an ide pane that is another
    session's `HIVE_IDE_SESSION_ID`, so a repair that reads the pane in that
    window sees a "stale agent environment" and rebuilds a healthy window. The
    pane has started once its root process carries THIS session's id — the -e
    value tmux spawned it with.
    """
    pane_id = (frame.role_panes(session_id) or {}).get(role)
    env = frame.pane_hive_ide_env(pane_id) if pane_id else None
    return bool(env) and env.get("HIVE_IDE_SESSION_ID") == session_id


def _wait_panes_started(frame: Frame, session_id: str) -> None:
    """Wait for EVERY role pane to exec, not just the agent.

    The hazard above is not agent-specific — it is how tmux returns from
    `new-window` / `split-window` — but only the agent pane was ever waited for.
    So a test could read the plan or sidebar pane while it was still the pre-exec
    forked copy of the tmux server, whose cwd and environment are the server's,
    not the ones the pane was spawned with. `repair` reads the cwd of EVERY pane
    to decide what to rebuild, and the flakiest test here is the one asserting
    exactly which pane repair touched.

    Mitigation, not a proven root cause: the flake did not reproduce in 10 rounds
    at ~3.5x per-CPU load with a concurrent real-tmux suite. What is certain is
    that the guard covered one pane out of three while the mechanism it guards
    against applies to all three.
    """
    for role in ("agent", "plan", "sidebar"):
        assert _wait_for(
            lambda role=role: _pane_started(frame, session_id, role),
            timeout=tmux_wait_budget(10.0),
        ), f"the {role} pane never exec'd its command with this session's identity"


@pytest.fixture
def live(tmp_path, monkeypatch):
    """One session built in a real tmux window on a throwaway socket.

    `conftest` already strips this process's own tmux identity, so the frame
    under test starts from "caller is provably outside". Tests opt into a
    specific identity with `inside()` / `identity()`.
    """
    monkeypatch.setenv("SHELL", "/bin/sh")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["term"]
    record = store.create_session(
        name="ALPHA",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="ALPHA", working_dir=str(workspace), conversation_reference=None
        ),
    )
    socket = f"hive-ide-test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    frame = Frame(store, socket=socket)
    try:
        assert frame.ensure(record)
        roles = frame.role_panes(record["id"])
        assert roles is not None and set(roles) == {"sidebar", "agent", "plan"}
        _wait_panes_started(frame, record["id"])

        real_ancestry = Frame.caller_ancestry

        def identity(*, pane: str | None, marker: str | None, tmux: str | None) -> None:
            for key, value in (
                ("TMUX_PANE", pane),
                ("HIVE_IDE_TMUX_SOCKET", marker),
                ("TMUX", tmux),
            ):
                if value is None:
                    monkeypatch.delenv(key, raising=False)
                else:
                    monkeypatch.setenv(key, value)
            # Claiming a pane in the environment is no longer enough to BE it:
            # `pane_is_caller` corroborates the claim against the kernel, because
            # `$TMUX_PANE` is an ordinary variable a frame can inherit from a
            # terminal it was never in — which is the whole defect
            # `caller_in_pane` exists to catch, and this test process is exactly
            # that shape. A test that claims a pane means a caller really in it,
            # so the fixture supplies what a real one has: the pane's own process
            # among its ancestors, with the real pid (the same stand-in as
            # `test_a_caller_that_kept_only_the_marker_inside_a_pane_defers`).
            #
            # A pane this server cannot describe keeps the real reading: nothing
            # about it can be corroborated either way, and the tests that claim
            # one are asserting that.
            described = (
                frame.tmux(["display-message", "-p", "-t", pane, "#{pane_pid}"])
                if pane
                else None
            )
            pane_pid = (
                described.stdout.strip()
                if described is not None and described.returncode == 0
                else ""
            )
            monkeypatch.setattr(
                Frame,
                "caller_ancestry",
                (
                    (lambda self, p=int(pane_pid): ([os.getpid(), p], None))
                    if pane_pid.isdigit()
                    else real_ancestry
                ),
            )

        def inside(role: str) -> str:
            pane_id = frame.role_panes(record["id"])[role]
            identity(pane=pane_id, marker=socket, tmux=f"{frame.socket_path()},1,0")
            return pane_id

        def outside() -> None:
            identity(pane=None, marker=None, tmux=None)

        yield SimpleNamespace(
            store=store,
            frame=frame,
            record=record,
            socket=socket,
            workspace=workspace,
            window=frame.windows()[record["id"]],
            identity=identity,
            inside=inside,
            outside=outside,
            base=[
                "--state-home",
                str(store.home),
                "--workspace-key",
                store.workspace_key,
            ],
            repair=lambda registry=None: SessionRepair(
                store, frame, registry=registry
            ).repair(store.find_session(record["id"])),
        )
    finally:
        frame.tmux(["kill-server"])


def _stale_agent_env(monkeypatch) -> None:
    """Make the agent pane look like it belongs to another session: the one
    repair branch that wants a whole-window rebuild without touching cwds."""
    monkeypatch.setattr(
        Frame,
        "pane_hive_ide_env",
        lambda _self, _pane_id: {"HIVE_IDE_SESSION_ID": "someone-else"},
    )


def _marker(store: StateStore, session_id: str):
    return SessionRepair.deferred_rebuild_marker(store.find_session(session_id))


def _stages(store: StateStore, session_id: str) -> list[str]:
    document = store.read("repairs", session_id) or {}
    return [entry["stage"] for entry in document.get("entries") or []]


def __pane_pids(frame: Frame, roles: dict[str, str]) -> dict[str, int | None]:
    return {role: frame.pane_pid(pane_id) for role, pane_id in roles.items()}


# -- caller identity: the tri-state truth table ----------------------------------------


THIS = "hive-ide-abc"
OTHER = "hive-ide-other"


def _tmux_var(socket: str, *, tmpdir: str = "/tmp") -> str:
    return f"{tmpdir}/tmux-{os.getuid()}/{socket},4242,0"


@pytest.mark.parametrize(
    ("pane", "marker", "tmux", "server", "location", "is_caller"),
    [
        # No tmux evidence at all: a plain terminal or a daemon. Provably outside.
        (None, None, None, False, False, False),
        # (a) A pane id with no server evidence: unknown.
        ("%3", None, None, None, None, None),
        # (b) The marker names this server but there is no pane id, and no
        # `$TMUX` either. The environment alone would settle this — tmux exports
        # both into every pane it creates — but this frame has no server, so
        # `tmux list-panes` fails and the kernel evidence is UNREADABLE rather
        # than merely silent. Nothing observed, nothing concluded: unknown. The
        # shape that DOES settle it, against a live server, is
        # `test_a_caller_with_no_tmux_variables_at_all_is_outside`.
        (None, THIS, None, True, None, None),
        # (c) The marker names another server while $TMUX names this one: unknown.
        ("%3", OTHER, _tmux_var(THIS), None, None, None),
        # The mirror conflict: marker says this server, $TMUX says another.
        ("%3", THIS, _tmux_var(OTHER), None, None, None),
        # Only $TMUX, and it names another server: incomplete, unknown.
        ("%3", None, _tmux_var(OTHER), None, None, None),
        # Only the marker, and it names another server: incomplete, unknown.
        ("%3", OTHER, None, None, None, None),
        # Marker and $TMUX agree on another server: provably outside.
        ("%3", OTHER, _tmux_var(OTHER), False, False, False),
        # Marker names this server, $TMUX absent: inside this server.
        ("%3", THIS, None, True, True, True),
        # $TMUX names this server, marker absent: inside this server.
        ("%3", None, _tmux_var(THIS), True, True, True),
        # Both agree on this server.
        ("%3", THIS, _tmux_var(THIS), True, True, True),
        # A $TMUX that does not parse is unknown, never "another server": it
        # cannot confirm a marker, and it cannot be the second witness against
        # this server.
        ("%3", THIS, ",1,0", None, None, None),
        ("%3", OTHER, "garbage", None, None, None),
        ("%3", OTHER, "relative/path,1,0", None, None, None),
        ("%3", OTHER, f"/tmp/tmux-{os.getuid()}/{OTHER},x,0", None, None, None),
        ("%3", None, "garbage", None, None, None),
    ],
)
def test_caller_identity_truth_table(
    tmp_path, monkeypatch, pane, marker, tmux, server, location, is_caller
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket=THIS)
    monkeypatch.delenv("TMUX_TMPDIR", raising=False)
    for key, value in (("TMUX_PANE", pane), ("HIVE_IDE_TMUX_SOCKET", marker), ("TMUX", tmux)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    monkeypatch.setattr(frame, "pane_ids", lambda _window_id: ["%2", "%3"])
    # This table is about the ENVIRONMENT evidence, so the kernel corroboration
    # of a claimed pane is held constant at "agrees": there is no tmux server
    # behind this frame to describe a pane or place the caller under one. What
    # the corroboration itself answers, and the shapes where it refuses a claim
    # this table reads as "inside", is `tests/test_claimed_pane_corroboration.py`.
    monkeypatch.setattr(frame, "caller_in_pane", lambda _pane_id: True)

    assert frame.caller_server() is server
    assert frame.caller_location("@7") is location
    assert frame.pane_is_caller("%3") is is_caller
    # A different pane is only ever "not the caller" once the caller is settled.
    assert frame.pane_is_caller("%4") is (False if is_caller is not None else None)


def test_caller_location_is_unknown_when_the_window_cannot_be_listed(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket=THIS)
    monkeypatch.setenv("TMUX_PANE", "%3")
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", THIS)
    monkeypatch.setattr(frame, "pane_ids", lambda _window_id: None)

    assert frame.caller_server() is True
    assert frame.caller_location("@7") is None
    assert frame.pane_is_caller("%4") is False  # the pane verdict needs no listing


def test_tmux_variable_is_compared_by_full_socket_path(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket=THIS)
    monkeypatch.setenv("TMUX_PANE", "%3")
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)
    monkeypatch.setattr(frame, "pane_ids", lambda _window_id: ["%3"])

    monkeypatch.delenv("TMUX_TMPDIR", raising=False)
    assert frame.socket_path() == f"/tmp/tmux-{os.getuid()}/{THIS}"
    monkeypatch.setenv("TMUX", _tmux_var(THIS))
    assert frame.caller_server() is True

    # TMPDIR must NOT move it: tmux reads TMUX_TMPDIR, else /tmp, and nothing
    # else (tmux 3.8, and `tmux(1)`). macOS sets TMPDIR for every GUI and launchd
    # session, so a TMPDIR step here — which looks like a portability fix — would
    # point this at a directory tmux never uses, and the verdict below would stop
    # recognising the caller's own server.
    monkeypatch.setenv("TMPDIR", "/var/folders/zz/T")
    assert frame.socket_path() == f"/tmp/tmux-{os.getuid()}/{THIS}"
    assert frame.caller_server() is True
    monkeypatch.delenv("TMPDIR")

    # Same basename on another tmux tmpdir is a different server: not a match,
    # and with nothing else to go on, unknown rather than outside.
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "tmuxdir"))
    assert frame.socket_path() == f"{tmp_path / 'tmuxdir'}/tmux-{os.getuid()}/{THIS}"
    assert frame.caller_server() is None
    monkeypatch.setenv("TMUX", _tmux_var(THIS, tmpdir=str(tmp_path / "tmuxdir")))
    assert frame.caller_server() is True


# -- rebuild and the pane helpers obey the verdicts -------------------------------------


def test_rebuild_from_inside_the_window_is_deferred_and_marked(live, monkeypatch):
    agent_pane = live.inside("agent")
    roles_before = live.frame.role_panes(live.record["id"])

    direct = live.frame.rebuild(live.record)

    assert direct == {
        "rebuilt": False,
        "deferred": True,
        "reason": "caller-inside-window",
        "window": live.window,
    }
    assert live.frame.windows()[live.record["id"]] == live.window
    assert live.frame.role_panes(live.record["id"]) == roles_before

    _stale_agent_env(monkeypatch)
    result = live.repair()

    assert result["ok"] is True
    assert result["rebuilt"] is False
    assert result["deferred"] == ["stale agent environment"]
    assert (
        "window: rebuild deferred (caller inside window): stale agent environment"
        in result["actions"]
    )
    assert any("from outside the window" in warning for warning in result["warnings"])
    assert live.frame.windows()[live.record["id"]] == live.window
    assert live.frame.role_panes(live.record["id"])["agent"] == agent_pane
    marker = _marker(live.store, live.record["id"])
    assert marker["reason"] == "stale agent environment"
    assert marker["op_id"] and marker["requested_at"]
    entries = (live.store.read("repairs", live.record["id"]) or {})["entries"]
    assert [entry["stage"] for entry in entries] == ["planned", "deferred"]
    assert entries[-1]["caller_pane"] == agent_pane
    assert entries[-1]["caller_in_window"] is True
    assert entries[-1]["target_window"] == live.window
    assert entries[-1]["branch"] == "stale-agent-environment"
    assert entries[-1]["pane_roles"] == roles_before
    assert {pane["role"] for pane in entries[-1]["pane_cwds"]} == {
        "sidebar",
        "agent",
        "plan",
    }
    assert not any("HIVE_IDE_" in key for entry in entries for key in entry)


@pytest.mark.parametrize(
    ("label", "marker", "tmux"),
    [
        ("pane id without server evidence", None, None),
        ("marker names another server, $TMUX names this one", OTHER, "this"),
        ("marker names this server, $TMUX names another", "this", OTHER),
    ],
)
def test_unknown_caller_location_defers_rebuild_and_skips_pane_helpers(
    live, label, marker, tmux
):
    roles = live.frame.role_panes(live.record["id"])
    pids_before = __pane_pids(live.frame, roles)
    live.identity(
        pane=roles["agent"],
        marker=live.socket if marker == "this" else marker,
        tmux=(
            None
            if tmux is None
            else f"{live.frame.socket_path() if tmux == 'this' else '/tmp/tmux-0/' + tmux},1,0"
        ),
    )
    assert live.frame.caller_location(live.window) is None, label

    result = live.frame.rebuild(live.record)

    assert result == {
        "rebuilt": False,
        "deferred": True,
        "reason": "caller-location-unknown",
        "window": live.window,
    }
    assert _window_ids(live.frame) == [live.window]
    assert live.frame.respawn_agent(live.record, roles["agent"]) is False
    assert live.frame.respawn_role_pane(live.record, "plan", roles["plan"]) is False
    assert live.frame.respawn_role_pane(live.record, "sidebar", roles["sidebar"]) is False
    assert live.frame.refresh_plan_pane(live.record) is False
    assert live.frame.sidebar_refresh_target(live.record) is None
    assert __pane_pids(live.frame, roles) == pids_before


def test_a_caller_with_no_tmux_variables_at_all_is_outside(live, monkeypatch):
    """Marker, no `$TMUX`, no pane id, and the kernel cannot settle it either.

    **This test asserted the opposite until 2026-11-22, deliberately.** The
    property it protected was "an identity that cannot be settled must never let
    a pane helper touch a pane", and it pinned the kernel reading to "cannot
    tell" to hold the environment-only case at a deferral.

    What changed is that the deferral turned out to be unclearable. DJ DEV lost
    its agent pane to an OOM kill; two repairs recorded `caller_pane: null` and
    `caller_in_window: null`, deferred as "caller location unknown", and told the
    user to re-run from another pane or a plain terminal — which is where they
    already were. `force-rebuild` refuses on the same verdict, so no terminal on
    the machine could finish the rebuild. A deferral nobody can clear is not the
    inert outcome; it is a stalemate, and the window stayed broken until the
    record was edited by hand.

    So the environment now settles exactly one shape: **both** `$TMUX` and
    `$TMUX_PANE` absent. tmux exports both into every pane it creates, so a
    caller carrying neither is in no pane of any server, whatever the marker
    says. The narrowness is the safety, and it is asserted by the two tests
    below: a caller the kernel places in a pane still defers (`False` from the
    kernel is believed over the environment), and a caller that still has
    `$TMUX` — which is what a process double-forked out of a pane looks like,
    since the environment survives a fork — also still defers.
    """
    roles = live.frame.role_panes(live.record["id"])
    live.identity(pane=None, marker=live.socket, tmux=None)
    # Read in full, silent only about the terminal — the one None the
    # environment may speak for. The unreadable case has its own test below.
    monkeypatch.setattr(Frame, "_pane_membership", lambda self: (None, True))

    assert live.frame.caller_in_no_pane() is True
    assert live.frame.caller_location(live.window) is False
    assert live.frame.pane_is_caller(roles["agent"]) is False
    assert live.frame.rebuild(live.record)["rebuilt"] is True


def test_a_caller_that_still_has_tmux_defers_when_the_kernel_cannot_tell(
    live, monkeypatch
):
    """The narrowness of the rule above, pinned.

    `$TMUX` present and the kernel unable to answer is the double-fork shape: a
    process that forked out of a pane keeps the pane's environment, so the
    variable is evidence it may still be in one. Only the ABSENCE of both
    variables is a verdict, so this must stay a deferral.
    """
    roles = live.frame.role_panes(live.record["id"])
    pids_before = __pane_pids(live.frame, roles)
    live.identity(pane=None, marker=live.socket, tmux=f"{live.frame.socket_path()},1,0")
    monkeypatch.setattr(Frame, "_pane_membership", lambda self: (None, True))

    assert live.frame.caller_in_no_pane() is None
    assert live.frame.caller_location(live.window) is None
    assert live.frame.rebuild(live.record)["reason"] == "caller-location-unknown"
    assert _window_ids(live.frame) == [live.window]
    assert __pane_pids(live.frame, roles) == pids_before


def test_a_caller_provably_outside_every_pane_may_act_on_one(live, monkeypatch):
    """The refusal this fixes: an agent driving a release, marker but no `$TMUX`.

    Seven consecutive ship and release runs recorded the supervisory-board step
    skipped with `409 caller_pane`, because the environment could not prove the
    caller was not the plan pane. It could not prove the opposite either — the
    evidence simply was not in the environment. It is in the kernel.
    """
    roles = live.frame.role_panes(live.record["id"])
    live.identity(pane=None, marker=live.socket, tmux=None)
    monkeypatch.setattr(Frame, "_pane_membership", lambda self: (True, True))

    assert live.frame.pane_is_caller(roles["agent"]) is False


def test_a_caller_the_kernel_places_inside_a_pane_is_that_pane(live):
    """The hazard the deferral existed for, asserted against real evidence.

    A process that kept the marker but lost `$TMUX` and `$TMUX_PANE` while still
    running under a pane must not act on that pane. Nothing is stubbed here: the
    ancestry really does include this pane's own process, because the check runs
    from a child of it.

    This used to answer `None`, and the hazard is what mattered: every
    destructive helper acts on an exact `False`, so deferring was as blocking as
    an affirmative. Now the kernel names WHICH panes the caller is in, so the
    same evidence says the thing it always supported - this IS the caller's pane
    - and the hazard is pinned below in the form that protects it, `is not
    False`, rather than by the particular flavour of "not False" it used to be.
    """
    roles = live.frame.role_panes(live.record["id"])
    live.identity(pane=None, marker=live.socket, tmux=None)
    pane_pid = live.frame.tmux(
        ["display-message", "-p", "-t", roles["agent"], "#{pane_pid}"]
    ).stdout.strip()

    # Stand in for "my ancestry includes the pane's shell" with the real pid.
    assert pane_pid.isdigit()
    original = Frame.caller_ancestry
    try:
        Frame.caller_ancestry = lambda self, p=int(pane_pid): ([os.getpid(), p], None)
        assert live.frame.caller_outside_panes() is False
        verdict = live.frame.pane_is_caller(roles["agent"])
        assert verdict is not False  # the hazard: never licenses acting on it
        assert verdict is True
    finally:
        Frame.caller_ancestry = original


def test_rebuild_from_outside_replaces_the_window_and_clears_the_marker(
    live, monkeypatch
):
    live.inside("agent")
    _stale_agent_env(monkeypatch)
    deferred = live.repair()
    assert deferred["deferred"] == ["stale agent environment"]
    assert _marker(live.store, live.record["id"]) is not None

    live.outside()
    result = live.repair()

    assert result["ok"] is True
    assert result["rebuilt"] is True
    assert result["deferred"] == []
    assert "window: rebuilt for stale agent environment" in result["actions"]
    assert (
        "window: deferred rebuild completed (deferred for: stale agent environment)"
        in result["actions"]
    )
    replacement = live.frame.windows()[live.record["id"]]
    assert replacement != live.window
    assert live.window not in _window_ids(live.frame)
    assert replacement in _window_ids(live.frame)
    assert _marker(live.store, live.record["id"]) is None
    assert _stages(live.store, live.record["id"]) == [
        "planned",
        "deferred",
        "planned",
        "completed",
    ]


def test_marker_alone_never_rebuilds(live, monkeypatch):
    healthy = Frame.pane_hive_ide_env
    live.inside("agent")
    _stale_agent_env(monkeypatch)
    assert live.repair()["deferred"] == ["stale agent environment"]
    # The environment is healthy again: nothing warrants a rebuild any more.
    monkeypatch.setattr(Frame, "pane_hive_ide_env", healthy)
    live.outside()

    result = live.repair()

    assert result["rebuilt"] is False
    assert any(
        action.startswith("window: deferred rebuild no longer warranted; marker cleared")
        for action in result["actions"]
    )
    assert live.frame.windows()[live.record["id"]] == live.window
    assert _marker(live.store, live.record["id"]) is None


def test_marker_is_kept_when_the_outside_run_cannot_observe_the_panes(live, monkeypatch):
    SessionRepair.mark_deferred_rebuild(
        live.store, live.store.find_session(live.record["id"]), reason="earlier", op_id="op1"
    )
    live.outside()
    original = Frame.tmux

    intercepted: list[list[str]] = []

    def failing_role_listing(args, **kwargs):
        # EVERY role listing fails, fast path and fallback alike -- the
        # premise is that the panes cannot be observed at all, and
        # `role_panes()` falls back to a second listing when the first
        # fails. Matched by WHAT IT ASKS FOR, not by one exact format string: the
        # previous exact matcher stopped intercepting the moment `role_panes()`
        # added a field, which left this test asserting against a real, healthy
        # listing and passing for the wrong reason. `intercepted` below is the
        # part that cannot rot quietly.
        if args[:1] == ["list-panes"] and "@hive_ide_pane" in args[-1]:
            intercepted.append(args)
            return SimpleNamespace(returncode=1, stdout="", stderr="no server running")
        return original(live.frame, args, **kwargs)

    monkeypatch.setattr(live.frame, "tmux", failing_role_listing)

    result = live.repair()

    assert intercepted, "the role listing was never intercepted; this test proves nothing"

    assert result["ok"] is True
    assert result["rebuilt"] is False
    assert not any("no longer warranted" in action for action in result["actions"])
    assert any(
        warning.startswith("deferred rebuild marker kept (deferred for: earlier)")
        for warning in result["warnings"]
    )
    assert _marker(live.store, live.record["id"])["reason"] == "earlier"
    monkeypatch.undo()
    assert live.frame.windows()[live.record["id"]] == live.window


def test_marker_is_kept_when_the_cwd_listing_fails(live, monkeypatch):
    SessionRepair.mark_deferred_rebuild(
        live.store, live.store.find_session(live.record["id"]), reason="earlier", op_id="op1"
    )
    live.outside()
    original = Frame.tmux

    def failing_cwd_listing(args, **kwargs):
        if args[:1] == ["list-panes"] and args[-1].endswith("#{pane_current_path}"):
            return SimpleNamespace(returncode=1, stdout="", stderr="no server running")
        return original(live.frame, args, **kwargs)

    monkeypatch.setattr(live.frame, "tmux", failing_cwd_listing)

    result = live.repair()

    assert result["ok"] is True
    assert result["rebuilt"] is False
    assert not any("no longer warranted" in action for action in result["actions"])
    assert any(
        warning.startswith("deferred rebuild marker kept (deferred for: earlier)")
        and "could not observe: pane cwds" in warning
        for warning in result["warnings"]
    )
    assert _marker(live.store, live.record["id"])["reason"] == "earlier"


def test_marker_is_kept_when_the_agent_environment_cannot_be_read(live, monkeypatch):
    SessionRepair.mark_deferred_rebuild(
        live.store, live.store.find_session(live.record["id"]), reason="earlier", op_id="op1"
    )
    live.outside()
    monkeypatch.setattr(Frame, "pane_hive_ide_env", lambda _self, _pane_id: None)

    result = live.repair()

    assert result["ok"] is True
    assert result["rebuilt"] is False
    assert not any("no longer warranted" in action for action in result["actions"])
    assert any(
        "could not observe: agent pane environment" in warning
        for warning in result["warnings"]
    )
    assert _marker(live.store, live.record["id"])["reason"] == "earlier"
    assert live.frame.windows()[live.record["id"]] == live.window


def test_marker_is_kept_when_another_branch_pre_empted_the_owed_rebuild(live, monkeypatch):
    """A restorable gap (missing plan pane) is handled first; the stale agent
    environment the marker is for is still observed, so the marker survives."""
    live.inside("agent")
    _stale_agent_env(monkeypatch)
    assert live.repair()["deferred"] == ["stale agent environment"]
    roles = live.frame.role_panes(live.record["id"])
    assert live.frame.tmux(["kill-pane", "-t", roles["plan"]]).returncode == 0
    live.outside()

    result = live.repair()

    assert result["ok"] is True
    assert "window: restored panes: plan" in result["actions"]
    assert result["rebuilt"] is False
    assert any(
        "still warranted (stale agent environment)" in warning
        for warning in result["warnings"]
    )
    assert _marker(live.store, live.record["id"])["reason"] == "stale agent environment"
    assert live.frame.windows()[live.record["id"]] == live.window


def test_marker_is_kept_when_the_rebuild_itself_fails(live, monkeypatch):
    live.inside("agent")
    _stale_agent_env(monkeypatch)
    assert live.repair()["deferred"] == ["stale agent environment"]
    live.outside()
    monkeypatch.setattr(
        Frame,
        "build",
        lambda _self, _record: (_ for _ in ()).throw(HiveIdeError("replacement failed")),
    )

    result = live.repair()

    assert result["ok"] is False
    assert result["errors"] == ["replacement failed"]
    assert result["rebuilt"] is False
    assert _marker(live.store, live.record["id"])["reason"] == "stale agent environment"
    assert any(
        warning.startswith("deferred rebuild marker kept") and "replacement failed" in warning
        for warning in result["warnings"]
    )
    stages = _stages(live.store, live.record["id"])
    assert stages == ["planned", "deferred", "planned", "failed"]
    assert stages.count("failed") == 1
    assert live.frame.windows()[live.record["id"]] == live.window


def test_kill_window_failure_raises_and_leaves_both_windows(live, monkeypatch):
    live.outside()
    original = Frame.tmux

    def refusing_kill(args, **kwargs):
        if args[:1] == ["kill-window"]:
            return subprocess.CompletedProcess(args, 1, "", "kill refused")
        return original(live.frame, args, **kwargs)

    monkeypatch.setattr(live.frame, "tmux", refusing_kill)

    with pytest.raises(HiveIdeError) as raised:
        live.frame.rebuild(live.record)

    monkeypatch.undo()
    windows = _window_ids(live.frame)
    assert live.window in windows
    assert len(windows) == 2
    replacement = next(window for window in windows if window != live.window)
    assert live.window in str(raised.value)
    assert replacement in str(raised.value)
    assert "kill refused" in str(raised.value)


# -- deleted cwd, environment, unobservable panes -----------------------------------------


def test_deleted_plan_pane_cwd_respawns_only_the_plan_pane(live, tmp_path):
    roles = live.frame.role_panes(live.record["id"])
    doomed = tmp_path / "doomed-worktree"
    doomed.mkdir()
    # The incident shape: the plan pane was respawned with the worktree as cwd,
    # then the worktree was deleted underneath it.
    respawned = live.frame.tmux(
        ["respawn-pane", "-k", "-t", roles["plan"], "-c", str(doomed), "sh"]
    )
    assert respawned.returncode == 0, respawned.stderr
    assert _wait_for(lambda: _pane_cwd(live.frame, roles["plan"]) == str(doomed))
    doomed.rmdir()
    # Linux appends " (deleted)"; macOS reports the now-missing path without it.
    # Both prove this specific pane still points at the removed directory.
    def points_at_deleted_cwd():
        shown = _pane_cwd(live.frame, roles["plan"])
        return shown.removesuffix(" (deleted)") == str(doomed) and not doomed.exists()

    assert _wait_for(points_at_deleted_cwd), _pane_cwd(live.frame, roles["plan"])

    result = live.repair()

    assert result["ok"] is True
    assert result["rebuilt"] is False
    assert result["deferred"] == []
    assert "plan pane: respawned (cwd was deleted)" in result["actions"]
    assert not any(action.startswith("window: rebuilt") for action in result["actions"])
    assert any(
        warning.startswith("plan pane cwd no longer exists")
        and warning.endswith("repair will respawn that pane in place")
        for warning in result["warnings"]
    )
    assert live.frame.windows()[live.record["id"]] == live.window
    after = live.frame.role_panes(live.record["id"])
    assert after["agent"] == roles["agent"]
    assert after["plan"] == roles["plan"]
    assert _wait_for(
        lambda: _pane_cwd(live.frame, roles["plan"]) == str(live.workspace.resolve())
    )
    assert _stages(live.store, live.record["id"]) == ["planned", "completed"]


def test_respawned_panes_carry_the_record_session_id_not_the_tmux_session_env(live):
    roles = live.frame.role_panes(live.record["id"])
    assert (
        live.frame.tmux(
            ["set-environment", "-t", live.frame.target, "HIVE_IDE_SESSION_ID", "someone-else"]
        ).returncode
        == 0
    )

    # Control: a bare respawn inherits the tmux session environment. This is the
    # leak the per-record environment on every respawn exists to beat.
    control = live.frame.tmux(
        ["respawn-pane", "-k", "-t", roles["plan"], "sh"]
    )
    assert control.returncode == 0, control.stderr
    assert _wait_for(
        lambda: (live.frame.pane_hive_ide_env(roles["plan"]) or {}).get("HIVE_IDE_SESSION_ID")
        == "someone-else"
    )

    assert live.frame.refresh_plan_pane(live.record) is True
    assert live.frame.respawn_agent(live.record, roles["agent"]) is True
    assert live.frame.respawn_role_pane(live.record, "sidebar", roles["sidebar"]) is True

    for role in ("plan", "agent", "sidebar"):
        observed = _wait_for(
            lambda role=role: (
                (live.frame.pane_hive_ide_env(roles[role]) or {}).get("HIVE_IDE_SESSION_ID")
                == live.record["id"]
            )
        )
        assert observed, f"{role} pane did not get the record's session id"
    assert live.frame.role_panes(live.record["id"]) == roles


def test_pane_identity_is_the_root_process_not_a_descendant(live):
    """A background job the agent spawned with another session id (or none) is
    not evidence of what tmux spawned the pane with."""
    roles = live.frame.role_panes(live.record["id"])
    root_pid = live.frame.pane_pid(roles["agent"])
    assert root_pid is not None
    # The term pane runs `sh -c "…; /bin/sh; …"`: send a background job to that
    # interactive shell so a grandchild of the pane root carries session B.
    assert (
        live.frame.tmux(
            [
                "send-keys",
                "-t",
                roles["agent"],
                "env HIVE_IDE_SESSION_ID=someone-else sleep 20 &",
                "Enter",
            ]
        ).returncode
        == 0
    )

    def impostor() -> int | None:
        for pid in Frame._process_tree(root_pid):
            if pid == root_pid:
                continue
            if Frame._process_env(pid).get("HIVE_IDE_SESSION_ID") == "someone-else":
                return pid
        return None

    impostor_pid = _wait_for(impostor)
    try:
        assert impostor_pid, "the background job with session B never appeared"
        assert impostor_pid not in Frame._child_pids(root_pid)  # a grandchild
        assert Frame._process_env(root_pid)["HIVE_IDE_SESSION_ID"] == live.record["id"]

        observed = live.frame.pane_hive_ide_env(roles["agent"])

        assert observed is not None
        assert observed["HIVE_IDE_SESSION_ID"] == live.record["id"]
        warnings, seen = SessionRepair(live.store, live.frame)._agent_env_warnings(
            live.store.find_session(live.record["id"])
        )
        assert (warnings, seen) == ([], True)
        result = live.repair()
        assert result["rebuilt"] is False
        assert result["deferred"] == []
        assert not any("another IDE session" in warning for warning in result["warnings"])
        assert live.frame.windows()[live.record["id"]] == live.window
    finally:
        if impostor_pid:
            try:
                os.kill(impostor_pid, 9)
            except ProcessLookupError:
                pass


def test_pane_identity_falls_back_to_direct_children_only(tmp_path, monkeypatch):
    """Root unreadable → direct children in pid order, never grandchildren."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket=THIS)
    monkeypatch.setattr(frame, "pane_pid", lambda _pane_id: 100)
    children = {100: [102, 101], 101: [200], 102: [], 200: []}
    monkeypatch.setattr(Frame, "_child_pids", staticmethod(lambda pid: children.get(pid, [])))
    envs: dict[int, dict[str, str]] = {}
    monkeypatch.setattr(Frame, "_process_env", staticmethod(lambda pid: dict(envs.get(pid, {}))))

    # Root readable with session A, grandchild B: the root answers.
    envs.update({100: {"HIVE_IDE_SESSION_ID": "A", "PATH": "x"}, 200: {"HIVE_IDE_SESSION_ID": "B"}})
    assert frame.pane_hive_ide_env("%9") == {"HIVE_IDE_SESSION_ID": "A"}

    # Root readable but without IDE keys: observed, no identity — a child's key
    # is not consulted.
    envs[100] = {"PATH": "x"}
    envs[102] = {"HIVE_IDE_SESSION_ID": "C"}
    assert frame.pane_hive_ide_env("%9") == {}

    # Root unreadable: direct children in pid order; 101 is readable but has no
    # key, 102 answers. The grandchild 200 (B) is never consulted.
    envs.pop(100)
    envs[101] = {"PATH": "x"}
    assert frame.pane_hive_ide_env("%9") == {"HIVE_IDE_SESSION_ID": "C"}

    # Root unreadable, children readable without keys, grandchild with a key:
    # observed, no identity — depth stops at one.
    envs.pop(102)
    assert frame.pane_hive_ide_env("%9") == {}

    # Root and children unreadable: unobserved.
    envs.pop(101)
    assert frame.pane_hive_ide_env("%9") is None

    # Pane pid unresolved: unobserved.
    monkeypatch.setattr(frame, "pane_pid", lambda _pane_id: None)
    assert frame.pane_hive_ide_env("%9") is None


def test_pane_identity_is_unknown_while_the_pid_is_the_tmux_server_fork(tmp_path, monkeypatch):
    """Before the pane's child execs, `#{pane_pid}` is a fork of the tmux server
    carrying the server's environment. That must read as unknown, never as the
    pane's (stale) identity."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket=THIS)
    monkeypatch.setattr(frame, "pane_pid", lambda _pane_id: 100)
    monkeypatch.setattr(Frame, "_child_pids", staticmethod(lambda _pid: []))
    server_env = {"HIVE_IDE_SESSION_ID": "server-session", "PATH": "x"}
    monkeypatch.setattr(Frame, "_process_env", staticmethod(lambda _pid: dict(server_env)))

    monkeypatch.setattr(Frame, "_is_tmux_server", staticmethod(lambda _pid: True))
    assert frame.pane_hive_ide_env("%9") is None

    # Once the child has exec'd, the same environ is the pane's own answer.
    monkeypatch.setattr(Frame, "_is_tmux_server", staticmethod(lambda _pid: False))
    assert frame.pane_hive_ide_env("%9") == {"HIVE_IDE_SESSION_ID": "server-session"}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="procfs comm is Linux-only")
def test_tmux_server_fork_is_detected_from_the_real_process_name(tmp_path, monkeypatch):
    """A real process named `tmux: server` (the name tmux gives its server and
    every pre-exec fork) yields unknown; the same process under another name
    yields its environment."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace), socket=THIS)
    ready = tmp_path / "ready"
    script = (
        "import pathlib, sys, time\n"
        "if sys.argv[1]: pathlib.Path('/proc/self/comm').write_text(sys.argv[1])\n"
        "pathlib.Path(sys.argv[2]).write_text('ok')\n"
        "time.sleep(30)\n"
    )
    env = {**os.environ, "HIVE_IDE_SESSION_ID": "server-session"}
    for name, server in (("tmux: server", True), ("", False)):
        ready.unlink(missing_ok=True)
        proc = subprocess.Popen([sys.executable, "-c", script, name, str(ready)], env=env)
        try:
            assert _wait_for(ready.exists)
            monkeypatch.setattr(frame, "pane_pid", lambda _pane_id, pid=proc.pid: pid)
            observed = frame.pane_hive_ide_env("%9")
            if server:
                assert observed is None
            else:
                assert (observed or {}).get("HIVE_IDE_SESSION_ID") == "server-session"
        finally:
            proc.kill()
            proc.wait()


def test_respawn_helpers_refuse_the_callers_own_pane(live):
    roles = live.frame.role_panes(live.record["id"])
    pids_before = __pane_pids(live.frame, roles)

    live.inside("plan")
    assert live.frame.refresh_plan_pane(live.record) is False
    assert live.frame.respawn_role_pane(live.record, "plan", roles["plan"]) is False
    live.inside("agent")
    assert live.frame.respawn_agent(live.record, roles["agent"]) is False
    live.inside("sidebar")
    assert live.frame.refresh_sidebar_if_needed(live.record) is False

    assert __pane_pids(live.frame, roles) == pids_before


def test_unobservable_panes_never_authorize_a_rebuild(live, monkeypatch):
    live.outside()
    original = Frame.tmux
    roles_before = live.frame.role_panes(live.record["id"])

    intercepted: list[list[str]] = []

    def failing_list_panes(args, **kwargs):
        # See the matcher note in the deferred-marker test above: asking what the
        # listing is FOR survives a format change, and `intercepted` fails loudly
        # if it ever stops matching.
        if args[:1] == ["list-panes"] and "@hive_ide_pane" in args[-1]:
            intercepted.append(args)
            return SimpleNamespace(returncode=1, stdout="", stderr="no server running")
        return original(live.frame, args, **kwargs)

    monkeypatch.setattr(live.frame, "tmux", failing_list_panes)
    # The session is alive, so a listing that fails is unknown, never absence.
    assert live.frame.role_panes(live.record["id"]) is None
    assert intercepted, "the role listing was never intercepted; this test proves nothing"

    result = live.repair()

    assert result["ok"] is True
    assert result["rebuilt"] is False
    assert result["deferred"] == []
    assert (
        f"could not observe panes of window {live.window}; no rebuild"
        in result["warnings"]
    )
    assert "window: panes unobservable; nothing destructive attempted" in result["actions"]
    assert not any(action.startswith("window: rebuilt") for action in result["actions"])
    monkeypatch.undo()
    assert live.frame.windows()[live.record["id"]] == live.window
    assert live.frame.role_panes(live.record["id"]) == roles_before
    assert _stages(live.store, live.record["id"]) == ["skipped"]


# -- a declined ensure() with no window must never build ----------------------------------


def test_declined_ensure_with_absent_window_never_builds(tmp_path, monkeypatch):
    """Transport-level stub: every tmux call is intercepted, so `windows()` is
    empty because `has-session` fails, not because it was mocked."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="GHOST",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["term"].resolve(
            name="GHOST", working_dir=str(workspace), conversation_reference=None
        ),
    )
    calls: list[list[str]] = []

    def stub_tmux(_self, args, **_kwargs):
        calls.append(list(args))
        if args[:1] == ["has-session"]:
            return subprocess.CompletedProcess(args, 1, "", "no server running")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(Frame, "tmux", stub_tmux)
    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)

    result = SessionRepair(store, Frame(store, socket="hive-ide-stub")).repair(record)

    assert result["ok"] is True
    assert result["rebuilt"] is False
    assert "window: absent; not built" in result["actions"]
    assert not any(
        call[:1] in (["new-session"], ["new-window"], ["kill-window"], ["respawn-pane"])
        for call in calls
    )
    assert _stages(store, record["id"]) == ["skipped"]


# -- deferred driver switch completes from outside ----------------------------------------


def _agent_start_command(frame: Frame, session_id: str) -> str:
    pane_id = frame.role_panes(session_id)["agent"]
    return frame.tmux(
        ["display-message", "-p", "-t", pane_id, "#{pane_start_command}"]
    ).stdout.strip()


def _inert_codex_registry(monkeypatch) -> DriverRegistry:
    inert = DriverRegistry(
        {
            **bundled_drivers(),
            "codex": CommandDriver(
                "codex", "Codex", ["hive-ide-absent-codex"], capabilities=("launch", "resume")
            ),
        }
    )
    monkeypatch.setattr("hive_ide.cli.configured_registry", lambda _config: inert)
    monkeypatch.setattr(
        CommandDriver,
        "detect",
        lambda self: SimpleNamespace(available=True, executable=self.command[0], detail=""),
    )
    return inert


def test_deferred_driver_switch_completes_from_outside_on_the_marker(
    live, monkeypatch, capsys
):
    inert = _inert_codex_registry(monkeypatch)
    roles = live.frame.role_panes(live.record["id"])
    assert "hive-ide-absent-codex" not in _agent_start_command(live.frame, live.record["id"])
    live.inside("agent")

    assert main(
        [
            *live.base,
            "switch-driver",
            f"--session-id={live.record['id']}",
            "--driver=codex",
            f"--tmux-socket={live.socket}",
        ]
    ) == 0
    switched = json.loads(capsys.readouterr().out)

    assert switched["driver"]["id"] == "codex"
    assert switched["rebuild"]["deferred"] is True
    assert switched["rebuild"]["rebuilt"] is False
    assert (
        f"hive-ide repair --session-id {live.record['id']} --tmux-socket {live.socket}"
        in switched["rebuild"]["next_step"]
    )
    assert "outside the session window" in switched["rebuild"]["next_step"]
    marker = _marker(live.store, live.record["id"])
    assert marker["reason"] == "driver-switch"
    assert marker["requested_driver"] == "codex"
    assert live.frame.windows()[live.record["id"]] == live.window
    assert live.frame.role_panes(live.record["id"]) == roles

    # From inside, repair keeps the marker and points outside; it has no live
    # evidence of a driver change and must not act on the marker from here.
    inside = live.repair(inert)
    assert inside["rebuilt"] is False
    assert inside["deferred"] == []
    assert any("deferred window rebuild is pending" in w for w in inside["warnings"])
    assert _marker(live.store, live.record["id"])["requested_driver"] == "codex"
    assert live.frame.windows()[live.record["id"]] == live.window

    live.outside()
    assert main(
        [
            *live.base,
            "repair",
            f"--session-id={live.record['id']}",
            f"--tmux-socket={live.socket}",
        ]
    ) == 0
    finished = json.loads(capsys.readouterr().out)

    assert finished["ok"] is True
    assert finished["rebuilt"] is True
    assert "window: rebuilt for deferred driver switch to codex" in finished["actions"]
    assert "window: deferred driver switch to codex completed" in finished["actions"]
    replacement = live.frame.windows()[live.record["id"]]
    assert replacement != live.window
    assert live.window not in _window_ids(live.frame)
    assert _marker(live.store, live.record["id"]) is None
    assert "hive-ide-absent-codex" in _agent_start_command(live.frame, live.record["id"])
    entries = (live.store.read("repairs", live.record["id"]) or {})["entries"]
    assert [entry["branch"] for entry in entries if entry["stage"] == "completed"] == [
        "driver-switch"
    ]

    # A second outside run has nothing owed and nothing to do — once the
    # replacement's panes have actually started (see _pane_started).
    _wait_panes_started(live.frame, live.record["id"])
    again = live.repair(inert)
    assert again["rebuilt"] is False
    assert live.frame.windows()[live.record["id"]] == replacement


def test_pending_driver_switch_survives_an_unrelated_inside_deferral(
    live, monkeypatch, capsys
):
    """An inside repair that defers for a stale environment must not overwrite the
    switch intent; once the environment is clean the outside run performs the
    switch rebuild and retires everything."""
    inert = _inert_codex_registry(monkeypatch)
    healthy = Frame.pane_hive_ide_env
    live.inside("agent")
    assert main(
        [
            *live.base,
            "switch-driver",
            f"--session-id={live.record['id']}",
            "--driver=codex",
            f"--tmux-socket={live.socket}",
        ]
    ) == 0
    capsys.readouterr()
    switch_marker = _marker(live.store, live.record["id"])
    assert switch_marker["requested_driver"] == "codex"

    _stale_agent_env(monkeypatch)
    inside = live.repair(inert)
    assert inside["deferred"] == ["stale agent environment"]
    marker = _marker(live.store, live.record["id"])
    assert marker["reason"] == "driver-switch"
    assert marker["requested_driver"] == "codex"
    assert marker["op_id"] == switch_marker["op_id"]
    assert marker["also_pending"] == ["stale agent environment"]
    # A repeated deferral for the same cause does not duplicate it.
    live.repair(inert)
    assert _marker(live.store, live.record["id"])["also_pending"] == ["stale agent environment"]

    monkeypatch.setattr(Frame, "pane_hive_ide_env", healthy)
    live.outside()
    result = live.repair(inert)

    assert result["rebuilt"] is True
    assert "window: rebuilt for deferred driver switch to codex" in result["actions"]
    assert "window: deferred driver switch to codex completed" in result["actions"]
    assert _marker(live.store, live.record["id"]) is None
    assert live.frame.windows()[live.record["id"]] != live.window
    assert "hive-ide-absent-codex" in _agent_start_command(live.frame, live.record["id"])


def test_superseded_switch_with_other_pending_causes_demotes_the_marker(live, monkeypatch):
    inert = _inert_codex_registry(monkeypatch)
    record = live.store.find_session(live.record["id"])
    SessionRepair.mark_deferred_rebuild(
        live.store, record, reason="driver-switch", op_id="op1", requested_driver="codex"
    )
    SessionRepair.mark_deferred_rebuild(
        live.store, record, reason="stale agent environment", op_id="op2"
    )
    assert _marker(live.store, live.record["id"])["also_pending"] == ["stale agent environment"]
    _stale_agent_env(monkeypatch)  # the other cause is still observed
    roles = live.frame.role_panes(live.record["id"])
    # A missing plan pane pre-empts the stale-environment rebuild this run, so
    # the other cause is still wanted but not performed.
    assert live.frame.tmux(["kill-pane", "-t", roles["plan"]]).returncode == 0
    live.outside()

    result = live.repair(inert)  # record runs term, so the switch is superseded

    assert result["rebuilt"] is False
    assert "window: restored panes: plan" in result["actions"]
    assert any(
        action.startswith("window: deferred driver switch superseded")
        and "still deferred: stale agent environment" in action
        for action in result["actions"]
    )
    demoted = _marker(live.store, live.record["id"])
    assert demoted["reason"] == "stale agent environment"
    assert "requested_driver" not in demoted
    assert "also_pending" not in demoted
    assert live.frame.windows()[live.record["id"]] == live.window

    # Next outside run: nothing pre-empts, the stale environment is rebuilt for,
    # and the demoted marker is completed.
    again = live.repair(inert)
    assert again["rebuilt"] is True
    assert "window: rebuilt for stale agent environment" in again["actions"]
    assert (
        "window: deferred rebuild completed (deferred for: stale agent environment)"
        in again["actions"]
    )
    assert _marker(live.store, live.record["id"]) is None


def test_superseded_switch_whose_other_cause_was_rebuilt_for_clears_everything(
    live, monkeypatch
):
    inert = _inert_codex_registry(monkeypatch)
    record = live.store.find_session(live.record["id"])
    SessionRepair.mark_deferred_rebuild(
        live.store, record, reason="driver-switch", op_id="op1", requested_driver="codex"
    )
    SessionRepair.mark_deferred_rebuild(
        live.store, record, reason="stale agent environment", op_id="op2"
    )
    _stale_agent_env(monkeypatch)
    live.outside()

    result = live.repair(inert)

    assert result["rebuilt"] is True
    assert "window: rebuilt for stale agent environment" in result["actions"]
    assert any(
        action.startswith("window: deferred driver switch superseded")
        and "still deferred" not in action
        for action in result["actions"]
    )
    assert _marker(live.store, live.record["id"]) is None
    assert live.frame.windows()[live.record["id"]] != live.window


def test_successful_outside_switch_retires_the_deferred_marker(live, monkeypatch, capsys):
    """A deferred switch, then a successful retry from outside: the marker must go,
    or the next ordinary repair would rebuild the healthy window again."""
    inert = _inert_codex_registry(monkeypatch)
    switch = [
        *live.base,
        "switch-driver",
        f"--session-id={live.record['id']}",
        "--driver=codex",
        f"--tmux-socket={live.socket}",
    ]
    live.inside("agent")
    assert main(switch) == 0
    assert json.loads(capsys.readouterr().out)["rebuild"]["deferred"] is True
    assert _marker(live.store, live.record["id"])["requested_driver"] == "codex"

    live.outside()
    assert main(switch) == 0
    retried = json.loads(capsys.readouterr().out)
    assert retried["rebuild"]["rebuilt"] is True
    assert _marker(live.store, live.record["id"]) is None
    replacement = live.frame.windows()[live.record["id"]]
    assert replacement != live.window

    again = live.repair(inert)
    assert again["rebuilt"] is False
    assert not any(action.startswith("window: rebuilt") for action in again["actions"])
    assert live.frame.windows()[live.record["id"]] == replacement
    assert _marker(live.store, live.record["id"]) is None


def test_successful_force_rebuild_retires_the_deferred_marker(live, capsys):
    SessionRepair.mark_deferred_rebuild(
        live.store, live.store.find_session(live.record["id"]), reason="earlier", op_id="op1"
    )
    live.outside()

    assert main(
        [
            *live.base,
            "force-rebuild",
            f"--session-id={live.record['id']}",
            f"--tmux-socket={live.socket}",
        ]
    ) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["rebuilt"] is True
    assert _marker(live.store, live.record["id"]) is None
    assert live.frame.windows()[live.record["id"]] != live.window


def test_superseded_driver_switch_clears_the_marker_without_rebuilding(live, monkeypatch):
    """The user switched back before an outside repair ran: the record names the
    driver the window already runs, so the marker is just retired."""
    inert = _inert_codex_registry(monkeypatch)
    SessionRepair.mark_deferred_rebuild(
        live.store,
        live.store.find_session(live.record["id"]),
        reason="driver-switch",
        op_id="op1",
        requested_driver="codex",
    )
    live.outside()

    result = live.repair(inert)

    assert result["rebuilt"] is False
    assert (
        "window: deferred driver switch superseded (requested codex, record now runs term)"
        in result["actions"]
    )
    assert _marker(live.store, live.record["id"]) is None
    assert live.frame.windows()[live.record["id"]] == live.window


def test_driver_switch_marker_never_rebuilds_from_inside_or_unknown(live, monkeypatch):
    inert = _inert_codex_registry(monkeypatch)
    record = live.store.find_session(live.record["id"])
    record["driver"] = inert.get("codex").resolve(
        name=record["name"], working_dir=record["working_dir"], conversation_reference=None
    )
    live.store.write("sessions", record["id"], record)
    SessionRepair.mark_deferred_rebuild(
        live.store, record, reason="driver-switch", op_id="op1", requested_driver="codex"
    )
    roles = live.frame.role_panes(live.record["id"])

    live.identity(pane=roles["agent"], marker=None, tmux=None)  # unknown location
    unknown = live.repair(inert)
    assert unknown["rebuilt"] is False
    assert _marker(live.store, live.record["id"])["requested_driver"] == "codex"
    assert live.frame.windows()[live.record["id"]] == live.window

    live.inside("agent")
    inside = live.repair(inert)
    assert inside["rebuilt"] is False
    assert _marker(live.store, live.record["id"])["requested_driver"] == "codex"
    assert live.frame.windows()[live.record["id"]] == live.window


# -- repair log -------------------------------------------------------------------------


def test_repair_log_keeps_only_the_newest_fifty_entries(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    for index in range(60):
        SessionRepair.append_repair_log(
            store, "session-1", {"at": f"t{index:02d}", "stage": "skipped", "op_id": str(index)}
        )

    document = store.read("repairs", "session-1")
    assert document["session_id"] == "session-1"
    assert len(document["entries"]) == SessionRepair.REPAIR_LOG_LIMIT == 50
    assert document["entries"][0]["at"] == "t10"
    assert document["entries"][-1]["at"] == "t59"


def test_repair_log_append_rides_an_already_held_mutation_lock(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    assert store.mutation_lock_held() is False
    with store.mutation_lock():
        assert store.mutation_lock_held() is True
        # A nested entry must not deadlock on the lock this thread already holds.
        SessionRepair.append_repair_log(store, "s", {"at": "t0", "stage": "skipped"})
        with store.mutation_lock():
            assert store.mutation_lock_held() is True
        assert store.mutation_lock_held() is True
    assert store.mutation_lock_held() is False
    assert len(store.read("repairs", "s")["entries"]) == 1


def test_mutation_lock_is_owned_per_thread_and_orders_contending_writes(tmp_path):
    """Thread B must not ride thread A's lock: its append happens strictly after
    A's context exits, and A's nested append still rides A's own lock."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    a_inside = threading.Event()
    b_started = threading.Event()
    release_a = threading.Event()
    order: list[str] = []
    errors: list[BaseException] = []

    def thread_a():
        try:
            with store.mutation_lock():
                assert store.mutation_lock_held() is True
                SessionRepair.append_repair_log(store, "s", {"at": "a-nested", "stage": "skipped"})
                order.append("a-nested")
                a_inside.set()
                assert b_started.wait(5)
                assert release_a.wait(5)
                time.sleep(0.2)  # B must still be waiting on A here
                order.append("a-exit")
        except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
            errors.append(exc)

    def thread_b():
        try:
            assert a_inside.wait(5)
            b_started.set()
            assert store.mutation_lock_held() is False  # A's ownership is not B's
            with store.mutation_lock():
                assert store.mutation_lock_held() is True
                order.append("b-enter")
                SessionRepair.append_repair_log(store, "s", {"at": "b", "stage": "skipped"})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    a = threading.Thread(target=thread_a)
    b = threading.Thread(target=thread_b)
    a.start()
    b.start()
    assert b_started.wait(5)
    time.sleep(0.1)
    assert "b-enter" not in order  # B is blocked while A owns the lock
    release_a.set()
    a.join(10)
    b.join(10)

    assert not errors, errors
    assert order == ["a-nested", "a-exit", "b-enter"]
    assert [entry["at"] for entry in store.read("repairs", "s")["entries"]] == ["a-nested", "b"]
    assert store.mutation_lock_held() is False


def _third_party_flock_attempt(lock_path) -> str:
    """Try a non-blocking exclusive flock from a fresh process; 'blocked' or 'acquired'."""
    code = (
        "import fcntl, sys\n"
        f"handle = open({str(lock_path)!r}, 'a+')\n"
        "try:\n"
        "    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    print('acquired')\n"
        "except OSError:\n"
        "    print('blocked')\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    ).stdout.strip()


def _wait_child(pid: int, timeout: float = 10.0) -> int | None:
    """Reap a forked child, bounded by the child's own exit (or the timeout)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.02)
    os.kill(pid, 9)
    os.waitpid(pid, 0)
    return None


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
def test_forked_child_leaving_the_parents_lock_context_does_not_release_it(tmp_path):
    """flock(2): the lock belongs to the open file description and is released
    only when EVERY fd referring to it is closed. The child closes its copy on
    the way out of the inherited context and must not LOCK_UN."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    lock_path = store.workspace_dir / ".mutation.lock"
    read_fd, write_fd = os.pipe()

    def child_leaves_inherited_context() -> None:
        # Unwinding through the parent's `with` runs the context exit in the
        # child; it must notice it is not the owner and leave the flock alone.
        try:
            with store.mutation_lock():
                assert _third_party_flock_attempt(lock_path) == "blocked"
                pid = os.fork()
                if pid == 0:
                    os.close(read_fd)
                    raise _LeaveContext()
                os.close(write_fd)
                assert _wait_child(pid) == 0
                assert os.read(read_fd, 8) == b"left"
                assert store.mutation_lock_held() is True
                # The child has come and gone: the parent must still hold it.
                assert _third_party_flock_attempt(lock_path) == "blocked"
        except _LeaveContext:
            # Only the child gets here, now outside the inherited context.
            os.write(write_fd, b"left")
            os._exit(0)

    child_leaves_inherited_context()
    os.close(read_fd)
    assert _third_party_flock_attempt(lock_path) == "acquired"


class _LeaveContext(Exception):
    """Raised inside a forked child to unwind out of an inherited `with` block."""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
def test_child_forked_while_a_sibling_thread_holds_the_guard_can_lock(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    store._lock_state(str(store.workspace_dir / ".mutation.lock"))  # table populated
    holding = threading.Event()
    release = threading.Event()

    def hold_guard():
        with StateStore._LOCKS_GUARD:
            holding.set()
            release.wait(10)

    sibling = threading.Thread(target=hold_guard, daemon=True)
    sibling.start()
    assert holding.wait(5)
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            with store.mutation_lock():
                os.write(write_fd, b"locked")
        except BaseException as exc:  # noqa: BLE001 - reported to the parent
            os.write(write_fd, f"error:{exc!r}".encode()[:63])
        finally:
            os._exit(0)
    os.close(write_fd)
    try:
        exit_code = _wait_child(pid, timeout=10.0)
        report = os.read(read_fd, 64).decode()
    finally:
        os.close(read_fd)
        release.set()
        sibling.join(5)

    assert exit_code == 0, "child deadlocked or crashed on the inherited guard"
    assert report == "locked"
    # The parent's own bookkeeping is untouched by the child's reset.
    with store.mutation_lock():
        assert store.mutation_lock_held() is True


def test_mutation_lock_non_blocking_refuses_another_threads_hold(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    held = threading.Event()
    release = threading.Event()
    outcome: list[str] = []

    def holder():
        with store.mutation_lock():
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(5)
    try:
        with store.mutation_lock(blocking=False):
            outcome.append("entered")
    except StateError as exc:
        outcome.append(f"refused: {exc}")
    finally:
        release.set()
        thread.join(5)

    assert outcome and outcome[0].startswith("refused:")
    with store.mutation_lock(blocking=False):
        outcome.append("entered after release")
    assert outcome[-1] == "entered after release"


def test_an_unreadable_process_table_is_not_an_invitation_to_rebuild(live, monkeypatch):
    """The hazard cross-model review found in the rule above.

    A caller inside a pane can lose both tmux variables (`env -i`, a launcher
    that scrubs its environment). What normally catches it is the kernel: an
    ancestor is the pane's own process. But if `ps` cannot be read at all, that
    check answers "cannot tell" — and if the environment were allowed to decide
    on its own, the caller would be judged outside and the rebuild would kill
    the window it is running in.

    So the environment only gets a vote when the kernel evidence was READ and
    merely silent about the terminal. Nothing observed means nothing concluded.
    """
    roles = live.frame.role_panes(live.record["id"])
    pids_before = __pane_pids(live.frame, roles)
    live.identity(pane=None, marker=live.socket, tmux=None)
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: None)

    assert live.frame._pane_membership() == (None, False)
    assert live.frame.caller_in_no_pane() is None
    assert live.frame.caller_location(live.window) is None
    assert live.frame.rebuild(live.record)["reason"] == "caller-location-unknown"
    assert _window_ids(live.frame) == [live.window]
    assert __pane_pids(live.frame, roles) == pids_before


def test_a_readable_table_with_no_terminal_still_settles_it(live, monkeypatch):
    """The other side of that line, which is the shape the fix exists for.

    An agent harness runs its commands on a pipe, so nothing in the ancestry
    has a controlling terminal. The panes listed, the ancestry read, and no
    ancestor is a pane's own process: that is a full reading whose only gap is
    the terminal, and with neither tmux variable present the caller is in no
    pane.
    """
    live.identity(pane=None, marker=live.socket, tmux=None)
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: ([os.getpid()], None))

    assert live.frame._pane_membership() == (None, True)
    assert live.frame.caller_in_no_pane() is True
    assert live.frame.caller_location(live.window) is False


def test_a_caller_still_writing_into_a_pane_is_not_outside_it(live, monkeypatch):
    """A detached child keeps the pane's terminal on its own descriptors.

    Found in review, reproduced there with a real pty and a double fork: such a
    process has no controlling terminal and no pane in its ancestry (it was
    reparented), so the two readings the guard had both came back silent — and
    with its tmux variables cleared the environment rule would call it outside
    and let the rebuild kill the window it is still printing into.

    `os.ttyname` on our own descriptors cannot be inherited the way an
    environment variable can, so it settles this. An agent harness runs its
    commands on pipes, which is why the shape the rule exists for is unaffected
    (the test above it).
    """
    roles = live.frame.role_panes(live.record["id"])
    pane_tty = live.frame.pane_tty(roles["agent"])
    assert pane_tty.startswith("/dev/")
    live.identity(pane=None, marker=live.socket, tmux=None)
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: ([os.getpid()], None))
    monkeypatch.setattr(os, "ttyname", lambda fd: pane_tty if fd == 1 else "/dev/null")

    assert live.frame._pane_membership() == (False, True)
    assert live.frame.caller_in_no_pane() is False
    assert live.frame.caller_location(live.window) is None
    assert live.frame.rebuild(live.record)["reason"] == "caller-location-unknown"


def test_a_pane_held_on_stderr_counts_even_with_another_terminal(live, monkeypatch):
    """Found in review round 3: the own-descriptor check ran only when the
    ancestry had no controlling terminal at all. A helper can have a different
    controlling terminal while still holding the target pane on stderr, and that
    combination was read as outside."""
    roles = live.frame.role_panes(live.record["id"])
    pane_tty = live.frame.pane_tty(roles["agent"])
    assert pane_tty.startswith("/dev/")
    live.identity(pane=None, marker=live.socket, tmux=None)
    monkeypatch.setattr(
        Frame, "caller_ancestry", lambda self: ([os.getpid()], "/dev/pts/999")
    )
    monkeypatch.setattr(os, "ttyname", lambda fd: pane_tty if fd == 2 else "/dev/null")

    assert live.frame._pane_membership() == (False, True)
    assert live.frame.caller_in_no_pane() is False
    assert live.frame.rebuild(live.record)["reason"] == "caller-location-unknown"


def test_a_pane_terminal_on_a_high_descriptor_still_counts(live, monkeypatch):
    """Found in review round 4, reproduced there with a real pty on fd 4.

    A helper can have pipes on its standard streams and the pane's terminal on
    any descriptor above them. Checking only 0-2 read that as outside and
    authorized a rebuild of the window it was writing into.
    """
    roles = live.frame.role_panes(live.record["id"])
    pane_tty = live.frame.pane_tty(roles["agent"])
    assert pane_tty.startswith("/dev/")
    live.identity(pane=None, marker=live.socket, tmux=None)
    monkeypatch.setattr(Frame, "caller_ancestry", lambda self: ([os.getpid()], None))
    monkeypatch.setattr(
        os, "ttyname", lambda fd: pane_tty if fd == 4 else (_ for _ in ()).throw(OSError)
    )

    assert live.frame._pane_membership() == (False, True)
    assert live.frame.caller_in_no_pane() is False
    assert live.frame.rebuild(live.record)["reason"] == "caller-location-unknown"
