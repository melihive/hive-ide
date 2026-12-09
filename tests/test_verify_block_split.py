"""`verify`'s checks are thirteen functions now; the payload must still be one report.

`cmd_verify` was a single 286-line function. Splitting it into one `_verify_*`
block per check is a readability change, and the one thing a readability change
can genuinely break is the seam it introduces: every block hands back its slice
of the payload and `cmd_verify` merges them. A flat merge is wrong for exactly
one key — `incomplete`, which more than one check writes, because any of them
can report that it could not run. Last-one-wins there would silently drop a
skipped check, and a skipped check that is not reported is the condition
`incomplete` exists to prevent.
"""
from __future__ import annotations

import argparse

import pytest

from hive_ide.frame import Frame
from hive_ide.holders import ConversationHolders


def _verify_args(tmp_path):
    return argparse.Namespace(
        workspace_key=str(tmp_path / "workspace"),
        state_home=str(tmp_path / "state"),
        config=str(tmp_path / "config.json"),
        stable_python=None,
    )


def test_two_checks_that_could_not_run_are_both_reported(tmp_path, monkeypatch):
    """One unreadable process table AND one unlistable pane set: two reasons, not one.

    Both conditions are reachable together on a real machine — a server that has
    stopped answering fails the pane listing, and the same exhausted host is what
    makes `ps` fail. Whichever check ran last must not be the only one the reader
    is told about.
    """
    from hive_ide import cli

    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(cli, "_refresh_workspace_sources", lambda store: None)
    monkeypatch.setattr(Frame, "verify_user_config", lambda self: [])
    monkeypatch.setattr(Frame, "exists", lambda self: True)
    monkeypatch.setattr(Frame, "attached_clients", lambda self: [])
    monkeypatch.setattr(Frame, "unmanaged_sessions", lambda self: [])
    # None is "could not scan", which is not an empty window list.
    monkeypatch.setattr(Frame, "half_built_windows", lambda self: None)
    # Stubbed like every other check in this file: a frame environment this
    # test did not set up is not what it is measuring.
    monkeypatch.setattr(
        Frame,
        "foreign_frame_environment",
        lambda self: {"findings": [], "unreadable": []},
    )
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(cli.HookInstaller, "verify", lambda self: [])

    result = cli.cmd_verify(_verify_args(tmp_path))

    reasons = result["incomplete"]
    assert len(reasons) == 2, reasons
    assert any("process table" in reason for reason in reasons), reasons
    assert any("panes" in reason for reason in reasons), reasons
    assert result["ok"] is False, "verify claimed healthy with two checks skipped"


def test_every_finding_that_fails_ok_is_a_key_the_blocks_actually_produce(
    tmp_path, monkeypatch
):
    """`ok` is computed from a named list of keys, so a renamed key must not pass quietly.

    Reading those keys off the merged payload raises when one is missing, which is
    the intended failure: a check that moved or was renamed out of the payload has
    to be noticed, not treated as "nothing to report".
    """
    from hive_ide import cli

    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(cli, "_refresh_workspace_sources", lambda store: None)
    monkeypatch.setattr(Frame, "verify_user_config", lambda self: [])
    monkeypatch.setattr(Frame, "exists", lambda self: False)
    monkeypatch.setattr(Frame, "attached_clients", lambda self: [])
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: [(1, 0, "init")]))
    monkeypatch.setattr(cli.HookInstaller, "verify", lambda self: [])

    result = cli.cmd_verify(_verify_args(tmp_path))

    missing = [key for key in cli._VERIFY_OK_FINDINGS if key not in result]
    assert missing == [], missing


def test_every_block_still_contributes_its_slice_of_the_payload(tmp_path, monkeypatch):
    """A block dropped from the merge list takes its keys with it, silently.

    `verify`'s payload is read by the sidebar, by `repair`, and by a person
    diagnosing a frame. Before the split, deleting a check meant deleting visible
    lines of `cmd_verify`; now it means removing one entry from a list, which is
    exactly the kind of edit that looks harmless. Asserting presence (not
    equality) leaves room for new checks while refusing a lost one.
    """
    from hive_ide import cli

    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(cli, "_refresh_workspace_sources", lambda store: None)
    monkeypatch.setattr(Frame, "verify_user_config", lambda self: [])
    monkeypatch.setattr(Frame, "exists", lambda self: False)
    monkeypatch.setattr(Frame, "attached_clients", lambda self: [])
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: [(1, 0, "init")]))
    monkeypatch.setattr(cli.HookInstaller, "verify", lambda self: [])

    result = cli.cmd_verify(_verify_args(tmp_path))

    expected = {
        "source_errors", "config_findings",
        "terminal", "terminal_probe", "terminal_findings",
        "hook_findings",
        "frame_hooks_missing", "frame_bound_version",
        "frame_key_binding_version", "frame_hook_findings",
        "clients", "client_findings",
        "unmanaged_findings", "unmanaged_sessions",
        "incomplete", "holder_findings", "conversation_holders",
        "agent_findings", "agentless_sessions",
        "half_built_findings", "half_built_windows",
        "error_findings", "open_errors",
        "dead_sockets",
        "orphan_findings", "orphan_servers", "orphan_shells",
        "codex_isolation_findings",
        "ok", "drivers",
    }
    assert expected - set(result) == set(), expected - set(result)


