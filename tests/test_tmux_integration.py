from __future__ import annotations

import datetime
import os
import shlex
import signal
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from hive_ide import __version__
from hive_ide.cli import main
from hive_ide.drivers import bundled_drivers
from hive_ide.frame import Frame
from hive_ide.layout import IdeLayout
from hive_ide.store import StateStore

from conftest import tmux_wait_budget


pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is unavailable")


def _processes_referencing(path) -> list[int]:
    needle = str(path).encode()
    pids: list[int] = []
    try:
        entries = list(os.scandir("/proc"))
    except FileNotFoundError:
        entries = []
    if entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == os.getpid():
                continue
            try:
                with open(os.path.join(entry.path, "cmdline"), "rb") as handle:
                    cmdline = handle.read()
            except OSError:
                continue
            if needle in cmdline:
                pids.append(pid)
        return pids

    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    needle_text = str(path)
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid == os.getpid():
            continue
        if needle_text in parts[1]:
            pids.append(pid)
    return pids


def _tmux_sockets_referencing(path) -> set[str]:
    try:
        result = subprocess.run(
            ["pgrep", "-af", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return set()
    sockets: set[str] = set()
    for line in result.stdout.splitlines():
        if "tmux -L " not in line:
            continue
        tokens = line.split()
        for index, token in enumerate(tokens[:-1]):
            if token == "-L" and tokens[index + 1].startswith("hive-ide-"):
                sockets.add(tokens[index + 1])
    return sockets


@pytest.fixture(autouse=True)
def _cleanup_tmux_test_processes(tmp_path):
    """Real tmux tests must not leave sidebar/agent loops under pytest tmp dirs.

    `kill-server` handles the happy path. This finalizer is the backstop for assertion
    failures, interrupted release gates, and children that outlive their tmux server.
    It is scoped to the current test's tmp_path so live IDE sessions are never touched.
    """
    yield
    for socket in _tmux_sockets_referencing(tmp_path):
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    time.sleep(0.2)
    pids = _processes_referencing(tmp_path)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if pids:
        time.sleep(0.2)
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _source() -> dict:
    return {
        "kind": "stable",
        "interpreter": sys.executable,
        "version": __version__,
    }


def _pane_rows(frame: Frame, window_id: str) -> list[tuple[str, str, str, str]]:
    result = frame.tmux(
        [
            "list-panes",
            "-t",
            window_id,
            "-F",
            "#{pane_index}\t#{@hive_ide_pane}\t#{pane_dead}\t#{pane_start_command}",
        ]
    )
    assert result.returncode == 0, result.stderr
    return [tuple(line.split("\t", 3)) for line in result.stdout.splitlines()]


def _git(directory, *args):
    return subprocess.run(
        ["git", "-C", str(directory), *args],
        capture_output=True,
        check=True,
        text=True,
    )


def test_processes_referencing_falls_back_to_ps_without_proc(tmp_path, monkeypatch):
    def missing_proc(_path):
        raise FileNotFoundError

    def fake_run(args, **kwargs):
        assert args == ["ps", "-axo", "pid=,command="]
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=(
                f" 123 python -m hive_ide.sidebar {tmp_path}\n"
                f" {os.getpid()} python -m pytest {tmp_path}\n"
                " 456 python -m hive_ide.sidebar /elsewhere\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(os, "scandir", missing_proc)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert _processes_referencing(tmp_path) == [123]


def test_linked_checkout_status_reaches_the_live_sidebar(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    repo = tmp_path / "repo"
    linked = tmp_path / "linked"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    (repo / "tracked.txt").write_text("clean\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "worktree", "add", "-b", "feature/status", str(linked))

    store = StateStore(tmp_path / "state", repo)
    driver = bundled_drivers()["term"]
    record = store.create_session(
        name="FEATURE",
        working_dir=linked,
        source=_source(),
        driver=driver.resolve(
            name="FEATURE",
            working_dir=str(linked),
            conversation_reference=None,
        ),
    )
    frame = Frame(
        store,
        socket=f"hive-ide-test-{os.getpid()}-{uuid.uuid4().hex[:8]}",
    )
    try:
        frame.open(no_attach=True)
        window = frame.windows()[record["id"]]
        frame.tmux(["resize-window", "-t", window, "-x", "180", "-y", "40"])
        frame.tmux(["resize-pane", "-t", f"{window}.0", "-x", "24"])
        frame.tmux(["resize-pane", "-t", f"{window}.2", "-x", "86"])
        time.sleep(1.7)
        captured = frame.tmux(["capture-pane", "-p", "-e", "-t", f"{window}.0"])
        assert captured.returncode == 0, captured.stderr
        assert "🚢" in captured.stdout
    finally:
        frame.tmux(["kill-server"])


def test_real_tmux_lifecycle_is_id_targeted_and_three_paned(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.delenv("HIVE_IDE_HOST_NAME", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.setenv("HOSTNAME", "workstation")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["term"]
    records = [
        store.create_session(
            name=name,
            working_dir=workspace,
            source=_source(),
            driver=driver.resolve(
                name=name,
                working_dir=str(workspace),
                conversation_reference=None,
            ),
        )
        for name in ("ALPHA", "BETA")
    ]
    alpha, beta = records
    socket = f"hive-ide-test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    frame = Frame(store, socket=socket)
    base = [
        "--state-home",
        str(store.home),
        "--workspace-key",
        store.workspace_key,
    ]

    # `store.list` orders sessions by `last_active` DESCENDING and falls back to
    # the name only on a tie, and `utc_now()` has one-second resolution. These
    # two were created microseconds apart, so they tie whenever the pair lands
    # inside one second and do not when it straddles a boundary - on which runs
    # BETA, the later one, is built first and the assertion below flips. Pinning
    # them equal lets the documented name order decide, deterministically.
    for record in records:
        stored = store.read("sessions", record["id"])
        stored["last_active"] = "2026-01-01T00:00:00+00:00"
        store.write("sessions", record["id"], stored)

    try:
        opened = frame.open(no_attach=True)
        assert opened["built"] == [alpha["id"], beta["id"]]
        windows = frame.windows()
        assert set(windows) == {alpha["id"], beta["id"]}
        hooks = frame.tmux(["show-hooks", "-t", frame.target]).stdout
        assert "client-resized" in hooks
        assert "client-attached" in hooks
        # Both hooked again since 1.0.117, as the ELECTION only. `client-focus-in`
        # was removed in 1.0.86 for running a full relayout on every alt-tab;
        # without the pair, a frame whose controller is a stale narrow client
        # cannot be recovered by coming back to the wide one, which fires no other
        # hook -- and focus alone does not reach a terminal that reports no focus.
        for hook in ("client-focus-in", "client-active"):
            line = next(
                (row for row in hooks.splitlines() if row.startswith(hook)), ""
            )
            assert "-m hive_ide.clients" in line, f"{hook} does not elect: {line!r}"
            assert "--relayout-on-change" in line
            assert "-m hive_ide.relayout" not in line, (
                f"{hook} relays out unconditionally again: {line!r}"
            )
        # `after-select-pane` is INSTALLED again, deliberately, and narrowly: it
        # re-zooms a mobile frame when focus moves, because every path that is not
        # a key (a tap, `ide_nav`, a driver launch, a modal handing focus back)
        # goes through a plain `select-pane` and tmux drops the zoom on it. It was
        # banned when an older one ran a relayout and stormed, so the ban is kept
        # exactly there: this hook may resize the pane and nothing else.
        select_pane_hook = next(
            (row for row in hooks.splitlines() if row.startswith("after-select-pane")),
            "",
        )
        assert "resize-pane -Z" in select_pane_hook, select_pane_hook
        assert "-m hive_ide.relayout" not in select_pane_hook, (
            f"the select-pane hook relays out again: {select_pane_hook!r}"
        )
        assert "run-shell" not in select_pane_hook, (
            f"the select-pane hook spawns a module again: {select_pane_hook!r}"
        )
        assert "window_zoomed_flag" in select_pane_hook, (
            f"unguarded `-Z` toggles the zoom off again: {select_pane_hook!r}"
        )
        assert "session-window-changed" in hooks
        client_resized = next(
            line for line in hooks.splitlines() if line.startswith("client-resized")
        )
        assert "run-shell -b" in client_resized
        assert "-m hive_ide.relayout" in client_resized
        assert "--client-width" in client_resized
        assert "#{window_width}" in client_resized
        assert "--client-height" in client_resized
        assert "#{window_height}" in client_resized
        assert "--window-id" in client_resized
        assert "#{window_id}" in client_resized
        assert "run-shell -b" in hooks
        assert "--client-width" in hooks
        assert "#{window_width}" in hooks
        assert "#{window_height}" in hooks
        assert "--window-id" in hooks
        assert "#{window_id}" in hooks
        assert "--client-width '\"'\"'#{client_width}" not in hooks
        assert "--client-height '\"'\"'#{client_height}" not in hooks
        assert (
            frame.tmux(["show-option", "-v", "-t", frame.target, "set-titles"]).stdout.strip()
            == "on"
        )
        assert frame.tmux(["show-option", "-gv", "window-size"]).stdout.strip() == "latest"
        assert (
            frame.tmux(
                ["show-option", "-v", "-t", frame.target, "set-titles-string"]
            ).stdout.strip()
            == "workspace workstation"
        )
        assert (
            frame.tmux(["show-option", "-gv", "set-titles-string"]).stdout.strip()
            == "workspace workstation"
        )
        keys = frame.tmux(["list-keys", "-T", "prefix"]).stdout
        root_keys = frame.tmux(["list-keys", "-T", "root"]).stdout
        for key in (" n ", " p ", " l ", " c ", " e ", " a ", " o ", " i ", " g ", " r ", " k "):
            assert key in keys
        mouse_lines = [
            line for line in root_keys.splitlines()
            if " MouseDown1Pane " in line
        ]
        assert any("select-pane -t = \\; send-keys -M" in line for line in mouse_lines)
        wheel_lines = {
            line.split()[3]: line
            for line in root_keys.splitlines()
            if " WheelUpPane " in line or " WheelDownPane " in line
        }
        # A pane that grabs the mouse still gets the event; one on the alternate
        # screen that does not (the read-only plan viewer) gets arrow keys, which
        # is the only reason its wheel scrolls at all.
        for wheel_key, arrow in (("WheelUpPane", "Up"), ("WheelDownPane", "Down")):
            line = wheel_lines[wheel_key]
            assert "#{||:#{pane_in_mode},#{mouse_any_flag}}" in line
            assert "send-keys -M" in line
            assert f"send-keys -N3 {arrow}" in line
            assert "#{alternate_on}" in line
        assert "#{@hive_ide_pane},sidebar" not in root_keys
        key_lines = {line.split()[3]: line for line in keys.splitlines() if " -T prefix " in line}
        # Each pane key SELECTS, and on a mobile window also re-asserts the zoom.
        # The zoom half is IDEMPOTENT (`if -F` on the zoom flag, never a bare
        # toggle) so it cannot fight the `after-select-pane` hook that does the
        # same job for every path that is not a key. It is needed anyway: tmux
        # fires no `after-select-pane` when the target pane is already active, so
        # without it, pressing a pane's own key after a manual `prefix z` left a
        # phone unzoomed. The width is tested by the SHELL — `#{<:` compared it as
        # text and was false on every phone-sized client.
        for key_name, pane_index in (("l", ".0"), ("c", ".1"), ("e", ".2")):
            line = key_lines.get(key_name, "")
            assert f"select-pane -t {pane_index}" in line, line
            assert "@hive_ide_mobile" in line, (
                f"the key no longer consults the frame's mobile flag: {line}"
            )
            assert "window_zoomed_flag" in line, f"zoom is a bare toggle again: {line}"
            assert "#{<:" not in line, line
        for key in ("a", "o", "i", "k", "x"):
            assert "run-shell -b" in key_lines[key]
        assert "run-shell -b" in key_lines["g"]
        assert " plan " in key_lines["g"]
        assert ">/dev/null 2>&1" in key_lines["g"]
        assert "hive_ide.popup --kind agent" in keys
        assert "hive_ide.popup --kind options" in keys
        assert "hive_ide.popup --kind card" in keys
        assert "hive_ide.popup --kind keys" in keys
        assert "hive_ide.popup --kind error" in keys
        # An install has to be able to reach a RUNNING server's bindings, which
        # is what 1.0.111 could not do: bind_keys stamps the build it bound, and
        # ensure_key_bindings stands down on a match and re-binds on a mismatch.
        stamp = ["show-option", "-gv", "@hive_ide_bound_version"]
        assert frame.tmux(stamp).stdout.strip() == __version__
        assert frame.ensure_key_bindings() is False
        frame.tmux(["set-option", "-g", "@hive_ide_bound_version", "0.0.1"])
        assert frame.ensure_key_bindings() is True
        assert frame.tmux(stamp).stdout.strip() == __version__
        inherited_prefix = frame.tmux(["show-option", "-gv", "prefix"]).stdout.strip()
        frame.settings["keys"] = {
            "prefix": "C-z",
            "bindings": {"next": "N"},
        }
        frame.bind_keys()
        assert frame.tmux(["show-option", "-gv", "prefix"]).stdout.strip() == "C-z"
        changed_keys = frame.tmux(["list-keys", "-T", "prefix"]).stdout
        assert " -T prefix N " in changed_keys
        assert " -T prefix n " not in changed_keys
        frame.settings["keys"] = {"prefix": None, "bindings": {"next": "n"}}
        frame.bind_keys()
        assert (
            frame.tmux(["show-option", "-gv", "prefix"]).stdout.strip()
            == inherited_prefix
        )

        for window_id in windows.values():
            rows = _pane_rows(frame, window_id)
            assert [(index, role, dead) for index, role, dead, _ in rows] == [
                ("0", "sidebar", "0"),
                ("1", "agent", "0"),
                ("2", "plan", "0"),
            ]
            assert f"{sys.executable} -m hive_ide.sidebar" in rows[0][3]
            assert all("unset NO_COLOR;" in row[3] for row in rows)

        frame.tmux(["set-environment", "-g", "NO_COLOR", "1"])
        frame.tmux(["set-option", "-g", "status-format[1]", "diagnostic"])
        frame.tmux(["set-option", "-g", "status-format[2]", "diagnostic"])
        frame.bind_keys()
        assert frame.tmux(["show-environment", "-g", "NO_COLOR"]).returncode != 0
        status_rows = frame.tmux(
            ["show-options", "-g", "status-format"]
        ).stdout.splitlines()
        assert len(status_rows) == 1
        assert status_rows[0].startswith("status-format[0] ")

        alpha_window = windows[alpha["id"]]
        beta_window = windows[beta["id"]]
        frame.tmux(["select-window", "-t", beta_window])
        frame.open(no_attach=True)
        active = frame.tmux(
            ["display-message", "-p", "-t", frame.target, "#{window_id}"]
        ).stdout.strip()
        assert active == beta_window
        frame.tmux(["select-window", "-t", alpha_window])
        frame.tmux(["resize-window", "-t", alpha_window, "-x", "180", "-y", "40"])
        frame.tmux(["swap-pane", "-s", f"{alpha_window}.0", "-t", f"{alpha_window}.1"])
        swapped = _pane_rows(frame, alpha_window)
        assert [(index, role) for index, role, _, _ in swapped] == [
            ("0", "agent"),
            ("1", "sidebar"),
            ("2", "plan"),
        ]
        assert main(
            [
                *base,
                "relayout",
                f"--tmux-socket={socket}",
                "--mode=snap",
            ]
        ) == 0
        repaired = _pane_rows(frame, alpha_window)
        assert [(index, role) for index, role, _, _ in repaired] == [
            ("0", "sidebar"),
            ("1", "agent"),
            ("2", "plan"),
        ]
        widths = frame.tmux(
            [
                "list-panes",
                "-t",
                alpha_window,
                "-F",
                "#{pane_width}",
            ]
        ).stdout.splitlines()
        assert widths[0] == str(Frame.SIDEBAR_W)
        assert widths[2] == str(IdeLayout.plan_width(180))
        beta_geometry = frame.tmux(
            [
                "display-message",
                "-p",
                "-t",
                beta_window,
                "#{window_width}x#{window_height}:#{window_zoomed_flag}",
            ]
        ).stdout.strip()
        assert beta_geometry == "180x40:0"
        alpha["name"] = "ALPHA RENAMED"
        store.write("sessions", alpha["id"], alpha)
        assert frame.rename(alpha["id"], alpha["name"])
        assert frame.windows()[alpha["id"]] == alpha_window
        renamed = frame.tmux(
            ["display-message", "-p", "-t", alpha_window, "#{window_name}"]
        )
        assert renamed.stdout.strip() == "ALPHA RENAMED"
        agent_pane = frame.role_panes(alpha["id"])["agent"]
        agent_title = frame.tmux(
            ["display-message", "-p", "-t", agent_pane, "#{@hive_ide_title}|#{pane_title}"]
        )
        assert agent_title.stdout.strip() == "ALPHA RENAMED|ALPHA RENAMED"

        plan_file = workspace / "alpha-plan.md"
        plan_file.write_text("# Alpha Plan\n", encoding="utf-8")
        plan_pane = frame.role_panes(alpha["id"])["plan"]

        def plan_title() -> str:
            return frame.tmux(
                ["display-message", "-p", "-t", plan_pane, "#{@hive_ide_title}"]
            ).stdout.strip()

        plan_args = [*base, "plan-set", f"--session-id={alpha['id']}"]
        assert main(
            [*plan_args, f"--path={plan_file}", f"--tmux-socket={socket}"]
        ) == 0
        assert plan_title() == "Alpha Plan"
        assert main([*plan_args, "--clear", f"--tmux-socket={socket}"]) == 0
        assert plan_title() == "No plan"
        alpha = store.find_session(alpha["id"])

        moved = tmp_path / "moved"
        moved.mkdir()
        alpha_index = frame.tmux(
            ["display-message", "-p", "-t", alpha_window, "#{window_index}"]
        ).stdout.strip()
        assert main(
            [
                *base,
                "working-dir-set",
                f"--session-id={alpha['id']}",
                f"--working-dir={moved}",
                f"--tmux-socket={socket}",
            ]
        ) == 0
        rebuilt = frame.windows()
        assert rebuilt[alpha["id"]] == alpha_window
        assert rebuilt[beta["id"]] == beta_window
        assert (
            frame.tmux(
                ["display-message", "-p", "-t", alpha_window, "#{window_index}"]
            ).stdout.strip()
            == alpha_index
        )

        assert main(
            [
                *base,
                "force-rebuild",
                f"--session-id={alpha['id']}",
                f"--tmux-socket={socket}",
            ]
        ) == 0
        rebuilt_again = frame.windows()
        assert rebuilt_again[alpha["id"]] != alpha_window
        assert rebuilt_again[beta["id"]] == beta_window
        assert (
            frame.tmux(
                [
                    "display-message",
                    "-p",
                    "-t",
                    rebuilt_again[alpha["id"]],
                    "#{window_index}",
                ]
            ).stdout.strip()
            == alpha_index
        )
        assert main(
            [
                *base,
                "relayout",
                f"--tmux-socket={socket}",
                "--mode=snap",
            ]
        ) == 0

        archived = store.archive_session(alpha["id"])
        assert frame.close(alpha["id"])
        assert set(frame.windows()) == {beta["id"]}
        assert archived["id"] == alpha["id"]

        resumed = store.resume_session(alpha["id"])
        assert frame.ensure(resumed)
        assert set(frame.windows()) == {alpha["id"], beta["id"]}
        assert resumed["id"] == alpha["id"]
        assert store.path("sessions", alpha["id"]).is_file()
        assert not store.path("archive", alpha["id"]).exists()
    finally:
        frame.tmux(["kill-server"])


def test_open_isolates_and_reports_a_missing_session_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    missing = tmp_path / "removed-worktree"
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["term"]
    healthy = store.create_session(
        name="HEALTHY",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="HEALTHY",
            working_dir=str(workspace),
            conversation_reference=None,
        ),
    )
    stale = store.create_session(
        name="STALE",
        working_dir=missing,
        source=_source(),
        driver=driver.resolve(
            name="STALE",
            working_dir=str(missing),
            conversation_reference=None,
        ),
    )
    frame = Frame(
        store,
        socket=f"hive-ide-test-{os.getpid()}-{uuid.uuid4().hex[:8]}",
    )

    try:
        opened = frame.open(no_attach=True)
        assert opened["built"] == [healthy["id"]]
        assert opened["windows"] == 1
        assert opened["failed"] == [
            {
                "session_id": stale["id"],
                "name": "STALE",
                "error": f"Session working directory does not exist: {missing}",
            }
        ]
        assert set(frame.windows()) == {healthy["id"]}
        error = store.read("errors", stale["id"])
        assert error is not None
        assert error["component"] == "frame:open"
        assert error["retryable"] is True

        missing.mkdir()
        reopened = frame.open(no_attach=True)
        assert reopened["built"] == [stale["id"]]
        assert reopened["failed"] == []
        assert reopened["windows"] == 2
        assert store.read("errors", stale["id"]) is None
    finally:
        frame.tmux(["kill-server"])


_SHELL_COMMANDS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish"})


def _renderer_pids(pane_pid: str) -> set[str] | None:
    """The sidebar renderers running under this keep-alive, by pid.

    `_sidebar_running` answers "is one running", and that is not what the
    blank-pane test means. It means "did the keep-alive start one during the
    measurement" — and a renderer left over from the setup phase answers the
    first question wrongly while saying nothing about the second. Comparing pids
    across the measurement answers it directly: a renderer that was already there
    is not evidence of a paint, and a NEW pid is.
    """
    try:
        kids = subprocess.run(
            ["pgrep", "-P", pane_pid], capture_output=True, text=True, timeout=5
        )
        if kids.returncode not in (0, 1):
            return None
        pids = [k for k in kids.stdout.split() if k.isdigit()]
        if not pids:
            return set()
        listing = subprocess.run(
            ["ps", "-ww", "-p", ",".join(pids), "-o", "pid=,comm=,args="],
            capture_output=True, text=True, timeout=5,
        )
        if listing.returncode not in (0, 1):
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    found = set()
    for line in listing.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        pid, comm, args = parts
        # The same three discriminators `_sidebar_running` uses, for the same
        # reason: the keep-alive's own subshells inherit its argv verbatim.
        if "python" not in comm:
            continue
        if "window_active" in args:
            continue
        if "hive_ide.sidebar" not in args:
            continue
        found.add(pid)
    return found


def _pane_census(frame, window_id: str) -> str:
    """Who is who in this window, at the moment it matters.

    The assertion below has twice failed on CI with a freeze that was present in
    both the file system and the keep-alive's own command, while a renderer ran
    under the pid it was watching — which cannot happen if that pid is the pane
    the freeze was built for. So the remaining question is identity: whether
    `{window}.0` is still the pane this test thinks it is after
    `relayout --mode=adopt` re-sorts panes on the very hook under test, and
    whether the keep-alive being watched belongs to the same session as the
    renderer found under it.
    """
    rows = frame.tmux([
        "list-panes", "-t", window_id, "-F",
        "#{pane_index} #{pane_id} #{pane_pid} role=#{@hive_ide_pane} "
        "session=#{@hive_ide_session_id}",
    ]).stdout.strip()
    return rows or "(no panes listed)"


def _keepalive_diagnosis(
    pane_pid: str,
    freeze: Path | None = None,
    frame=None,
    window_id: str | None = None,
    expected_session: str | None = None,
) -> str:
    """What a failure of the frozen-keep-alive assertion needs to say.

    "assert True is False" names neither the process that was running nor the
    command its parent was built with — and the difference between "the freeze
    did not hold" and "a renderer started for another reason" is exactly which of
    those it is. Reconstructing that by hand cost an afternoon.
    """
    try:
        parent = subprocess.run(
            ["ps", "-ww", "-p", pane_pid, "-o", "args="],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        kids = subprocess.run(
            ["pgrep", "-P", pane_pid], capture_output=True, text=True, timeout=5
        ).stdout.split()
        argv = subprocess.run(
            ["ps", "-ww", "-p", ",".join(kids), "-o", "pid=,comm=,args="],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip() if kids else "(no children)"
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        return f"could not diagnose pid {pane_pid}: {exc!r}"
    present = "not checked" if freeze is None else freeze.exists()
    # WHEN, not just what. The two remaining explanations are "a renderer from
    # before the freeze never exited and the setup's wait was fooled" and "the
    # loop rendered while the freeze was in place". Their difference is entirely
    # in whether the renderer is older than the freeze file.
    def _started(pid: str) -> str:
        try:
            return subprocess.run(
                ["ps", "-o", "lstart=", "-p", pid],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip() or "(gone)"
        except (OSError, subprocess.SubprocessError):
            return "(unreadable)"

    kid_times = []
    try:
        for kid in subprocess.run(
            ["pgrep", "-P", pane_pid], capture_output=True, text=True, timeout=5
        ).stdout.split():
            kid_times.append(f"{kid} started {_started(kid)}")
    except (OSError, subprocess.SubprocessError):
        kid_times.append("(unreadable)")
    freeze_made = (
        datetime.datetime.fromtimestamp(freeze.stat().st_mtime).strftime("%c")
        if freeze is not None and freeze.exists()
        else "(no freeze file)"
    )
    census = (
        _pane_census(frame, window_id)
        if frame is not None and window_id
        else "(not collected)"
    )
    # The keep-alive's OWN session id, untruncated, because the renderer's is
    # already visible and the comparison is the whole question.
    import re as _re
    mine = _re.search(r"--session-id (\S+)", parent)
    return (
        f"a sidebar renderer was running under keep-alive {pane_pid} at the first "
        f"fresh frame, which the freeze should have made impossible.\n"
        f"  freeze FILE exists right now: {present}\n"
        f"  freeze present in the keep-alive command: "
        f"{'freeze-keepalive' in parent}\n"
        f"  freeze file created: {freeze_made}\n"
        f"  keep-alive started:  {_started(pane_pid)}\n"
        f"  children started:    {'; '.join(kid_times) or '(none)'}\n"
        f"  expected session (BRAVO): {expected_session}\n"
        f"  keep-alive's own --session-id: "
        f"{mine.group(1) if mine else '(none in argv)'}\n"
        f"  panes in the window now:\n    "
        + census.replace("\n", "\n    ")
        + f"\n  keep-alive argv: {parent[:600]}\n"
        f"  children: {argv[:700]}"
    )


def _sidebar_running(pane_pid: str) -> bool | None:
    """Is a real `hive_ide.sidebar` process running under this keep-alive shell?

    `pgrep -P <pid> -f hive_ide.sidebar` CANNOT answer this, and answered it
    wrongly here until 2026-11-07. The keep-alive is a single `sh -c '<script>'`
    whose script text contains the sidebar command, and every subshell it forks
    inherits that argv verbatim -- so the visibility probe's own
    `(sleep 0.25; kill ...)` guard matches the pattern while no sidebar exists at
    all. That fork lives up to 250ms, once a second, so a bare pattern match is a
    coin toss weighted by machine load: it went red twice inside the release
    harness and never once in the same 922 tests run by hand.

    Three independent discriminators, any one of which would do; all three
    because this is the assertion standing between a sidebar-respawn regression
    and the fleet, and a false green here is how the blank-pane bug shipped once
    already:

      - the executable is an interpreter, not a shell;
      - the argv does not carry the visibility probe's `window_active`, which
        only the keep-alive script contains;
      - the argv still names the sidebar module.

    `Frame._sidebar_wrapper_is_stale` draws the same `window_active` distinction
    against the same confusion, which is the precedent for it.

    Reads argv through `ps`, not `/proc`: this suite runs on macOS too. `-ww` is
    load-bearing -- `ps` truncates to the terminal width, and under pytest
    `COLUMNS` is 80, which cut this very argv off mid-path before the module name
    appeared and made the positive case read as "no sidebar". `conftest.py` takes
    the same precaution for the same reason.

    None when the process table cannot be read: unknown, not "no".
    """
    try:
        children = subprocess.run(
            ["pgrep", "-P", pane_pid],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if children.returncode not in (0, 1):
        return None
    pids = [p for p in children.stdout.split() if p.isdigit()]
    if not pids:
        return False
    try:
        listing = subprocess.run(
            ["ps", "-ww", "-p", ",".join(pids), "-o", "pid=,comm=,args="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listing.returncode not in (0, 1):
        return None
    for line in listing.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 3:
            continue
        _pid, comm, args = fields
        if "hive_ide.sidebar" not in args:
            continue
        # The keep-alive script, or any subshell that inherited its argv.
        if "window_active" in args:
            continue
        if Path(comm).name in _SHELL_COMMANDS:
            continue
        return True
    return False


def _until(predicate, *, timeout: float, interval: float = 0.02):
    """Poll `predicate` until it is truthy or the deadline passes; return its last value."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


def test_switching_windows_shows_the_right_order_and_never_blanks_the_pane(
    tmp_path, monkeypatch
):
    """A window switch must leave a correct sidebar on screen, and must never show
    an empty one on the way there.

    Measured on one machine across the three implementations:

      no wake at all     blank    0ms   stale 1492ms   fresh 1504ms
      wake by respawn    blank  401ms   stale   60ms   fresh  413ms
      wake by painting   blank    0ms   stale   61ms   fresh   73ms

    The earlier version of this test asserted ONLY `stale`, and a blank pane has no
    order in it at all — so its sampling loop skipped every blank frame and scored
    the respawn as a near-perfect 60ms. Clearing the pane was the fastest possible
    way to pass it. That shipped, and the sidebar blinked empty on every switch.

    No assertion here depends on how fast the machine is. The version before this
    one told "woken" from "not woken" with a 250ms stale budget, because the only
    other thing that repaints a backgrounded sidebar is its keep-alive shell, about
    1.5s later. Machine load pushed a working wake past 250ms (259-633ms measured)
    and turned ship verify red. Instead, the keep-alive is FROZEN for BRAVO once it
    is left (its visibility probe answers "hidden" while a freeze file exists), so
    nothing but the wake hook can repaint it. The correct order arriving at all is
    then the proof of the wake; the 5s deadline is only a ceiling on "did it paint",
    not a latency promise — the promise (well under a second) is the table above.

    `blank == 0` and an unchanged pane pid pin the mechanism: painted over, not
    cleared and not respawned.
    """
    monkeypatch.setenv("SHELL", "/bin/sh")
    # The frame's hooks run `<python> -m hive_ide.<module>` as tmux-server children, and
    # a bare interpreter resolves the INSTALLED hive-ide, not this working tree. Without
    # this the test would silently grade the released package instead of the change in
    # front of it — and pass or fail for reasons that have nothing to do with it.
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parent.parent))
    freeze = tmp_path / "freeze-keepalive"
    # Patch the seam the LOOP uses. This patched `_sidebar_visible_probe`, which
    # the loop stopped calling once the probe was split so its exit status could
    # survive — so the freeze went inert, the keep-alive was built unfrozen, and
    # this test failed intermittently on a renderer it assumed impossible.
    # `test_the_builder_uses_the_visibility_seam` in test_sidebar_wake.py now
    # fails if the builder stops using this seam.
    #
    # Answer HIDDEN (rc 0, out 0), not unreadable: the loop distinguishes "not
    # current" (sleep out the backstop) from "could not read the probe" (retry in
    # a second), so failing the probe would spin at 1s and simulate the wrong
    # thing. SIGSTOPping the keep-alive instead was tried and does NOT work —
    # tmux resumes a stopped pane process immediately (verified: state T outside
    # tmux, back to S inside it), so the shell cannot be held still.
    real_capture = Frame._sidebar_visibility_capture()
    monkeypatch.setattr(
        Frame,
        "_sidebar_visibility_capture",
        staticmethod(
            lambda: f"if [ -e {shlex.quote(str(freeze))} ]; then out=0; "
                    f"else {real_capture}; fi"
        ),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["term"]

    def _make(name: str) -> dict:
        return store.create_session(
            name=name,
            working_dir=workspace,
            source=_source(),
            driver=driver.resolve(
                name=name, working_dir=str(workspace), conversation_reference=None
            ),
        )

    first = _make("ALPHA")
    second = _make("BRAVO")
    frame = Frame(store, socket=f"hive-ide-test-{os.getpid()}-{uuid.uuid4().hex[:8]}")

    def shown() -> str:
        return frame.tmux(["capture-pane", "-p", "-t", f"{win_second}.0"]).stdout

    def order_is(earlier: str, later: str) -> bool:
        text = shown()
        return earlier in text and later in text and text.index(earlier) < text.index(later)

    def laid_out() -> bool:
        """Has the frame's layout given BRAVO's sidebar its own column yet?

        `resize-window` and the window switch re-lay the frame out from tmux hooks
        that run in the background. Until they have, the sidebar pane can span the
        whole window, and a frame painted then is reflowed away when the layout
        lands — after which a sidebar that has exited cannot repaint it.
        """
        sizes = frame.tmux(
            ["display-message", "-p", "-t", f"{win_second}.0", "#{pane_width} #{window_width}"]
        ).stdout.split()
        return len(sizes) == 2 and all(v.isdigit() for v in sizes) and int(sizes[0]) < int(sizes[1])

    try:
        frame.open(no_attach=True)
        windows = frame.windows()
        win_first, win_second = windows[first["id"]], windows[second["id"]]
        for window in (win_first, win_second):
            frame.tmux(["resize-window", "-t", window, "-x", "180", "-y", "40"])

        # Setup: BRAVO is left showing a complete frame with ALPHA the most recent,
        # and its keep-alive is frozen so only the wake hook can repaint it.
        #
        # The frame a sidebar leaves behind is whatever it last painted, and its last
        # paint can race the switch away: under load it was seen to leave a frame with
        # only one of the two sessions, or none. That is the starting state, not the
        # property under test, so an unusable one is set up again (bounded) rather than
        # scored. Each attempt waits on real conditions only: painted in its laid-out
        # column, then its sidebar process gone.
        frozen = False
        for _attempt in range(5):
            freeze.unlink(missing_ok=True)
            frame.tmux(["select-window", "-t", win_second])
            assert _until(
                lambda: laid_out() and order_is("ALPHA", "BRAVO"), timeout=15.0
            ), shown()
            frame.tmux(["select-window", "-t", win_first])
            freeze.touch()
            pid_before = frame.tmux(
                ["display-message", "-p", "-t", f"{win_second}.0", "#{pane_pid}"]
            ).stdout.strip()
            assert pid_before
            # Gone AND STAYING gone. A single sampled instant of "no renderer"
            # let a stale one — or one flapping in the keep-alive's one-second
            # retry — survive into the measurement, where it read as proof that
            # the keep-alive had painted. Under load that is how this test failed
            # about one run in three locally and twice in a row on CI.
            def _settled() -> bool:
                for _ in range(4):
                    if _renderer_pids(pid_before) != set():
                        return False
                    time.sleep(0.4)
                return True

            assert _until(_settled, timeout=20.0), (
                "BRAVO's sidebar process never stayed gone after its window was "
                f"left: {_renderer_pids(pid_before)}"
            )
            renderers_before = _renderer_pids(pid_before)
            assert renderers_before == set()
            if order_is("ALPHA", "BRAVO"):
                frozen = True
                break
        assert frozen, f"BRAVO never kept a complete frame after being left: {shown()!r}"

        # BRAVO becomes the most recent while we are away, so the order must flip.
        record = store.read("sessions", second["id"])
        record["last_active"] = "2099-01-01T00:00:00+00:00"
        store.write("sessions", second["id"], record)
        assert [s["name"] for s in store.list("sessions")][0] == "BRAVO"

        # Through the shared budget, NOT a bare 5.0. This ceiling bounds how long
        # the repaint may take, and on a contended CI runner a fixed five seconds
        # measures the RUNNER, not the wake hook: macOS 3.13 failed here on
        # 2026-12-03 while macOS 3.10 passed the identical test in the same run,
        # and a re-run of the same commit went green. `tmux_wait_budget` scales by
        # run-queue pressure per CPU and is what the other real-tmux tests use.
        #
        # This does NOT weaken the test. Both assertions below are unchanged: the
        # pane must never go blank (and a longer window takes MORE samples, so
        # that arm gets stricter), and the order must flip at all. What stops
        # being asserted is a claim about machine speed -- which this test's own
        # docstring already says it does not make.
        PAINT_CEILING_S = tmux_wait_budget(base=5.0)
        frame.tmux(["select-window", "-t", win_second])
        started = time.monotonic()
        fresh_at_ms = None
        renderer_at_fresh: bool | None = None
        pid_at_fresh = ""
        blank_samples: list[float] = []
        while time.monotonic() - started < PAINT_CEILING_S:
            text = shown()
            elapsed_ms = (time.monotonic() - started) * 1000
            has_alpha, has_bravo = "ALPHA" in text, "BRAVO" in text
            if not has_alpha and not has_bravo:
                # Neither name anywhere: the pane is empty. This is the sample the old
                # test discarded, and the whole defect lived in it.
                blank_samples.append(elapsed_ms)
            elif has_alpha and has_bravo and text.index("BRAVO") < text.index("ALPHA"):
                fresh_at_ms = elapsed_ms
                # Recorded HERE. "A renderer exists now" does not mean it produced
                # the paint, and one that painted and exited would already be
                # invisible — so the only moment worth asking about is the first
                # fresh frame itself.
                # A NEW renderer pid is what would mean the keep-alive painted
                # this frame. One that was already running is not evidence.
                now = _renderer_pids(pid_before)
                renderer_at_fresh = None if now is None else bool(now - renderers_before)
                pid_at_fresh = frame.tmux(
                    ["display-message", "-p", "-t", f"{win_second}.0", "#{pane_pid}"]
                ).stdout.strip()
                break
            time.sleep(0.01)

        assert not blank_samples, (
            f"the sidebar was EMPTY at {[round(ms) for ms in blank_samples]}ms after "
            f"the switch (last blank {blank_samples[-1]:.0f}ms): the pane was cleared "
            "rather than painted over, which is the regression this test exists for"
        )
        assert fresh_at_ms is not None, (
            f"the pre-switch order was still on screen {PAINT_CEILING_S:.1f}s after the "
            "switch, with the keep-alive frozen: the wake hook did not repaint the "
            "sidebar, so the window shows the order from the last time it was displayed"
        )
        # Still frozen AT THE MOMENT IT PAINTED: the keep-alive cannot have
        # painted it, and had not started.
        assert renderer_at_fresh is False, _keepalive_diagnosis(
            pid_before, freeze, frame=frame, window_id=win_second,
            expected_session=second["id"],
        )
        # The mechanism, pinned without a clock: the pane was painted, not rebuilt.
        pid_after = pid_at_fresh
        assert pid_after and pid_after == pid_before, (
            f"the pane was respawned ({pid_before} -> {pid_after}); a respawn clears it, "
            "which is what made the sidebar blink empty on every switch"
        )
    finally:
        frame.tmux(["kill-server"])


def test_a_driver_launch_finds_a_per_user_driver_from_a_minimal_path_client(
    tmp_path, monkeypatch
):
    """The launchd case, on a real server: the client (and so the server it
    starts) has only the bare system path plus tmux's own directory, and the
    driver lives in `~/.local/bin`, which is NOT on it.
    tmux gives the pane the CLIENT's PATH, so only a PATH set inside the pane
    command reaches the driver — through `build` and through `respawn_agent`."""
    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    marker = tmp_path / "launched.txt"
    stub = bin_dir / "hive-ide-stub-driver"
    stub.write_text(f'#!/bin/sh\necho "$1" >> {shlex.quote(str(marker))}\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    # "Minimal" has to mean minimal-but-tmux-reachable, not a literal
    # `/usr/bin:/bin`. That literal bakes in Debian's layout: apt puts tmux in
    # /usr/bin, but Homebrew puts it in /opt/homebrew/bin (or /usr/local/bin), so
    # on macOS the test stripped away tmux ITSELF and died with
    # `FileNotFoundError: 'tmux'` before reaching anything it meant to check.
    # The scenario is a launchd client that can find tmux and CANNOT find the
    # driver, so tmux's own directory belongs on the path and `~/.local/bin`
    # still does not.
    minimal_path = os.pathsep.join(
        dict.fromkeys([str(Path(shutil.which("tmux")).parent), "/usr/bin", "/bin"])
    )
    monkeypatch.setenv("PATH", minimal_path)
    monkeypatch.setenv("SHELL", "/bin/sh")
    for var in ("PIPX_BIN_DIR", "PNPM_HOME", "NPM_CONFIG_PREFIX", "TMUX", "TMUX_PANE"):
        monkeypatch.delenv(var, raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="STUB",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["term"].resolve(
            name="STUB", working_dir=str(workspace), conversation_reference=None
        ),
    )
    record["driver"]["launch_argv"] = ["hive-ide-stub-driver", "built"]
    store.write("sessions", record["id"], record)
    frame = Frame(store, socket=f"hive-ide-test-{os.getpid()}-{uuid.uuid4().hex[:8]}")

    def launched() -> list[str]:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if marker.exists():
                lines = marker.read_text(encoding="utf-8").split()
                if lines and lines[-1] == record["driver"]["launch_argv"][-1]:
                    return lines
            time.sleep(0.1)
        return marker.read_text(encoding="utf-8").split() if marker.exists() else []

    try:
        target = frame.build(record)
        assert frame.tmux(["show-environment", "-g", "PATH"]).stdout.strip() == (
            f"PATH={minimal_path}"
        )
        assert launched() == ["built"]

        record["driver"]["launch_argv"] = ["hive-ide-stub-driver", "respawned"]
        pane = frame._role_panes_in_window(target)["agent"]
        assert frame.respawn_agent(record, pane) is True
        assert launched() == ["built", "respawned"]
    finally:
        frame.tmux(["kill-server"])


def _sh_loop_holding_a_child(script_body: str) -> subprocess.Popen:
    """A `sh -c` script that keeps one forked subshell alive, like the keep-alive.

    Two details make the child a shell that CARRIES the argv rather than one that
    replaced it:

      - `(sleep 30; :)` holds two commands. A subshell wrapping a single simple
        command is exec-optimized away, and the child becomes `sleep` with its
        own short argv -- which no longer reproduces anything. The real probe's
        guard is `(sleep 0.25; kill ...)`, also two commands, and that is exactly
        why it keeps the script's argv.
      - 30s rather than 0.25s, so the check is deterministic. The real guard is a
        race, and a regression test that only sometimes observes the thing it
        guards is the bug it is testing.
    """
    return subprocess.Popen(
        ["/bin/sh", "-c", f"{script_body} (sleep 30; :) & wait"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_sidebar_running_rejects_a_subshell_carrying_the_probe():
    """The exact false positive that turned this file red in the release harness.

    A subshell forked by the keep-alive inherits the parent's whole argv, which
    contains BOTH the sidebar command and the visibility probe. `pgrep -f
    hive_ide.sidebar` matches it; nothing is running.
    """
    body = 'if false; then python3 -m hive_ide.sidebar "#{window_active}"; fi;'
    proc = _sh_loop_holding_a_child(body)
    try:
        assert _until(
            lambda: _sidebar_running(str(proc.pid)) is not None, timeout=5.0
        ), "the process table never became readable"
        # The naive check this replaced: it must genuinely match, or this test
        # proves nothing and the bug it guards could return unnoticed.
        naive = subprocess.run(
            ["pgrep", "-P", str(proc.pid), "-f", "hive_ide.sidebar"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert naive.returncode == 0, (
            "the subshell no longer matches a bare pattern search, so this test "
            "has stopped observing the false positive it exists for"
        )
        assert _sidebar_running(str(proc.pid)) is False
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_sidebar_running_rejects_a_shell_even_without_the_probe():
    """The interpreter check stands alone.

    Without `window_active` in the argv, only "the executable is a shell, not an
    interpreter" can reject this. Pinned separately so neither discriminator can
    rot behind the other.
    """
    body = "if false; then python3 -m hive_ide.sidebar; fi;"
    proc = _sh_loop_holding_a_child(body)
    try:
        assert _until(
            lambda: _sidebar_running(str(proc.pid)) is not None, timeout=5.0
        ), "the process table never became readable"
        assert _sidebar_running(str(proc.pid)) is False
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_sidebar_running_still_sees_a_real_sidebar():
    """The positive arm.

    A helper that answered "no" to everything would make the assertion it serves
    vacuous, and this file has shipped a vacuously-green sidebar test before.

    The trailing `; true` keeps the interpreter a DIRECT child: a shell given one
    simple command execs it in place, and `cmd & wait` buries it a generation
    deeper than `pgrep -P` looks. The keep-alive runs the sidebar in the
    foreground of its loop, so a direct child is the shape being pinned.
    """
    proc = subprocess.Popen(
        [
            "/bin/sh",
            "-c",
            f'{shlex.quote(sys.executable)} -c "import time; time.sleep(30)" '
            "hive_ide.sidebar; true",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _until(
            lambda: _sidebar_running(str(proc.pid)) is True, timeout=10.0
        ), "a real interpreter running hive_ide.sidebar was not detected"
    finally:
        proc.kill()
        proc.wait(timeout=10)