def test_a_user_config_finding_is_reported_without_failing_ok(tmp_path, monkeypatch):
    """`config_findings` is reported and deliberately not part of `ok`.

    Pre-existing policy, preserved through the split and asserted here because
    nothing else states it: a user's own tmux config is theirs to write, so
    verify says what it noticed rather than calling the machine broken.
    """
    from hive_ide import cli

    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(cli, "_refresh_workspace_sources", lambda store: None)
    monkeypatch.setattr(Frame, "verify_user_config", lambda self: ["set -g mouse off"])
    monkeypatch.setattr(Frame, "exists", lambda self: False)
    monkeypatch.setattr(Frame, "attached_clients", lambda self: [])
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: [(1, 0, "init")]))
    monkeypatch.setattr(cli.HookInstaller, "verify", lambda self: [])
    monkeypatch.setattr(cli.shutil, "which", lambda executable: "/fixture/" + executable)

    result = cli.cmd_verify(_verify_args(tmp_path))

    assert result["config_findings"] == ["set -g mouse off"]
    assert result["ok"] is True, "a user's own config choice failed verify"


def test_a_sessions_interpreter_answering_another_version_is_a_source_error(monkeypatch):
    """The recorded version and the interpreter's own answer must agree.

    A session whose interpreter has been upgraded (or rebuilt elsewhere) runs
    code the record does not describe, which is how a fixed bug comes back. Only
    the disagreeing session is named: reporting all of them would bury it.
    """
    from hive_ide import cli

    sessions = [
        {"name": "ok-one", "source": {"interpreter": "/a/python", "version": "4.0.0"}},
        {"name": "moved", "source": {"interpreter": "/b/python", "version": "4.0.0"}},
    ]
    answers = {"/a/python": "4.0.0", "/b/python": "3.1.0"}
    monkeypatch.setattr(
        cli, "inspect_interpreter", lambda interp: {"package_version": answers[interp]}
    )

    result = cli._verify_sources(sessions)

    assert result["source_errors"] == ["moved: expected 4.0.0, found 3.1.0"]


def test_an_interpreter_that_cannot_be_inspected_is_reported_not_skipped(monkeypatch):
    """An interpreter that refuses to answer is a finding, not a pass."""
    from hive_ide import cli

    def explode(interpreter):
        raise cli.HiveIdeError("no such interpreter")

    monkeypatch.setattr(cli, "inspect_interpreter", explode)

    result = cli._verify_sources(
        [{"name": "gone", "source": {"interpreter": "/x/python", "version": "4.0.0"}}]
    )

    assert result["source_errors"] == ["gone: no such interpreter"]


def test_an_undrivable_term_is_reported_with_the_fallback_this_host_has(monkeypatch):
    """tmux refuses to start at all on a TERM with no usable terminfo entry."""
    from hive_ide import cli

    monkeypatch.setenv("TERM", "network")
    monkeypatch.setattr(cli.terminal, "can_probe", lambda: True)
    monkeypatch.setattr(cli.terminal, "is_usable", lambda term: False)
    monkeypatch.setattr(cli.terminal, "resolve", lambda: "xterm-256color")

    result = cli._verify_terminal()

    assert result["terminal"] == "network"
    assert result["terminal_probe"] == "available"
    assert len(result["terminal_findings"]) == 1
    assert "TERM=network" in result["terminal_findings"][0]
    assert "xterm-256color" in result["terminal_findings"][0]


def test_a_host_that_cannot_probe_its_terminal_is_told_nothing_about_it(monkeypatch):
    """Absence of an answer is not a negative one: unknown reports no finding.

    A host with no `tput` would otherwise be told its terminal is broken on
    every run, forever.
    """
    from hive_ide import cli

    monkeypatch.setenv("TERM", "network")
    monkeypatch.setattr(cli.terminal, "can_probe", lambda: False)
    monkeypatch.setattr(
        cli.terminal, "is_usable", lambda term: pytest.fail("probed without can_probe")
    )

    result = cli._verify_terminal()

    assert result["terminal_findings"] == []
    assert result["terminal_probe"] == "unavailable"


def test_the_installed_hook_check_asks_about_the_selected_state_home(monkeypatch):
    """The disk check must inspect the home the CLI was pointed at, not the default.

    `verify --state_home=X` that silently checked the default home would report a
    healthy install of hooks the run will never load.
    """
    from hive_ide import cli

    seen = {}

    class _Installer:
        def __init__(self, *, stable_python, selected_state_home):
            seen["python"] = stable_python
            seen["home"] = selected_state_home

        def verify(self):
            return ["hive-ide-open is not installed"]

    monkeypatch.setattr(cli, "HookInstaller", _Installer)

    result = cli._verify_installed_hooks("/usr/bin/python3", "/state/home")

    assert seen == {"python": "/usr/bin/python3", "home": "/state/home"}
    assert result["hook_findings"] == ["hive-ide-open is not installed"]


def test_dead_socket_files_are_counted_and_a_failed_look_is_not_a_count(
    tmp_path, monkeypatch
):
    """Inventory, and `None` when it could not be taken — never 0.

    Zero means "the directory is clean", which is a claim. A reaper that raised
    made no claim at all, and reporting 0 there is how 462 leftover sockets went
    unnoticed in the first place.
    """
    from hive_ide import cli

    (tmp_path / "workspace").mkdir()
    frame = cli.Frame(
        cli.StateStore(tmp_path / "state", tmp_path / "workspace"), socket="sock"
    )

    class _Counting:
        def __init__(self, directory):
            pass

        def inventory(self):
            return 7

    monkeypatch.setattr(cli, "SocketReaper", _Counting)
    assert cli._verify_dead_sockets(frame) == {"dead_sockets": 7}

    class _Raising:
        def __init__(self, directory):
            raise OSError("permission denied")

    monkeypatch.setattr(cli, "SocketReaper", _Raising)
    assert cli._verify_dead_sockets(frame) == {"dead_sockets": None}


def test_an_orphaned_server_and_its_keepalive_shells_are_both_reported(monkeypatch):
    """Reported, never reaped here: the kill is `reap --apply` and a person decides."""
    from hive_ide import cli

    class _Sweeper:
        def server_names(self):
            return {"dead-sock"}

        def confirmed_unreachable(self, names):
            return names

        def orphan_servers(self, *, unreachable):
            assert unreachable == {"dead-sock"}
            return [{"pid": 4242, "socket": "dead-sock", "age_seconds": 7200}]

        def sweep(self, *, apply=False):
            assert apply is False, "verify must never reap"
            return {"shells": [1, 2, 3]}

    monkeypatch.setattr(cli, "OrphanSweeper", _Sweeper)

    result = cli._verify_orphans()

    assert result["orphan_servers"] == [
        {"pid": 4242, "socket": "dead-sock", "age_seconds": 7200}
    ]
    assert result["orphan_shells"] == [1, 2, 3]
    assert len(result["orphan_findings"]) == 2
    assert "4242" in result["orphan_findings"][0]
    assert "2h" in result["orphan_findings"][0]
    assert "3 sidebar keep-alive shell(s)" in result["orphan_findings"][1]


def test_the_process_table_is_read_after_the_slow_checks_not_before_them(
    tmp_path, monkeypatch
):
    """The table must be read immediately before it is judged, not at the top.

    The first version of this split took one snapshot in `cmd_verify` and handed
    it down, which moved the read ahead of everything slow that runs first: a
    subprocess per session for the source handshake, a `tput` fork for the
    terminal, the frame probes. A driver that exits during that window is
    reported as holding a conversation it has already let go. Codex's review of
    `79b7cd1` named it, and this is the regression test: the holder block reads
    the table itself, so no caller can hand it a stale one.
    """
    from hive_ide import cli

    (tmp_path / "workspace").mkdir()
    order: list[str] = []
    monkeypatch.setattr(cli, "_refresh_workspace_sources", lambda store: None)
    monkeypatch.setattr(Frame, "verify_user_config", lambda self: [])
    monkeypatch.setattr(Frame, "exists", lambda self: False)
    monkeypatch.setattr(Frame, "attached_clients", lambda self: [])
    monkeypatch.setattr(cli.HookInstaller, "verify", lambda self: [])
    monkeypatch.setattr(
        cli,
        "_verify_sources",
        lambda sessions: order.append("sources") or {"source_errors": []},
    )
    monkeypatch.setattr(
        ConversationHolders,
        "snapshot",
        classmethod(lambda cls: order.append("snapshot") or [(1, 0, "init")]),
    )

    cli.cmd_verify(_verify_args(tmp_path))

    assert order == ["sources", "snapshot"], order
