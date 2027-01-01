from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hive_ide import PROTOCOL_VERSION, SCHEMA_VERSION
from hive_ide.cli import main
from hive_ide.config import _editor_argv, configured_registry
from hive_ide.conversation import ConversationGuard
from hive_ide.drivers import bundled_drivers
from hive_ide.errors import HiveIdeError, SchemaVersionError, UsageError
from hive_ide.environments import EnvironmentManager, managed_interpreter
from hive_ide.frame import Frame
from hive_ide.hook import IdeHook
from hive_ide.holders import ConversationHolders
from hive_ide.hooks import HookInstaller
from hive_ide.info import _card, _keys
from hive_ide.monitor import ProcessSample, _parse_ps_rows, build_monitor
from hive_ide.python_cmd import PythonCommand
from hive_ide.repair import SessionRepair
from hive_ide.seen import IdeSeen
from hive_ide.sidebar import IdeSidebar
from hive_ide.source import resolve_source
from hive_ide.store import StateStore
from hive_ide.workspace_map import WorkspaceMap


def _source() -> dict:
    return {"kind": "stable", "interpreter": sys.executable, "version": "test"}


def _term() -> dict:
    return bundled_drivers()["term"].resolve(
        name="TEST", working_dir=str(Path.cwd()), conversation_reference=None
    )


def _rebuilt(window: str = "@8") -> dict:
    """The dict `Frame.rebuild` returns after a real, completed rebuild."""
    return {"rebuilt": True, "deferred": False, "reason": None, "window": window}


def test_terminal_title_appends_local_host_name(tmp_path, monkeypatch):
    monkeypatch.delenv("HIVE_IDE_HOST_NAME", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.setenv("HOSTNAME", "workstation")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    frame = Frame(StateStore(tmp_path / "state", workspace))

    assert frame._terminal_title() == "workspace workstation"


def test_terminal_title_appends_configured_ssh_host_name(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_IDE_HOST_NAME", "workstation.tailnet.example")
    monkeypatch.setenv("SSH_CONNECTION", "100.64.12.34 51322 100.64.1.10 22")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    frame = Frame(StateStore(tmp_path / "state", workspace))

    assert frame._terminal_title() == "workspace workstation"


def test_terminal_title_appends_local_host_name_for_ssh_session(tmp_path, monkeypatch):
    monkeypatch.delenv("HIVE_IDE_HOST_NAME", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "100.64.12.34 51322 100.64.1.10 22")
    monkeypatch.setenv("HOSTNAME", "workstation")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    frame = Frame(StateStore(tmp_path / "state", workspace))

    assert frame._terminal_title() == "workspace workstation"


def test_pane_titles_use_workspace_session_and_plan_heading(tmp_path):
    workspace = tmp_path / "sample-project"
    workspace.mkdir()
    plan = workspace / "plans" / "team" / "Simon" / "plans" / "hive" / "feat" / "hive-ide-pkg.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Hive IDE Package\n\n## Why\n\n## Tasks\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="HIVE IDE PYPI",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": str(plan.relative_to(workspace)), "active_task": None},
    )

    assert Frame(store)._pane_titles(record) == {
        "sidebar": "sample-project",
        "agent": "HIVE IDE PYPI",
        "plan": "Hive IDE Package",
    }


def test_pane_titlebars_use_hive_ide_titles(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace))
    calls: list[list[str]] = []

    def fake_tmux(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    frame._normalize_pane_titlebars()

    assert ["set-option", "-g", "pane-border-status", "top"] in calls
    assert ["set-option", "-g", "pane-active-border-style", "fg=colour51"] in calls
    assert ["set-option", "-g", "pane-border-style", "fg=colour238"] in calls
    assert any(
        call[:3] == ["set-option", "-g", "pane-border-format"]
        and "#{@hive_ide_title}" in call[3]
        for call in calls
    )


def test_pane_titles_still_use_package_metadata_not_shell_mutable_title(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace))
    calls: list[list[str]] = []

    def fake_tmux(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    frame._normalize_pane_titlebars()

    assert not any(
        call[:3] == ["set-option", "-g", "pane-border-format"]
        and "#{pane_title}" in call[3]
        for call in calls
    )


def test_workspace_map_lists_known_workspaces_and_missing_dirs(tmp_path, capsys):
    first = tmp_path / "repos" / "one"
    second = tmp_path / "repos" / "two"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    store = StateStore(tmp_path / "state", first)
    store.create_session(
        name="FIRST",
        working_dir=first,
        source=_source(),
        driver=_term(),
    )
    missing = second / "gone"
    other = StateStore(tmp_path / "state", second)
    other.create_session(
        name="BROKEN",
        working_dir=missing,
        source=_source(),
        driver=_term(),
    )

    data = WorkspaceMap(tmp_path / "state").build()

    assert data["totals"]["workspaces"] == 2
    assert data["totals"]["active_sessions"] == 2
    assert data["totals"]["missing_dirs"] == 1

    text = WorkspaceMap(tmp_path / "state").render()
    assert "one" in text
    assert "BROKEN" in text
    assert "missing-dir" in text

    assert main(
        [
            "--state-home",
            str(tmp_path / "state"),
            "map",
            "--root",
            str(first.parent),
        ]
    ) == 0
    out = capsys.readouterr().out
    assert "FIRST" in out
    assert "BROKEN" in out

    assert main(
        [
            "--state-home",
            str(tmp_path / "state"),
            "map",
            "--workspace",
            str(first),
        ]
    ) == 0
    out = capsys.readouterr().out
    assert "FIRST" in out
    assert "BROKEN" not in out


def test_store_is_workspace_scoped_and_id_keyed(tmp_path):
    first = StateStore(tmp_path, tmp_path / "one")
    second = StateStore(tmp_path, tmp_path / "two")
    record = first.create_session(
        name="TEST",
        working_dir=tmp_path,
        source=_source(),
        driver=_term(),
    )

    assert first.find_session(record["id"])["name"] == "TEST"
    assert second.list("sessions") == []
    assert first.path("sessions", record["id"]).is_file()
    assert not list(first.collection("sessions").glob("*.tmp"))


def test_store_drops_dead_legacy_plan_without_touching_live_legacy_keys(tmp_path):
    store = StateStore(tmp_path, tmp_path / "workspace")
    record = {
        "schema_version": SCHEMA_VERSION,
        "id": "session-id",
        "name": "SESSION",
        "workspace_key": store.workspace_key,
        "working_dir": store.workspace_key,
        "source": _source(),
        "driver": _term(),
        "plan": {"path": "plans/canonical.md", "active_task": None},
        "host": {
            "hive": {
                "legacy_record": {
                    "plan": "plans/stale.md",
                    "plan_status": "merged",
                    "subagents": {"running": 2},
                    "worktree_merged": True,
                }
            }
        },
    }

    store.write("sessions", record["id"], record)
    stored = store.read("sessions", record["id"])

    legacy = stored["host"]["hive"]["legacy_record"]
    assert "plan" not in legacy
    assert legacy["plan_status"] == "merged"
    assert legacy["subagents"] == {"running": 2}
    assert legacy["worktree_merged"] is True


def test_repair_all_prunes_dead_legacy_plan_from_active_and_archive(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    active = store.create_session(
        name="ACTIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    archived = store.create_session(
        name="ARCHIVED",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    store.archive_session(archived["id"])
    active["host"] = {
        "hive": {
            "legacy_record": {"plan": "stale-a.md", "subagents": {"running": 1}}
        }
    }
    archived["host"] = {
        "hive": {
            "legacy_record": {"plan": "stale-b.md", "plan_status": "done"}
        }
    }
    store.path("sessions", active["id"]).write_text(
        json.dumps(active), encoding="utf-8"
    )
    store.path("archive", archived["id"]).write_text(
        json.dumps(archived), encoding="utf-8"
    )
    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: True)

    result = SessionRepair(store, Frame(store, socket="test")).repair_all()

    assert result["ok"] is True
    assert result["pruned_legacy_plans"] == [
        {"collection": "sessions", "session_id": active["id"]},
        {"collection": "archive", "session_id": archived["id"]},
    ]
    active_legacy = store.find_session(active["id"])["host"]["hive"]["legacy_record"]
    archive_legacy = store.find_session(archived["id"], archived=True)["host"]["hive"]["legacy_record"]
    assert "plan" not in active_legacy
    assert active_legacy["subagents"] == {"running": 1}
    assert "plan" not in archive_legacy
    assert archive_legacy["plan_status"] == "done"


def test_rename_archive_and_resume_keep_the_same_id_path(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="BEFORE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    session_id = record["id"]
    active_path = store.path("sessions", session_id)

    assert main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            store.workspace_key,
            "rename",
            "--session-id",
            session_id,
            "--name",
            "AFTER",
        ]
    ) == 0
    capsys.readouterr()
    assert active_path.is_file()
    assert store.find_session(session_id)["name"] == "AFTER"
    assert {path.name for path in store.collection("sessions").glob("*.json")} == {
        f"{session_id}.json"
    }

    store.archive_session(session_id)
    assert not active_path.exists()
    assert store.path("archive", session_id).is_file()
    store.resume_session(session_id)
    assert active_path.is_file()
    assert not store.path("archive", session_id).exists()
    assert store.find_session(session_id)["name"] == "AFTER"


def test_cli_archive_closes_live_window_before_hiding_session(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="MEMORY",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    closed: list[str] = []

    class FakeFrame:
        def __init__(self, _store, *, socket=None, **kwargs):
            self.socket = socket

        def windows(self):
            return {record["id"]: "@7"}

        def close(self, session_id):
            closed.append(session_id)
            return True

    monkeypatch.setattr("hive_ide.cli.Frame", FakeFrame)

    assert main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            store.workspace_key,
            "archive",
            "--session-id",
            record["id"],
        ]
    ) == 0
    result = json.loads(capsys.readouterr().out)

    assert closed == [record["id"]]
    assert result["archive"] == {
        "window_existed": True,
        "closed_window": True,
        "memory_released": True,
    }
    assert store.find_session(record["id"]) is None
    assert store.find_session(record["id"], archived=True)["name"] == "MEMORY"


def test_cli_archive_refuses_to_hide_session_when_live_window_close_fails(
    tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="MEMORY",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )

    class FakeFrame:
        def __init__(self, _store, *, socket=None, **kwargs):
            self.socket = socket

        def windows(self):
            return {record["id"]: "@7"}

        def close(self, _session_id):
            return False

    monkeypatch.setattr("hive_ide.cli.Frame", FakeFrame)

    assert main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            store.workspace_key,
            "archive",
            "--session-id",
            record["id"],
        ]
    ) == 2
    captured = capsys.readouterr()

    assert "archive refused" in captured.err
    assert store.find_session(record["id"]) is not None
    assert store.find_session(record["id"], archived=True) is None


def test_monitor_groups_hive_process_memory_by_session():
    sessions = {
        "s1": {
            "session_id": "s1",
            "name": "HIVE IDE PYPI",
            "workspace_key": "/work/hive",
            "state": "active",
            "driver": "codex",
            "source": "dev 1.0.64",
        }
    }
    samples = [
        ProcessSample(
            pid=101,
            ppid=10,
            rss_kb=200_000,
            command="codex resume -C /work/hive abc",
            env={"HIVE_IDE_SESSION_ID": "s1", "HIVE_IDE_WORKSPACE_KEY": "/work/hive"},
        ),
        ProcessSample(
            pid=102,
            ppid=10,
            rss_kb=12_000,
            command="python -m hive_ide.sidebar --session-id s1",
            env={"HIVE_IDE_SESSION_ID": "s1", "HIVE_IDE_WORKSPACE_KEY": "/work/hive"},
        ),
        ProcessSample(
            pid=201,
            ppid=20,
            rss_kb=150_000,
            command="claude --resume orphan --name OLD",
            env={},
        ),
    ]

    result = build_monitor(samples=samples, sessions=sessions)

    assert result["totals"]["processes"] == 3
    assert result["totals"]["rss_kb"] == 362_000
    assert result["by_kind"]["agent"]["rss_kb"] == 350_000
    assert result["by_kind"]["sidebar"]["rss_kb"] == 12_000
    assert result["sessions"][0]["session_id"] == "s1"
    assert result["sessions"][0]["rss_kb"] == 212_000
    assert result["sessions"][0]["by_kind"]["agent"]["processes"] == 1
    assert result["unmatched_agents"][0]["pid"] == 201


def test_monitor_parses_macos_ps_rows():
    raw = """
      123    10  512000 claude --resume abc-123 --name HIVE
      124   123   28000 /opt/homebrew/bin/python -m hive_ide.sidebar --session-id s1
      bad row
      125     1    4096 /usr/sbin/sshd
    """

    samples = _parse_ps_rows(raw)

    assert [sample.pid for sample in samples] == [123, 124]
    assert samples[0].ppid == 10
    assert samples[0].rss_kb == 512_000
    assert samples[1].session_id == "s1"


def test_monitor_inferrs_macos_agent_session_from_resume_reference():
    sessions = {
        "s1": {
            "session_id": "s1",
            "name": "HIVE",
            "workspace_key": "/work/hive",
            "state": "active",
            "driver": "claude",
            "_driver_resume_reference": "abc-123",
            "_driver_launch_argv": [
                "claude",
                "--resume",
                "abc-123",
                "--name",
                "HIVE",
            ],
        }
    }
    samples = [
        ProcessSample(
            pid=101,
            ppid=10,
            rss_kb=200_000,
            command="claude --resume abc-123 --name HIVE",
            env={},
        )
    ]

    result = build_monitor(samples=samples, sessions=sessions)

    assert result["sessions"][0]["session_id"] == "s1"
    assert result["sessions"][0]["rss_kb"] == 200_000
    assert "_driver_resume_reference" not in result["sessions"][0]
    assert result["unmatched_agents"] == []


def test_monitor_keeps_tmux_frame_memory_out_of_session_sidebar():
    sessions = {
        "s1": {
            "session_id": "s1",
            "name": "HIVE IDE",
            "workspace_key": "/work/hive",
            "state": "active",
            "driver": "codex",
        }
    }
    samples = [
        ProcessSample(
            pid=99,
            ppid=1,
            rss_kb=90_000,
            command=(
                "tmux -L hive-ide -f /state/ide.conf new-session "
                "sh -c 'python -m hive_ide.sidebar --session-id s1'"
            ),
            env={},
        ),
        ProcessSample(
            pid=100,
            ppid=99,
            rss_kb=20_000,
            command="python -m hive_ide.sidebar --session-id s1",
            env={},
        ),
    ]

    result = build_monitor(samples=samples, sessions=sessions)

    assert result["by_kind"]["frame"]["rss_kb"] == 90_000
    assert result["by_kind"]["sidebar"]["rss_kb"] == 20_000
    assert result["sessions"][0]["rss_kb"] == 20_000
    assert result["sessions"][0]["by_kind"]["sidebar"]["processes"] == 1


def test_rename_refreshes_claude_display_name_in_launch_command(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="BEFORE",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="BEFORE",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )

    assert main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            store.workspace_key,
            "rename",
            "--session-id",
            record["id"],
            "--name",
            "AFTER",
        ]
    ) == 0
    capsys.readouterr()

    updated = store.find_session(record["id"])
    assert updated["driver"]["launch_argv"] == [
        "claude",
        "--resume",
        "conversation-1",
        "--name",
        "AFTER",
    ]


def test_cli_resume_repairs_and_selects_restored_session(tmp_path, monkeypatch, capsys):
    import hive_ide.cli as cli_module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="RESTORE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    session_id = record["id"]
    store.archive_session(session_id)
    calls = []

    class FakeFrame:
        def __init__(self, _store, *, socket=None, **kwargs):
            self.socket = socket

        def ensure(self, restored):
            calls.append(("ensure", restored["id"]))
            return True

        def bind_keys(self):
            calls.append(("bind_keys", None))

        def select_session(self, restored_id):
            calls.append(("select_session", restored_id))
            return True

    monkeypatch.setattr(cli_module, "Frame", FakeFrame)

    assert main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            store.workspace_key,
            "resume",
            "--session-id",
            session_id,
        ]
    ) == 0
    capsys.readouterr()
    assert calls == [
        ("ensure", session_id),
        ("bind_keys", None),
        ("select_session", session_id),
    ]
    assert store.find_session(session_id) is not None


def test_store_refuses_incompatible_schema(tmp_path):
    store = StateStore(tmp_path, tmp_path / "workspace")
    path = store.path("sessions", "bad")
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION + 1,
                "workspace_key": store.workspace_key,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(SchemaVersionError):
        store.read("sessions", "bad")


def test_missing_config_uses_safe_defaults(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    missing = tmp_path / "does-not-exist.json"
    assert main(
        [
            "--state-home",
            str(state),
            "--config",
            str(missing),
            "--workspace-key",
            str(workspace),
            "create",
            "--name",
            "DEFAULTS",
            "--driver",
            "term",
        ]
    ) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["driver"]["id"] == "term"
    assert record["source"]["kind"] == "stable"


def test_cli_help_lists_commands_with_professional_summaries(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])

    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Repository-scoped tmux IDE" in out
    assert "open" in out
    assert "Open the tmux IDE" in out
    assert "chat" in out
    assert "Focus or resume the current session's agent pane." in out
    assert "force-rebuild" in out
    assert "Rebuild one tmux window" not in out
    assert "ensure" not in out
    assert "Examples:" in out


def test_cli_subcommand_help_describes_options(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["chat", "--help"])

    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Focus or resume the current session's agent pane." in out
    assert "--session-id" in out
    assert "--tmux-socket" in out


def test_relayout_help_is_frame_level_not_session_level(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["relayout", "--help"])

    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Reapply or adopt the tmux frame geometry." in out
    assert "--mode" in out
    assert "--tmux-socket" in out
    assert "--session-id" not in out


def test_cli_quiet_suppresses_final_json_result(capsys):
    assert main(["--quiet", "version"]) == 0

    assert capsys.readouterr().out == ""


def test_cli_quiet_is_accepted_after_subcommand(capsys):
    assert main(["version", "--quiet"]) == 0

    assert capsys.readouterr().out == ""


def test_cli_current_plan_is_quiet_on_success(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    store = StateStore(state, workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plan.md", "active_task": None},
    )

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {})
    focus_values = []

    def fake_current_plan(_self, session, focus=False, force=False, editor=True):
        focus_values.append(focus)
        return {
            "session_id": session["id"],
            "opened": "plan-pane",
        }

    monkeypatch.setattr(Frame, "current_plan", fake_current_plan)

    assert (
        main(
            [
                "--state-home",
                str(state),
                "--workspace-key",
                str(workspace),
                "plan",
                "--session-id",
                record["id"],
                "--focus",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert focus_values == [True]


def test_cli_current_plan_repairs_missing_working_dir_before_open(
    tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plan = workspace / "plans" / "linked.md"
    plan.parent.mkdir()
    plan.write_text("# Linked\n", encoding="utf-8")
    missing = tmp_path / "removed-worktree"
    state = tmp_path / "state"
    store = StateStore(state, workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=missing,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/linked.md", "active_task": None},
    )
    opened = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {})

    def fake_current_plan(_self, session, focus=False, force=False, editor=True):
        opened.append(session["working_dir"])
        return {"session_id": session["id"], "opened": "plan-pane"}

    monkeypatch.setattr(Frame, "current_plan", fake_current_plan)

    assert (
        main(
            [
                "--state-home",
                str(state),
                "--workspace-key",
                str(workspace),
                "plan",
                "--session-id",
                record["id"],
            ]
        )
        == 0
    )

    assert capsys.readouterr().out == ""
    assert opened == [str(workspace.resolve())]
    assert store.find_session(record["id"])["working_dir"] == str(workspace.resolve())


def test_cli_scratchpad_noops_without_linked_plan(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    store = StateStore(state, workspace)
    record = store.create_session(
        name="NOPLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": None, "active_task": None},
    )

    assert (
        main(
            [
                "--state-home",
                str(state),
                "--workspace-key",
                str(workspace),
                "scratchpad",
                "--session-id",
                record["id"],
            ]
        )
        == 0
    )

    assert capsys.readouterr().out == ""


def test_cli_current_chat_is_quiet_on_success(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    store = StateStore(state, workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )

    monkeypatch.setattr(
        Frame,
        "current_chat",
        lambda _self, session, **kwargs: {
            "session_id": session["id"],
            "opened": "existing-agent-pane",
        },
    )

    assert (
        main(
            [
                "--state-home",
                str(state),
                "--workspace-key",
                str(workspace),
                "chat",
                "--session-id",
                record["id"],
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_open_bootstraps_empty_workspace(tmp_path, capsys, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"

    def fake_open(self, *, no_attach=False):
        return {"opened": len(self.store.list("sessions")), "no_attach": no_attach}

    monkeypatch.setattr("hive_ide.cli.Frame.open", fake_open)

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "open",
            "--no-attach",
        ]
    ) == 0
    opened = json.loads(capsys.readouterr().out)
    store = StateStore(state, workspace)
    sessions = store.list("sessions")
    assert opened == {"opened": 1, "no_attach": True}
    assert len(sessions) == 1
    assert sessions[0]["name"] == "workspace"
    assert sessions[0]["working_dir"] == str(workspace)
    assert sessions[0]["driver"]["id"] == "term"


def test_open_preserves_saved_tmux_socket(tmp_path, capsys, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    store = StateStore(state, workspace)
    store.create_session(
        name="EXISTING",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    store.write_path(
        store.config_snapshot_path(),
        {
            "tmux": {
                "socket": "hive-ide-next-existing",
                "sidebar_width": 20,
                "plan_width": 86,
            }
        },
    )
    opened_sockets: list[str] = []
    repair_sockets: list[str] = []

    def fake_open(self, *, no_attach=False):
        opened_sockets.append(self.socket)
        return {"socket": self.socket, "no_attach": no_attach}

    def fake_repair_all(self):
        repair_sockets.append(self.frame.socket)
        return {"ok": True}

    monkeypatch.setattr("hive_ide.cli.Frame.open", fake_open)
    monkeypatch.setattr("hive_ide.cli.SessionRepair.repair_all", fake_repair_all)

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "open",
            "--no-attach",
        ]
    ) == 0

    opened = json.loads(capsys.readouterr().out)
    snapshot = store.read_path(store.config_snapshot_path())
    assert opened == {"socket": "hive-ide-next-existing", "no_attach": True}
    assert opened_sockets == ["hive-ide-next-existing"]
    assert repair_sockets == ["hive-ide-next-existing"]
    assert snapshot["tmux"]["socket"] == "hive-ide-next-existing"


def test_open_after_restart_prebuilds_sleeping_sessions_without_waking_agents(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    awake = store.create_session(
        name="AWAKE",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="AWAKE",
            working_dir=str(workspace),
            conversation_reference="awake-1",
        ),
    )
    sleeping = store.create_session(
        name="SLEEPING",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="SLEEPING",
            working_dir=str(workspace),
            conversation_reference="sleeping-1",
        ),
    )
    sleeping["sleep"] = {
        "state": "sleeping",
        "slept_at": "2026-08-20T00:00:00+00:00",
    }
    store.write("sessions", sleeping["id"], sleeping)
    frame = Frame(store)
    windows: dict[str, str] = {}
    built: list[str] = []

    def fake_build(record, **_kw):
        built.append(record["name"])
        windows[record["id"]] = f"@{len(windows) + 1}"
        return windows[record["id"]]

    monkeypatch.setattr(frame, "require_tmux", lambda: None)
    monkeypatch.setattr(frame, "exists", lambda: False)
    monkeypatch.setattr(frame, "windows", lambda: dict(windows))
    monkeypatch.setattr(frame, "build", fake_build)
    monkeypatch.setattr(frame, "bind_keys", lambda: None)
    monkeypatch.setattr(
        frame,
        "tmux",
        lambda _args, **_kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = frame.open(no_attach=True)

    assert built == ["AWAKE", "SLEEPING"]
    assert result["built"] == [awake["id"]]
    assert result["built_sleeping"] == [sleeping["id"]]
    assert result["windows"] == 2


def test_open_after_restart_prebuilds_all_sleeping_sessions_as_shells(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    first = store.create_session(
        name="SLEEP-A",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="SLEEP-A",
            working_dir=str(workspace),
            conversation_reference="sleep-a",
        ),
    )
    second = store.create_session(
        name="SLEEP-B",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="SLEEP-B",
            working_dir=str(workspace),
            conversation_reference="sleep-b",
        ),
    )
    for record in (first, second):
        record["sleep"] = {
            "state": "sleeping",
            "slept_at": "2026-08-20T00:00:00+00:00",
        }
        store.write("sessions", record["id"], record)
    frame = Frame(store)
    windows: dict[str, str] = {}
    built: list[str] = []

    def fake_build(record, **_kw):
        built.append(record["name"])
        windows[record["id"]] = f"@{len(windows) + 1}"
        return windows[record["id"]]

    monkeypatch.setattr(frame, "require_tmux", lambda: None)
    monkeypatch.setattr(frame, "exists", lambda: False)
    monkeypatch.setattr(frame, "windows", lambda: dict(windows))
    monkeypatch.setattr(frame, "build", fake_build)
    monkeypatch.setattr(frame, "bind_keys", lambda: None)
    monkeypatch.setattr(
        frame,
        "tmux",
        lambda _args, **_kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = frame.open(no_attach=True)

    assert built == ["SLEEP-A", "SLEEP-B"]
    assert result["built"] == []
    assert set(result["built_sleeping"]) == {first["id"], second["id"]}
    assert result["windows"] == 2


def test_adopt_requires_explicit_reference_or_limit(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    project = home / ".claude" / "projects" / ("-" + "-".join(workspace.resolve().parts[1:]))
    project.mkdir(parents=True)
    first = project / "11111111-1111-4111-8111-111111111111.jsonl"
    second = project / "22222222-2222-4222-8222-222222222222.jsonl"
    first.write_text(
        json.dumps(
            {
                "sessionId": "11111111-1111-4111-8111-111111111111",
                "timestamp": "2026-07-28T10:00:00.000Z",
                "type": "assistant",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    second.write_text(
        json.dumps(
            {
                "sessionId": "22222222-2222-4222-8222-222222222222",
                "customTitle": "Hive Events Allowlist",
                "timestamp": "2026-07-28T11:00:00.000Z",
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": "Latest Hive Events allowlist work",
                        }
                    ]
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "adopt",
            "--driver",
            "claude",
        ]
    ) == 2
    err = capsys.readouterr().err
    assert "requires --reference=<conversation-id> or --limit=<count>" in err
    assert StateStore(state, workspace).list("sessions") == []


def test_adopt_imports_claude_sessions_with_explicit_limit(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    project = home / ".claude" / "projects" / ("-" + "-".join(workspace.resolve().parts[1:]))
    project.mkdir(parents=True)
    first = project / "11111111-1111-4111-8111-111111111111.jsonl"
    second = project / "22222222-2222-4222-8222-222222222222.jsonl"
    first.write_text(
        json.dumps(
            {
                "sessionId": "11111111-1111-4111-8111-111111111111",
                "timestamp": "2026-07-28T10:00:00.000Z",
                "type": "assistant",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    second.write_text(
        json.dumps(
            {
                "sessionId": "22222222-2222-4222-8222-222222222222",
                "customTitle": "Hive Events Allowlist",
                "timestamp": "2026-07-28T11:00:00.000Z",
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": "Latest Hive Events allowlist work",
                        }
                    ]
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "adopt",
            "--driver",
            "claude",
            "--limit=2",
        ]
    ) == 0
    result = json.loads(capsys.readouterr().out)
    assert len(result["created"]) == 2
    store = StateStore(state, workspace)
    sessions = store.list("sessions")
    assert sorted(item["driver"]["resume"]["reference"] for item in sessions) == [
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    ]
    newest = next(
        item
        for item in sessions
        if item["driver"]["resume"]["reference"]
        == "22222222-2222-4222-8222-222222222222"
    )
    assert newest["driver"]["launch_argv"] == [
        "claude",
        "--resume",
        "22222222-2222-4222-8222-222222222222",
        "--name",
        "Hive Events Allowlist",
    ]
    assert newest["name"] == "Hive Events Allowlist"
    assert newest["host"]["adopted"]["updated_at"] == "2026-07-28T11:00:00.000Z"

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "adopt",
            "--driver",
            "claude",
            "--dry-run",
        ]
    ) == 0
    rerun = json.loads(capsys.readouterr().out)
    assert rerun["created"] == []
    assert rerun["skipped_existing"] == 2


def test_adopt_dry_run_exposes_title_and_first_message(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    project = home / ".claude" / "projects" / ("-" + "-".join(workspace.resolve().parts[1:]))
    project.mkdir(parents=True)
    (project / "session-1.jsonl").write_text(
        json.dumps(
            {
                "sessionId": "session-1",
                "customTitle": "Real session title",
                "timestamp": "2026-07-28T10:00:00.000Z",
                "type": "summary",
            }
        )
        + "\n"
        + json.dumps(
            {
                "sessionId": "session-1",
                "timestamp": "2026-07-28T10:01:00.000Z",
                "type": "user",
                "message": {"content": "First useful message"},
            }
        )
        + "\n"
        + json.dumps(
            {
                "sessionId": "session-1",
                "timestamp": "2026-07-28T10:02:00.000Z",
                "type": "user",
                "message": {"content": "Later message"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "adopt",
            "--driver",
            "claude",
            "--dry-run",
        ]
    ) == 0
    result = json.loads(capsys.readouterr().out)

    item = result["created"][0]
    assert item["title"] == "Real session title"
    assert item["label"] == "Real session title"
    assert item["name"] == "Real session title"
    assert item["preview"] == "First useful message"


def test_create_adopt_imports_most_recent_claude_session(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    project = home / ".claude" / "projects" / ("-" + "-".join(workspace.resolve().parts[1:]))
    project.mkdir(parents=True)
    for reference, timestamp in [
        ("old-session", "2026-07-28T10:00:00.000Z"),
        ("new-session", "2026-07-28T11:00:00.000Z"),
    ]:
        (project / f"{reference}.jsonl").write_text(
            json.dumps({"sessionId": reference, "timestamp": timestamp}) + "\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("HOME", str(home))

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "create",
            "--driver",
            "claude",
            "--adopt",
        ]
    ) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["driver"]["resume"]["reference"] == "new-session"
    assert record["driver"]["launch_argv"] == [
        "claude",
        "--resume",
        "new-session",
        "--name",
        "Untitled Claude session",
    ]


def test_create_adopt_can_target_named_claude_session(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    project = home / ".claude" / "projects" / ("-" + "-".join(workspace.resolve().parts[1:]))
    project.mkdir(parents=True)
    for reference, timestamp in [
        ("old-session", "2026-07-28T10:00:00.000Z"),
        ("new-session", "2026-07-28T11:00:00.000Z"),
    ]:
        (project / f"{reference}.jsonl").write_text(
            json.dumps({"sessionId": reference, "timestamp": timestamp}) + "\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("HOME", str(home))

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "create",
            "--name",
            "ADOPTED",
            "--driver",
            "claude",
            "--adopt",
            "--reference",
            "old-session",
        ]
    ) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["name"] == "ADOPTED"
    assert record["driver"]["resume"]["reference"] == "old-session"


def test_adopt_discovers_codex_sessions_for_workspace(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    other = tmp_path / "other"
    workspace.mkdir()
    other.mkdir()
    state = tmp_path / "state"
    root = home / ".codex" / "sessions" / "2026" / "07" / "28"
    root.mkdir(parents=True)
    for reference, cwd, timestamp in [
        ("old-codex", workspace, "2026-07-28T10:00:00.000Z"),
        ("new-codex", workspace, "2026-07-28T11:00:00.000Z"),
        ("other-codex", other, "2026-07-28T12:00:00.000Z"),
    ]:
        (root / f"rollout-{reference}.jsonl").write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "timestamp": timestamp,
                    "payload": {
                        "cwd": str(cwd),
                        "session_id": reference,
                    },
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "response_item",
                    "timestamp": timestamp,
                    "payload": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": f"Working on {reference} preview",
                            }
                        ],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("HOME", str(home))

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "adopt",
            "--driver",
            "codex",
            "--dry-run",
        ]
    ) == 0
    preview = json.loads(capsys.readouterr().out)
    assert [item["reference"] for item in preview["created"]] == [
        "new-codex",
        "old-codex",
    ]
    assert preview["created"][0]["preview"] == "Working on new-codex preview"

    assert main(
        [
            "--state-home",
            str(state),
            "--workspace-key",
            str(workspace),
            "create",
            "--name",
            "CODEX ADOPT",
            "--driver",
            "codex",
            "--adopt",
            "--reference",
            "old-codex",
        ]
    ) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["name"] == "CODEX ADOPT"
    assert record["driver"]["launch_argv"] == [
        "codex",
        "resume",
        "--no-daemon",
        "-C",
        str(workspace),
        "old-codex",
    ]


def test_editor_resolution_is_custom_then_micro_then_less(monkeypatch):
    monkeypatch.setenv("HIVE_IDE_EDITOR", "nvim --clean")
    assert _editor_argv({}) == ["nvim", "--clean"]
    assert _editor_argv({"editor": ["vim", "-f"]}) == ["vim", "-f"]

    monkeypatch.delenv("HIVE_IDE_EDITOR")
    monkeypatch.setattr("hive_ide.config.shutil.which", lambda name: "/bin/micro")
    assert _editor_argv({}) == ["micro"]
    monkeypatch.setattr("hive_ide.config.shutil.which", lambda name: None)
    assert _editor_argv({}) == ["less"]


def test_bundled_driver_capabilities_are_explicit():
    drivers = bundled_drivers()
    assert set(drivers) == {"claude", "codex", "antigravity", "term"}
    assert drivers["claude"].resolve(
        name="X", working_dir="/tmp", conversation_reference=None
    )["launch_argv"] == ["claude", "--name", "X"]
    assert drivers["claude"].resolve(
        name="X", working_dir="/tmp", conversation_reference="abc"
    )["launch_argv"] == ["claude", "--resume", "abc", "--name", "X"]
    assert drivers["codex"].resolve(
        name="X", working_dir="/tmp", conversation_reference="abc"
    )["launch_argv"] == ["codex", "resume", "--no-daemon", "-C", "/tmp", "abc"]
    assert drivers["antigravity"].resolve(
        name="X", working_dir="/tmp", conversation_reference="continue"
    )["resume"]["strategy"] == "workspace_continue"
    assert drivers["term"].resolve(
        name="X", working_dir="/tmp", conversation_reference=None
    )["capabilities"] == ["launch"]


def test_codex_launches_run_without_the_shared_app_server():
    """Every codex pane, new or resumed, runs its own server so hooks carry its env."""
    codex = bundled_drivers()["codex"]
    assert codex.resolve(
        name="X", working_dir="/tmp", conversation_reference=None
    )["launch_argv"] == ["codex", "--no-daemon"]
    assert codex.resolve(
        name="X", working_dir="/tmp", conversation_reference="abc"
    )["launch_argv"] == ["codex", "resume", "--no-daemon", "-C", "/tmp", "abc"]


def test_configured_codex_command_keeps_no_daemon_without_duplicating_it():
    registry = configured_registry(
        {
            "drivers": {
                "codex": {"command": ["codex", "--no-daemon", "-m", "o3"]},
                "other": {"command": ["other-agent"]},
            }
        },
        plugins=False,
    )
    assert registry.get("codex").resolve(
        name="X", working_dir="/tmp", conversation_reference=None
    )["launch_argv"] == ["codex", "--no-daemon", "-m", "o3"]
    assert configured_registry(
        {"drivers": {"codex": {"command": ["codex", "-m", "o3"]}}}, plugins=False
    ).get("codex").resolve(
        name="X", working_dir="/tmp", conversation_reference=None
    )["launch_argv"] == ["codex", "-m", "o3", "--no-daemon"]
    assert registry.get("other").resolve(
        name="X", working_dir="/tmp", conversation_reference=None
    )["launch_argv"] == ["other-agent"]


def test_frame_internal_commands_use_selected_environment_modules(tmp_path):
    store = StateStore(tmp_path, tmp_path / "workspace")
    frame = Frame(store)
    command = frame._module("sidebar", ["--example"])
    assert " -m hive_ide.sidebar " in f" {command} "
    assert " -I " not in f" {command} "
    assert "hive-ide" not in shlex.split(command)[1:]
    sidebar = frame._sidebar_command(
        {
            "id": "abc",
            "name": "TEST",
            "working_dir": store.workspace_key,
            "source": {"interpreter": sys.executable},
        }
    )
    assert "--state-home" in sidebar
    assert "--workspace-key" in sidebar
    assert "--session-id abc" in sidebar
    assert "#{window_active}" in sidebar
    assert "guard=$!" in sidebar
    assert 'kill "$pid"' in sidebar
    assert 'wait "$guard"' in sidebar
    assert '[ "$out" = 1 ]' in sidebar
    assert "grep -qx 1" not in sidebar
    # The hidden branch still SLEEPS rather than spins — but the sleep is now a
    # backstop the switch hook can cut short, not the activation path. `else sleep
    # 1` was the old shape, and it cost four processes per hidden window per
    # second. The three parts that make the new one safe: a long nap, the trap
    # that keeps SIGUSR1 from killing the shell, and a waited-on background sleep
    # so the trap can interrupt it.
    assert f"else hive_ide_nap={Frame.SIDEBAR_NAP_SECONDS}" in sidebar
    assert "trap 'hive_ide_woke=1' USR1" in sidebar
    assert 'wait "$hive_ide_sleeper"' in sidebar
    assert "sleep 1;" not in sidebar, "the one-second hidden poll is back"


def test_frame_exports_legacy_hive_activity_environment(tmp_path):
    workspace = tmp_path / "workspace"
    skill_dir = workspace / ".skills" / "hive-ide"
    skill_dir.mkdir(parents=True)
    store = StateStore(tmp_path / "state", workspace)
    frame = Frame(store)
    env = frame._environment(
        {
            "id": "abc",
            "name": "DEPLOY",
            "working_dir": store.workspace_key,
            "source": {"kind": "stable"},
            "host": {"hive": {"repo": "team-repo"}},
        }
    )

    assert f"HIVE_IDE_REPO=team-repo" in env
    assert f"HIVE_IDE_SKILL_DIR={skill_dir}" in env


def test_frame_normalizes_resize_behavior(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    frame = Frame(StateStore(tmp_path / "state", workspace))
    calls: list[list[str]] = []

    def fake_tmux(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frame, "tmux", fake_tmux)
    monkeypatch.setattr(frame, "windows", lambda: {"one": "@1", "two": "@2"})

    frame._normalize_resize_behavior()

    assert ["set-option", "-g", "window-size", "latest"] in calls
    assert ["set-window-option", "-g", "aggressive-resize", "off"] in calls
    assert ["set-window-option", "-t", "@1", "aggressive-resize", "off"] in calls
    assert ["set-window-option", "-t", "@2", "aggressive-resize", "off"] in calls


def test_cli_runs_from_normal_python_environment():
    result = subprocess.run(
        [sys.executable, "-m", "hive_ide.cli", "version"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["protocol_version"] == PROTOCOL_VERSION
    assert document["schema_version"] == SCHEMA_VERSION


def test_python_command_centralizes_internal_launch_policy():
    assert PythonCommand.cli_argv(["version"], python="/py") == [
        "/py",
        "-m",
        "hive_ide.cli",
        "version",
    ]
    command = PythonCommand.module_command("sidebar", ["--example"], python="/py")
    assert command == "/py -m hive_ide.sidebar --example"
    assert " -I " not in f" {command} "


def test_hook_writes_status_and_conversation_reference(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["codex"]
    record = store.create_session(
        name="HOOK",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="HOOK", working_dir=str(workspace), conversation_reference=None
        ),
    )
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)
    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "waiting",
            "--driver",
            "codex",
            '{"thread-id":"conversation-1"}',
        ]
    ) == 0
    status = store.read("status", record["id"])
    assert status["state"] == "waiting"
    assert status["conversation_reference"] == "conversation-1"
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["codex"] == "conversation-1"
    # The LAUNCH is not rendered from an event — an event observes a
    # conversation, and `resume_ids` is where an observation belongs. The
    # command catches up in `ConversationGuard`, at launch time, where the
    # session's own drivers are known.
    assert updated["driver"]["resume"]["reference"] is None
    assert "conversation-1" not in updated["driver"]["launch_argv"]

    ConversationGuard(store).check(updated, working_dir=str(workspace), apply=True)

    launched = store.find_session(record["id"])["driver"]
    assert launched["resume"]["reference"] == "conversation-1"
    assert launched["launch_argv"] == [
        "codex",
        "resume",
        "--no-daemon",
        "-C",
        str(workspace),
        "conversation-1",
    ]


def test_hook_updates_current_driver_when_clear_changes_claude_session(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["claude"]
    record = store.create_session(
        name="HOOK",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="HOOK", working_dir=str(workspace), conversation_reference="manual-1"
        ),
    )
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    # A `/clear` announces itself with `SessionStart`, which proves nothing about
    # whether the new conversation has held a word. The status dot follows it
    # immediately; the resume reference does not, because an id that has had no
    # turn must not displace one that has (the 2026-11-22 DJ DEV incident).
    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "waiting",
            "--driver",
            "claude",
            '{"session_id":"background-1","hook_event_name":"SessionStart"}',
        ]
    ) == 0

    status = store.read("status", record["id"])
    assert status["conversation_reference"] == "background-1"
    held = store.find_session(record["id"])
    assert held["driver"]["resume"]["reference"] == "manual-1"
    assert held["agents"]["resume_ids"]["claude"] == "manual-1"

    # The first prompt in the cleared conversation is the proof, and the record
    # switches then — keeping the displaced reference for the guard to fall back
    # to if the new one is ever lost.
    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "claude",
            '{"session_id":"background-1","hook_event_name":"UserPromptSubmit"}',
        ]
    ) == 0

    status = store.read("status", record["id"])
    assert status["conversation_reference"] == "background-1"
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == "background-1"
    assert updated["agents"]["resume_history"]["claude"] == ["manual-1"]
    # Recorded, not yet launched: the command still resumes the conversation it
    # was started on until the next launch renders it.
    assert updated["driver"]["resume"]["reference"] == "manual-1"

    ConversationGuard(store).check(
        updated, working_dir=str(workspace), apply=True
    )

    updated = store.find_session(record["id"])
    assert updated["driver"]["resume"]["reference"] == "background-1"
    assert updated["driver"]["launch_argv"] == [
        "claude",
        "--resume",
        "background-1",
        "--name",
        "HOOK",
    ]


def test_hook_adopts_visible_tmux_pane_when_ide_env_is_missing(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["claude"]
    record = store.create_session(
        name="HOOK",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="HOOK", working_dir=str(workspace), conversation_reference="manual-1"
        ),
    )
    monkeypatch.delenv("HIVE_IDE_WORKSPACE_KEY", raising=False)
    monkeypatch.delenv("HIVE_IDE_SESSION_ID", raising=False)
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setenv("TMUX_PANE", "%7")

    def fake_run(argv, **kwargs):
        # The one query now carries a third field, the pane's own pid, which says
        # whether this process really runs in that pane or merely inherited its
        # id. Here it IS the pane — that is what "adopts the visible pane" means —
        # so the pid answers as an ancestor of this process: itself.
        assert argv == [
            "tmux",
            "display-message",
            "-p",
            "-t",
            "%7",
            "#{@hive_ide_workspace_key}\t#{@hive_ide_session_id}\t#{pane_pid}",
        ]
        return subprocess.CompletedProcess(
            argv, 0, f"{store.workspace_key}\t{record['id']}\t{os.getpid()}\n", ""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "waiting",
            "--driver",
            "claude",
            '{"session_id":"visible-pane-1","hook_event_name":"Stop"}',
        ]
    ) == 0

    status = store.read("status", record["id"])
    assert status["conversation_reference"] == "visible-pane-1"
    updated = store.find_session(record["id"])
    assert updated["last_active"] == status["observed_at"]
    assert updated["agents"]["resume_ids"]["claude"] == "visible-pane-1"
    assert updated["driver"]["resume"]["reference"] == "manual-1"  # rendered at launch


def test_hook_prefers_visible_tmux_pane_over_stale_session_environment(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["claude"]
    stale = store.create_session(
        name="STALE",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="STALE", working_dir=str(workspace), conversation_reference="stale-1"
        ),
    )
    visible = store.create_session(
        name="VISIBLE",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="VISIBLE", working_dir=str(workspace), conversation_reference="visible-1"
        ),
    )
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", stale["id"])
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", "hive-ide-test")
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/hive-ide-test,42,0")
    monkeypatch.setenv("TMUX_PANE", "%7")

    def fake_run(argv, **kwargs):
        if "run-shell" in argv:
            # Relay unavailable, so this originating hop performs the write itself.
            return subprocess.CompletedProcess(argv, 1, "", "no server")
        return subprocess.CompletedProcess(
            argv, 0, f"{store.workspace_key}\t{visible['id']}\n", ""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "claude",
            '{"session_id":"visible-pane-2"}',
        ]
    ) == 0

    assert store.read("status", stale["id"]) is None
    visible_status = store.read("status", visible["id"])
    assert visible_status["conversation_reference"] == "visible-pane-2"
    assert store.find_session(stale["id"])["driver"]["resume"]["reference"] == "stale-1"
    assert (
        store.find_session(visible["id"])["agents"]["resume_ids"]["claude"]
        == "visible-pane-2"
    )


def test_hook_routes_an_owned_conversation_to_its_owner(tmp_path, monkeypatch):
    """An inherited identity must not divert another session's activity.

    Codex runs every TUI's hooks as children of one shared app-server daemon that
    keeps the environment of whichever pane first started it, so events arrive
    wearing the wrong session id. The conversation reference is minted per event by
    the agent itself, so it outranks the environment: the event lands on the
    session that owns the conversation, and the misnamed session gets nothing.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    driver = bundled_drivers()["codex"]
    owner = store.create_session(
        name="HIVE IDE PYPI",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="HIVE IDE PYPI",
            working_dir=str(workspace),
            conversation_reference="shared-codex",
        ),
    )
    target = store.create_session(
        name="HIVE DRIVE",
        working_dir=workspace,
        source=_source(),
        driver=driver.resolve(
            name="HIVE DRIVE", working_dir=str(workspace), conversation_reference=None
        ),
    )
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", target["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "codex",
            '{"thread-id":"shared-codex"}',
        ]
    ) == 0

    # The event belongs to the owner, not to the session the environment named.
    assert store.read("status", target["id"]) is None
    assert store.read("status", owner["id"])["conversation_reference"] == "shared-codex"
    misnamed = store.find_session(target["id"])
    assert "codex" not in misnamed.get("agents", {}).get("resume_ids", {})
    assert misnamed["driver"]["resume"]["reference"] is None
    assert store.find_session(owner["id"])["driver"]["resume"]["reference"] == "shared-codex"


def test_hook_relay_uses_tmux_server_when_available(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="RELAY",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", "hive-ide-test")
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr("hive_ide.hook.subprocess.run", fake_run)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "waiting",
            "--driver",
            "term",
            "{}",
        ]
    ) == 0
    assert store.read("status", record["id"]) is None
    argv, kwargs = calls[0]
    assert argv[:5] == ["tmux", "-L", "hive-ide-test", "run-shell", "-b"]
    assert kwargs["capture_output"] is True
    command = argv[5]
    assert "HIVE_IDE_WORKSPACE_KEY=" in command
    assert "HIVE_IDE_SESSION_ID=" in command
    assert "--state waiting --driver term --relayed '{}'" in command


def test_repair_rehomes_missing_working_dir_to_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    missing = tmp_path / "gone"
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="STALE",
        working_dir=missing,
        source=_source(),
        driver=_term(),
    )
    original_last_active = record["last_active"]
    calls = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, rec, **_kw: calls.append(rec["working_dir"]) or True)
    monkeypatch.setattr(Frame, "windows", lambda _self: {})
    monkeypatch.setattr(Frame, "bind_keys", lambda _self: None)

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["working_dir"] == str(workspace.resolve())
    assert calls == [str(workspace.resolve())]
    updated = store.find_session(record["id"])
    assert updated["working_dir"] == str(workspace.resolve())
    assert updated["last_active"] == original_last_active
    assert updated["host"]["repair"]["previous_working_dir"] == str(missing.resolve())


def test_repair_migrates_stale_legacy_plan_key(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="STALE LEGACY",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    record["host"] = {
        "hive": {
            "legacy_record": {
                "plan": "plans/stale.md",
                "plan_status": "done",
                "subagents": {"running": 1},
                "worktree_merged": True,
            }
        }
    }
    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: True)

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert "host: removed dead legacy_record.plan" in result["actions"]
    legacy = store.find_session(record["id"])["host"]["hive"]["legacy_record"]
    assert "plan" not in legacy
    assert legacy["plan_status"] == "done"
    assert legacy["subagents"] == {"running": 1}
    assert legacy["worktree_merged"] is True


def test_repair_reports_source_interpreter_that_cannot_import_package(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    broken_python = tmp_path / "broken-python"
    broken_python.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    broken_python.chmod(0o755)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="BROKEN SOURCE",
        working_dir=workspace,
        source={"kind": "dev", "interpreter": str(broken_python), "version": "old"},
        driver=_term(),
    )
    ensured = []
    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: ensured.append(True))

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is False
    assert ensured == []
    assert result["errors"] == [
        "source interpreter invalid: "
        f"Interpreter {broken_python.resolve()} cannot import hive_ide. "
        "Install the package into that environment."
    ]
    stored_error = store.read("errors", record["id"])
    assert "source interpreter invalid" in stored_error["detail"]


def test_repair_accepts_importable_source_interpreter(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="GOOD SOURCE",
        working_dir=workspace,
        source={"kind": "dev", "interpreter": sys.executable, "version": "test"},
        driver=_term(),
    )
    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: True)

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["errors"] == []


def test_repair_refreshes_resume_command_after_rehoming_working_dir(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    missing = tmp_path / "gone"
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="STALE CODEX",
        working_dir=missing,
        source=_source(),
        driver={
            "id": "codex",
            "label": "Codex",
            "capabilities": ["launch", "resume", "status", "conversation_check"],
            "launch_argv": ["codex", "resume", "-C", str(missing), "conversation-1"],
            "resume": {"strategy": "conversation_id", "reference": "conversation-1"},
        },
    )

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: True)
    monkeypatch.setattr(Frame, "windows", lambda _self: {})

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert "driver: refreshed launch command" in result["actions"]
    updated = store.find_session(record["id"])
    assert updated["working_dir"] == str(workspace.resolve())
    assert updated["driver"]["launch_argv"] == [
        "codex",
        "resume",
        "--no-daemon",
        "-C",
        str(workspace.resolve()),
        "conversation-1",
    ]


def test_repair_warns_for_live_agent_without_status_hooks(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="HOOKLESS",
        working_dir=workspace,
        source=_source(),
        driver={
            "id": "codex",
            "label": "Codex",
            "capabilities": ["launch", "resume", "status"],
            "launch_argv": ["codex"],
        },
    )
    original_last_active = record["last_active"]

    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(
        record, apply=False
    )

    assert result["ok"] is True
    assert result["warnings"] == [
        "status hooks have not reported for this live agent pane; "
        "visible chat activity may not update sidebar status or order "
        "until the agent pane is restarted with the current hook environment"
    ]
    assert store.find_session(record["id"])["last_active"] == original_last_active


def test_repair_warns_for_stale_partial_status_hooks(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="STALE HOOK",
        working_dir=workspace,
        source=_source(),
        driver={
            "id": "codex",
            "label": "Codex",
            "capabilities": ["launch", "resume", "status"],
            # The command has to CARRY what the resume block names: a bare
            # `codex` beside `strategy: conversation_id` cannot reach
            # `conversation-1`, so it no longer claims it, and this test would
            # stop exercising a session with a remembered reference at all.
            "launch_argv": [
                "codex", "resume", "-C", str(workspace.resolve()), "conversation-1",
            ],
            "resume": {"strategy": "conversation_id", "reference": "conversation-1"},
        },
    )
    record["last_active"] = "2026-07-31T11:04:39+00:00"
    store.write("sessions", record["id"], record)
    store.write(
        "status",
        record["id"],
        {
            "schema_version": SCHEMA_VERSION,
            "workspace_key": store.workspace_key,
            "session_id": record["id"],
            "driver": "codex",
            "state": "working",
            "observed_at": "2026-07-31T10:51:25+00:00",
            "conversation_reference": None,
        },
    )

    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(
        record, apply=False
    )

    assert result["ok"] is True
    assert result["warnings"] == [
        "status hook observed_at is older than session last_active; "
        "activity ordering may be stale until the agent emits a fresh status event",
        "status hook did not report the remembered conversation reference; "
        "resume still uses the session record, but status diagnostics are partial",
    ]


def test_cli_repair_repairs_missing_working_dir_before_build(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    missing = tmp_path / "removed"
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="STALE",
        working_dir=missing,
        source=_source(),
        driver=_term(),
    )
    ensured = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, rec, **_kw: ensured.append(rec["working_dir"]) or True)
    monkeypatch.setattr(Frame, "windows", lambda _self: {})
    monkeypatch.setattr(Frame, "bind_keys", lambda _self: None)

    assert main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            str(workspace),
            "repair",
            "--session-id",
            record["id"],
        ]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["actions"][0].startswith("working_dir:")
    assert ensured == [str(workspace.resolve())]


def test_cli_repair_name_overrides_ambient_session_id(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    current = store.create_session(
        name="CURRENT",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    target = store.create_session(
        name="HIVE DRIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    repaired = []

    def fake_repair(_self, record, *, apply=True):
        repaired.append((record["id"], apply))
        return {"ok": True, "session_id": record["id"], "name": record["name"]}

    monkeypatch.setenv("HIVE_IDE_SESSION_ID", current["id"])
    monkeypatch.setattr(SessionRepair, "repair", fake_repair)
    monkeypatch.setattr(Frame, "bind_keys", lambda _self: None)

    assert main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            str(workspace),
            "repair",
            "--name",
            "HIVE DRIVE",
            "--dry-run",
        ]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == target["id"]
    assert repaired == [(target["id"], False)]


def test_cli_repair_does_not_rebind_frame_keys(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )

    monkeypatch.setattr(
        SessionRepair,
        "repair",
        lambda _self, rec, *, apply=True: {
            "ok": True,
            "session_id": rec["id"],
            "name": rec["name"],
            "applied": apply,
        },
    )
    monkeypatch.setattr(
        Frame,
        "bind_keys",
        lambda _self: pytest.fail("repair must not rebind frame keys"),
    )

    assert main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            str(workspace),
            "repair",
            "--session-id",
            record["id"],
        ]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == record["id"]
    assert payload["applied"] is True


def test_repair_rebuilds_window_when_required_pane_is_missing(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="BROKEN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "plan": "%3"},
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["window: rebuilt for missing panes: agent"]
    assert rebuilt == [record["id"]]


def test_repair_restores_missing_plan_without_rebuilding_live_agent(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="BROKEN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    restored = []
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2"},
    )
    monkeypatch.setattr(
        Frame,
        "restore_missing_panes",
        lambda _self, _record, missing: restored.extend(missing) or tuple(missing),
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["window: restored panes: plan"]
    assert restored == ["plan"]
    assert rebuilt == []


def test_repair_retitles_healthy_existing_window(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    retitled = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "pane_hive_ide_env", lambda _self, _pane_id: {})
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: None)
    monkeypatch.setattr(
        Frame,
        "retitle_panes",
        lambda _self, repaired: retitled.append(repaired["id"]) or True,
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == [
        "sidebar: refreshed hidden-aware wrapper",
        "window: retitled panes",
    ]
    assert retitled == [record["id"]]


def test_repair_reapplies_columns_for_healthy_existing_window(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    calls: list[list[str]] = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "pane_hive_ide_env", lambda _self, _pane_id: {})
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: None)
    monkeypatch.setattr(Frame, "refresh_sidebar_if_needed", lambda _self, _record: False)
    monkeypatch.setattr(Frame, "retitle_panes", lambda _self, _record: False)

    def fake_tmux(
        _self,
        args: list[str],
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:2] == ["list-panes", "-t"] and any(
            "#{pane_current_path}" in arg for arg in args
        ):
            rows = "\n".join(
                [
                    f"sidebar\t%1\t{workspace}",
                    f"agent\t%2\t{workspace}",
                    f"plan\t%3\t{workspace}",
                ]
            )
            return subprocess.CompletedProcess(args, 0, rows + "\n", "")
        if args[:2] == ["list-panes", "-t"] and any(
            "#{pane_index}" in arg for arg in args
        ):
            return subprocess.CompletedProcess(
                args,
                0,
                "0\t%1\tsidebar\n1\t%2\tagent\n2\t%3\tplan\n",
                "",
            )
        if args[:2] == ["list-panes", "-t"] and any(
            "#{@hive_ide_pane}" in arg and "#{pane_id}" in arg for arg in args
        ):
            return subprocess.CompletedProcess(
                args,
                0,
                "sidebar\t%1\nagent\t%2\nplan\t%3\n",
                "",
            )
        if args == ["display-message", "-p", "-t", "@7", "#{window_width}"]:
            return subprocess.CompletedProcess(args, 0, "206\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(Frame, "tmux", fake_tmux)

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == []
    assert ["resize-pane", "-t", "%1", "-x", "20"] in calls
    assert ["resize-pane", "-t", "%3", "-x", "86"] in calls
    assert not any(call[:1] == ["kill-window"] for call in calls)
    assert not any(call[:3] == ["respawn-pane", "-k", "-t"] for call in calls)


def test_repair_refreshes_stale_sidebar_wrapper_without_rebuilding(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    refreshed = []
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "pane_hive_ide_env", lambda _self, _pane_id: {})
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: None)
    monkeypatch.setattr(
        Frame,
        "refresh_sidebar_if_needed",
        lambda _self, repaired: refreshed.append(repaired["id"]) or True,
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )
    monkeypatch.setattr(Frame, "retitle_panes", lambda _self, _record: False)
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["sidebar: refreshed hidden-aware wrapper"]
    assert refreshed == [record["id"]]
    assert rebuilt == []


def test_frame_refresh_sidebar_respawns_only_sidebar_pane(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source={"interpreter": sys.executable},
        driver=_term(),
    )
    frame = Frame(store)
    calls: list[list[str]] = []

    def fake_tmux(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frame, "tmux", fake_tmux)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"sidebar": "%1"})
    monkeypatch.setattr(frame, "_sidebar_wrapper_is_stale", lambda _pane_id: True)

    assert frame.refresh_sidebar_if_needed(record) is True

    respawns = [call for call in calls if call[:3] == ["respawn-pane", "-k", "-t"]]
    assert len(respawns) == 1
    assert respawns[0][3] == "%1"
    assert not any(call[:3] == ["respawn-pane", "-k", "-t"] and call[3] != "%1" for call in calls)
    assert "#{window_active}" in " ".join(respawns[0])
    assert any(call[:4] == ["set-option", "-p", "-t", "%1"] and call[4] == "@hive_ide_sidebar_source" for call in calls)


def test_frame_refresh_sidebar_when_source_marker_is_stale(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source={"kind": "stable", "interpreter": sys.executable, "version": "1.2.3"},
        driver=_term(),
    )
    frame = Frame(store)
    calls: list[list[str]] = []

    def fake_tmux(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ["display-message", "-p", "-t"]:
            return subprocess.CompletedProcess(args, 0, "old-marker\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frame, "tmux", fake_tmux)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"sidebar": "%1"})
    monkeypatch.setattr(frame, "_sidebar_wrapper_is_stale", lambda _pane_id: False)

    assert frame.refresh_sidebar_if_needed(record) is True

    respawns = [call for call in calls if call[:3] == ["respawn-pane", "-k", "-t"]]
    assert len(respawns) == 1
    source_tags = [call for call in calls if call[:5] == ["set-option", "-p", "-t", "%1", "@hive_ide_sidebar_source"]]
    assert source_tags
    assert '"version":"1.2.3"' in source_tags[-1][-1]


def test_repair_preserves_live_panes_when_only_cwd_differs(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old_worktree = tmp_path / "old-worktree"
    old_worktree.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                f"sidebar\t%1\t{old_worktree}\n"
                f"agent\t%2\t{old_worktree}\n"
                f"plan\t%3\t{old_worktree}\n"
            ),
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["window: pane cwd differs; live panes preserved"]
    assert result["warnings"] == [
        f"sidebar pane cwd differs from session working_dir: {old_worktree} != "
        f"{workspace.resolve()}; repair preserves the live pane",
        f"agent pane cwd differs from session working_dir: {old_worktree} != "
        f"{workspace.resolve()}; repair preserves the live pane",
        f"plan pane cwd differs from session working_dir: {old_worktree} != "
        f"{workspace.resolve()}; repair preserves the live pane",
    ]
    assert rebuilt == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_repair_respawns_non_terminal_agent_pane_that_fell_back_to_shell(
    tmp_path, monkeypatch, platform
):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ConversationHolders, "snapshot", staticmethod(lambda: [(123, 1, "fish")]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CLAUDE",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CLAUDE",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    record["source"] = {}
    respawned = []
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: "fish")
    monkeypatch.setattr(Frame, "agent_pane_pid", lambda _self, _record: 123)
    monkeypatch.setattr(
        Frame,
        "_process_tree",
        lambda _pid: [123],
    )
    monkeypatch.setattr(
        SessionRepair,
        "_process_cmdline",
        lambda _pid: None,
    )
    monkeypatch.setattr(
        Frame,
        "respawn_agent",
        lambda _self, repaired, pane_id: respawned.append((repaired["id"], pane_id)) or True,
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                f"sidebar\t%1\t{workspace}\n"
                f"agent\t%2\t{workspace}\n"
                f"plan\t%3\t{workspace}\n"
            ),
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["agent: respawned exited driver pane"]
    assert respawned == [(record["id"], "%2")]
    assert rebuilt == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_repair_preserves_shell_wrapper_with_live_driver_child(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ConversationHolders, "snapshot", staticmethod(lambda: [
        (123, 1, "sh"), (456, 123, "node /fixture/bin/codex resume conversation-1"),
    ]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CODEX",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CODEX",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    record["source"] = {}
    respawned = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: "sh")
    monkeypatch.setattr(Frame, "agent_pane_pid", lambda _self, _record: 123)
    monkeypatch.setattr(
        Frame,
        "_process_tree",
        lambda _pid: [123, 456],
    )
    monkeypatch.setattr(
        SessionRepair,
        "_process_cmdline",
        lambda _pid: "node /home/test/.npm/bin/codex resume conversation-1",
    )
    monkeypatch.setattr(
        Frame,
        "respawn_agent",
        lambda _self, repaired, pane_id: respawned.append((repaired["id"], pane_id)) or True,
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                f"sidebar\t%1\t{workspace}\n"
                f"agent\t%2\t{workspace}\n"
                f"plan\t%3\t{workspace}\n"
            ),
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert "agent: respawned exited driver pane" not in result["actions"]
    assert respawned == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_repair_preserves_intentionally_sleeping_shell_agent(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ConversationHolders, "snapshot", staticmethod(lambda: [(123, 1, "sh")]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CODEX",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CODEX",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    record["source"] = {}
    record["sleep"] = {"state": "sleeping", "slept_at": "2026-08-20T00:00:00+00:00"}
    respawned = []
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: "sh")
    monkeypatch.setattr(Frame, "agent_pane_pid", lambda _self, _record: 123)
    monkeypatch.setattr(Frame, "_process_tree", lambda _pid: [123])
    monkeypatch.setattr(SessionRepair, "_process_cmdline", lambda _pid: None)
    monkeypatch.setattr(
        Frame,
        "respawn_agent",
        lambda _self, repaired, pane_id: respawned.append((repaired["id"], pane_id)) or True,
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                f"sidebar\t%1\t{workspace}\n"
                f"agent\t%2\t{workspace}\n"
                f"plan\t%3\t{workspace}\n"
            ),
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["agent: sleeping; exited driver pane preserved"]
    assert respawned == []
    assert rebuilt == []


def test_repair_does_not_build_missing_sleeping_window(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CODEX",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CODEX",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    record["source"] = {}
    record["sleep"] = {"state": "sleeping", "slept_at": "2026-08-20T00:00:00+00:00"}
    ensured = []

    monkeypatch.setattr(Frame, "windows", lambda _self: {})
    monkeypatch.setattr(
        Frame,
        "ensure",
        lambda _self, _record, **_kw: ensured.append(_record["id"]) or False,
    )
    monkeypatch.setattr(Frame, "role_panes", lambda _self, _session_id: {})
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: None)
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["window: sleeping; not built"]
    assert ensured == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_repair_preserves_shell_wrapper_with_nested_live_driver_child(
    tmp_path, monkeypatch, platform
):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ConversationHolders, "snapshot", staticmethod(lambda: [
        (123, 1, "sh"), (456, 123, "python3 wrapper.py"),
        (789, 456, "node /fixture/bin/codex resume conversation-1"),
    ]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CODEX",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CODEX",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    record["source"] = {}
    respawned = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: "sh")
    monkeypatch.setattr(Frame, "agent_pane_pid", lambda _self, _record: 123)
    monkeypatch.setattr(Frame, "_process_tree", lambda _pid: [123, 456, 789])
    monkeypatch.setattr(
        SessionRepair,
        "_process_cmdline",
        lambda pid: {
            456: "python3 wrapper.py",
            789: "node /home/test/.npm/bin/codex resume conversation-1",
        }.get(pid),
    )
    monkeypatch.setattr(
        Frame,
        "respawn_agent",
        lambda _self, repaired, pane_id: respawned.append((repaired["id"], pane_id)) or True,
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                f"sidebar\t%1\t{workspace}\n"
                f"agent\t%2\t{workspace}\n"
                f"plan\t%3\t{workspace}\n"
            ),
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert "agent: respawned exited driver pane" not in result["actions"]
    assert respawned == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_repair_preserves_live_shell_driver_despite_stale_agent_env(
    tmp_path, monkeypatch, platform
):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ConversationHolders, "snapshot", staticmethod(lambda: [
        (123, 1, "sh"), (456, 123, "node /fixture/bin/codex resume conversation-1"),
    ]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    store = StateStore(state, workspace)
    owner = store.create_session(
        name="OWNER",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    record = store.create_session(
        name="CODEX",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CODEX",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    record["source"] = {}
    rebuilt = []
    respawned = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: "sh")
    monkeypatch.setattr(Frame, "agent_pane_pid", lambda _self, _record: 123)
    monkeypatch.setattr(
        Frame,
        "pane_hive_ide_env",
        lambda _self, _pane_id: {"HIVE_IDE_SESSION_ID": owner["id"]},
    )
    monkeypatch.setattr(
        Frame,
        "_process_tree",
        lambda _pid: [123, 456],
    )
    monkeypatch.setattr(
        SessionRepair,
        "_process_cmdline",
        lambda _pid: "node /home/test/.npm/bin/codex resume conversation-1",
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )
    monkeypatch.setattr(
        Frame,
        "respawn_agent",
        lambda _self, repaired, pane_id: respawned.append((repaired["id"], pane_id)) or True,
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                f"sidebar\t%1\t{workspace}\n"
                f"agent\t%2\t{workspace}\n"
                f"plan\t%3\t{workspace}\n"
            ),
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == [
        "agent: stale environment observed; live driver preserved"
    ]
    assert any("repair will rebuild the window" in warning for warning in result["warnings"])
    assert rebuilt == []
    assert respawned == []


def test_repair_does_not_respawn_terminal_session_shell_pane(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="TERM",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    respawned = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "agent_pane_command", lambda _self, _record: "bash")
    monkeypatch.setattr(
        Frame,
        "respawn_agent",
        lambda _self, repaired, pane_id: respawned.append((repaired["id"], pane_id)) or True,
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                f"sidebar\t%1\t{workspace}\n"
                f"agent\t%2\t{workspace}\n"
                f"plan\t%3\t{workspace}\n"
            ),
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert "agent: respawned exited driver pane" not in result["actions"]
    assert respawned == []


def test_repair_dry_run_reports_deleted_sidebar_cwd(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    deleted = tmp_path / "removed-worktree"
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )

    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=f"sidebar\t%1\t{deleted} (deleted)\nagent\t%2\t{workspace}\nplan\t%3\t{workspace}\n",
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(
        record, apply=False
    )

    assert result["ok"] is True
    assert result["actions"] == []
    assert result["warnings"] == [
        f"sidebar pane cwd no longer exists: {deleted} (deleted); "
        "repair will respawn that pane in place"
    ]


def test_repair_respawns_only_the_sidebar_pane_with_deleted_cwd(tmp_path, monkeypatch):
    """A vanished sidebar/plan cwd costs that pane, never the agent's window."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    deleted = tmp_path / "removed-worktree"
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    rebuilt = []
    respawned = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )
    monkeypatch.setattr(
        Frame,
        "respawn_role_pane",
        lambda _self, _record, role, pane_id: respawned.append((role, pane_id)) or True,
    )
    monkeypatch.setattr(Frame, "refresh_sidebar_if_needed", lambda _self, _record: False)
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=f"sidebar\t%1\t{deleted} (deleted)\nagent\t%2\t{workspace}\nplan\t%3\t{workspace}\n",
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["sidebar pane: respawned (cwd was deleted)"]
    assert result["rebuilt"] is False
    assert result["deferred"] == []
    assert respawned == [("sidebar", "%1")]
    assert rebuilt == []
    stages = [entry["stage"] for entry in store.read("repairs", record["id"])["entries"]]
    assert stages == ["planned", "completed"]


def test_repair_rebuilds_window_with_deleted_agent_cwd(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    deleted = tmp_path / "removed-worktree"
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )
    monkeypatch.setattr(
        Frame,
        "respawn_role_pane",
        lambda _self, _record, role, _pane_id: pytest.fail(f"must not respawn {role}"),
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=f"sidebar\t%1\t{workspace}\nagent\t%2\t{deleted} (deleted)\nplan\t%3\t{workspace}\n",
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["window: rebuilt for deleted pane cwd: agent"]
    assert result["rebuilt"] is True
    assert rebuilt == [record["id"]]
    assert (
        f"agent pane cwd no longer exists: {deleted} (deleted); "
        "repair will rebuild the window from the session record"
    ) in result["warnings"]


def test_repair_rebuilds_window_with_stale_agent_environment(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    owner = store.create_session(
        name="HIVE DRIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    record = store.create_session(
        name="HIVE IDE PYPI",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(
        Frame,
        "pane_hive_ide_env",
        lambda _self, _pane_id: {"HIVE_IDE_SESSION_ID": owner["id"]},
    )
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda _self, _args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=(
                f"sidebar\t%1\t{workspace}\n"
                f"agent\t%2\t{workspace}\n"
                f"plan\t%3\t{workspace}\n"
            ),
            stderr="",
        ),
    )

    result = SessionRepair(store, Frame(store, socket="test")).repair(record)

    assert result["ok"] is True
    assert result["actions"] == ["window: rebuilt for stale agent environment"]
    assert result["warnings"] == [
        "agent pane environment belongs to another IDE session: "
        f"HIVE DRIVE ({owner['id']}); expected HIVE IDE PYPI ({record['id']}); "
        "repair will rebuild the window"
    ]
    assert rebuilt == [record["id"]]


def test_force_rebuild_replaces_public_rebuild_command(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="TARGET",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    rebuilt = []

    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "windows", lambda _self: {record["id"]: "@7"})
    monkeypatch.setattr(
        Frame,
        "role_panes",
        lambda _self, _session_id: {"sidebar": "%1", "agent": "%2", "plan": "%3"},
    )
    monkeypatch.setattr(Frame, "bind_keys", lambda _self: None)
    monkeypatch.setattr(Frame, "caller_location", lambda _self, _window_id: False)
    monkeypatch.setattr(
        Frame,
        "rebuild",
        lambda _self, repaired: rebuilt.append(repaired["id"]) or _rebuilt(),
    )

    base = ["--state-home", str(store.home), "--workspace-key", str(workspace)]
    assert main([*base, "force-rebuild", "--session-id", record["id"]]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rebuilt"] is True
    assert payload["deferred"] is False
    assert rebuilt == [record["id"]]

    # From inside the window the command refuses outright instead of deferring.
    monkeypatch.setattr(Frame, "caller_location", lambda _self, _window_id: True)
    assert main([*base, "force-rebuild", "--session-id", record["id"]]) == 2
    assert "outside the session window" in capsys.readouterr().err
    assert rebuilt == [record["id"]]

    with pytest.raises(SystemExit) as exc:
        main([*base, "rebuild", "--session-id", record["id"]])
    assert exc.value.code != 0


def test_info_card_surfaces_session_error(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="BROKEN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    error = {
        "summary": "Session needs repair",
        "component": "repair",
        "recovery": "Run hive-ide repair --session-id <id>.",
    }

    rendered = "\n".join(_card(record, {}, error))

    assert "Session needs repair" in rendered
    assert "Run hive-ide repair" in rendered


def test_hook_identity_survives_display_name_change(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="BEFORE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    record["name"] = "AFTER"
    store.write("sessions", record["id"], record)
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_SESSION", "BEFORE")
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "term",
            "{}",
        ]
    ) == 0
    status = store.read("status", record["id"])
    assert status["session_id"] == record["id"]
    assert store.find_session(record["id"])["name"] == "AFTER"


def test_compaction_hooks_set_and_clear_activity(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="COMPACT",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    common = [
        "--state-home",
        str(store.home),
        "--driver",
        "term",
    ]
    assert IdeHook.main([*common, "--activity", "compacting"]) == 0
    activity = store.read("activity", record["id"])
    assert activity["kind"] == "compacting"
    assert activity["state"] == "running"
    assert activity["label"] == "Compacting context"

    assert IdeHook.main([*common, "--activity", "clear"]) == 0
    assert store.read("activity", record["id"]) is None


def test_info_modal_card_uses_framed_sidebar_style(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plan = workspace / "plans" / "feature.md"
    plan.parent.mkdir()
    plan.write_text(
        "# Feature Plan\n\n> - **Kind:** feat\n\n- [x] one\n- [ ] two\n",
        encoding="utf-8",
    )
    record = {
        "id": "abc123",
        "name": "HIVE IDE",
        "working_dir": str(workspace),
        "last_active": "2026-07-28T00:00:00+00:00",
        "driver": {"id": "codex"},
        "plan": {"path": "plans/feature.md"},
        "source": {"kind": "dev", "version": "1.0.0"},
    }
    snapshot = {"sidebar": {"icons": {"drivers": {"codex": "◎"}}}}

    rendered = "\n".join(
        _card(
            record,
            snapshot,
            memory={
                "processes": 4,
                "rss_mb": 256.5,
                "by_kind": {
                    "agent": {"processes": 2, "rss_kb": 200_000},
                    "sidebar": {"processes": 2, "rss_kb": 62_656},
                },
            },
        )
    )

    assert rendered.startswith("╭")
    assert "Hive IDE  HIVE IDE" in rendered
    assert "◎ agent    codex" in rendered
    assert "📁 folder   workspace" in rendered
    assert "📝 plan     Feature Plan" in rendered
    assert "status   feat · 50%" in rendered
    assert "path     plans/feature.md" in rendered
    assert "🧠 memory   256.5 MB / 4 proc" in rendered
    assert "split    agent 195.3 MB · sidebar 61.2 MB" in rendered


def test_info_modal_card_reports_no_live_memory_processes(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    record = {
        "id": "abc123",
        "name": "SLEEPING",
        "working_dir": str(workspace),
        "last_active": "2026-07-28T00:00:00+00:00",
        "driver": {"id": "term"},
        "source": {"kind": "stable", "version": "1.0.0"},
    }

    rendered = "\n".join(_card(record, {}, memory={"processes": 0, "rss_mb": 0.0}))

    assert "🧠 memory   no live processes" in rendered


def test_info_modal_keys_match_old_prefix_map_style():
    rendered = "\n".join(_keys({"keys": {"bindings": {"card": "I"}}}))

    assert rendered.startswith("╭")
    assert "Hive IDE shortcuts   (under your tmux prefix)" in rendered
    assert "<prefix> I   session card" in rendered


def test_current_plan_and_conversation_mutations_are_id_targeted(
    tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="TARGET",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir()
    plan.write_text("# Example\n", encoding="utf-8")

    assert main(["current"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == record["id"]

    assert main(
        [
            "plan-set",
            f"--session-id={record['id']}",
            "--path=plans/example.md",
            "--active-task=Build",
        ]
    ) == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["plan"] == {
        "path": "plans/example.md",
        "active_task": "Build",
    }

    assert main(
        [
            "attach-conversation",
            f"--session-id={record['id']}",
            "--driver=codex",
            "--reference=conversation-1",
        ]
    ) == 0
    attached = json.loads(capsys.readouterr().out)
    assert attached["id"] == record["id"]
    assert attached["driver"]["resume"]["reference"] == "conversation-1"
    assert attached["driver"]["launch_argv"] == [
        "codex",
        "resume",
        "--no-daemon",
        "-C",
        str(workspace),
        "conversation-1",
    ]

    assert main(
        [
            "status-event",
            f"--session-id={record['id']}",
            "--state=working",
            "--driver=codex",
            "--subagents-running=4",
        ]
    ) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["subagents"] == {"running": 4}
    assert status["subagents_running"] == 4


def test_switch_driver_resumes_previous_driver_conversation(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setattr("hive_ide.drivers.shutil.which", lambda command: f"/usr/bin/{command}")
    record = store.create_session(
        name="DM HIVE",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="DM HIVE",
            working_dir=str(workspace),
            conversation_reference="claude-original",
        ),
    )

    assert main(
        [
            "attach-conversation",
            f"--session-id={record['id']}",
            "--driver=codex",
            "--reference=codex-fallback",
        ]
    ) == 0
    codex_record = json.loads(capsys.readouterr().out)
    assert codex_record["driver"]["id"] == "codex"
    assert codex_record["agents"]["resume_ids"] == {
        "claude": "claude-original",
        "codex": "codex-fallback",
    }

    assert main(
        [
            "switch-driver",
            f"--session-id={record['id']}",
            "--driver=claude",
        ]
    ) == 0
    claude_record = json.loads(capsys.readouterr().out)
    assert claude_record["driver"]["id"] == "claude"
    assert claude_record["driver"]["resume"]["reference"] == "claude-original"
    assert claude_record["driver"]["launch_argv"] == [
        "claude",
        "--resume",
        "claude-original",
        "--name",
        "DM HIVE",
    ]
    assert claude_record["agents"]["resume_ids"]["codex"] == "codex-fallback"

    assert main(
        [
            "switch-driver",
            f"--session-id={record['id']}",
            "--driver=codex",
        ]
    ) == 0
    codex_again = json.loads(capsys.readouterr().out)
    assert codex_again["driver"]["id"] == "codex"
    assert codex_again["driver"]["resume"]["reference"] == "codex-fallback"
    assert codex_again["driver"]["launch_argv"] == [
        "codex",
        "resume",
        "--no-daemon",
        "-C",
        str(workspace),
        "codex-fallback",
    ]


def test_switch_driver_does_not_resume_another_sessions_conversation(
    tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setattr("hive_ide.drivers.shutil.which", lambda command: f"/usr/bin/{command}")
    codex = bundled_drivers()["codex"]
    claude = bundled_drivers()["claude"]
    owner = store.create_session(
        name="HIVE IDE PYPI",
        working_dir=workspace,
        source=_source(),
        driver=codex.resolve(
            name="HIVE IDE PYPI",
            working_dir=str(workspace),
            conversation_reference="shared-codex",
        ),
    )
    record = store.create_session(
        name="HIVE DRIVE",
        working_dir=workspace,
        source=_source(),
        driver=claude.resolve(
            name="HIVE DRIVE",
            working_dir=str(workspace),
            conversation_reference="hive-drive-claude",
        ),
    )
    record["agents"]["resume_ids"]["codex"] = "shared-codex"
    store.write("sessions", record["id"], record)

    assert main(
        [
            "switch-driver",
            f"--session-id={record['id']}",
            "--driver=codex",
        ]
    ) == 0
    switched = json.loads(capsys.readouterr().out)
    assert switched["driver"]["id"] == "codex"
    assert switched["driver"]["resume"]["reference"] is None
    assert switched["driver"]["launch_argv"] == ["codex", "--no-daemon"]
    assert "codex" not in switched["agents"]["resume_ids"]
    assert store.find_session(owner["id"])["driver"]["resume"]["reference"] == "shared-codex"


def test_attach_conversation_rejects_reference_owned_by_another_session(
    tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setattr("hive_ide.drivers.shutil.which", lambda command: f"/usr/bin/{command}")
    codex = bundled_drivers()["codex"]
    owner = store.create_session(
        name="HIVE IDE PYPI",
        working_dir=workspace,
        source=_source(),
        driver=codex.resolve(
            name="HIVE IDE PYPI",
            working_dir=str(workspace),
            conversation_reference="shared-codex",
        ),
    )
    target = store.create_session(
        name="HIVE DRIVE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )

    assert main(
        [
            "attach-conversation",
            f"--session-id={target['id']}",
            "--driver=codex",
            "--reference=shared-codex",
        ]
    ) == 2
    err = capsys.readouterr().err
    assert "already attached to session 'HIVE IDE PYPI'" in err
    assert store.find_session(owner["id"])["driver"]["resume"]["reference"] == "shared-codex"


def test_switch_driver_rehomes_worktree_cwd_to_workspace_root(
    tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    worktree = workspace / "worktree" / "feature"
    worktree.mkdir(parents=True)
    store = StateStore(tmp_path / "state", workspace)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setattr(
        "hive_ide.drivers.shutil.which", lambda command: f"/usr/bin/{command}"
    )
    monkeypatch.setattr("hive_ide.cli.Frame.rebuild", lambda _self, _record: _rebuilt())
    record = store.create_session(
        name="FEATURE",
        working_dir=worktree,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="FEATURE",
            working_dir=str(worktree),
            conversation_reference="claude-original",
        ),
    )
    record["agents"]["resume_ids"]["codex"] = "codex-fallback"
    store.write("sessions", record["id"], record)

    assert main(
        [
            "switch-driver",
            f"--session-id={record['id']}",
            "--driver=codex",
        ]
    ) == 0
    switched = json.loads(capsys.readouterr().out)

    assert switched["working_dir"] == str(workspace.resolve())
    assert switched["driver"]["launch_argv"] == [
        "codex",
        "resume",
        "--no-daemon",
        "-C",
        str(workspace.resolve()),
        "codex-fallback",
    ]


def test_switch_driver_handoff_records_context_and_reaches_pane_env(
    tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plan = workspace / "plans" / "handoff.md"
    plan.parent.mkdir()
    plan.write_text("# Handoff\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setattr("hive_ide.drivers.shutil.which", lambda command: f"/usr/bin/{command}")
    record = store.create_session(
        name="DM HIVE",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="DM HIVE",
            working_dir=str(workspace),
            conversation_reference="claude-original",
        ),
        plan={"path": "plans/handoff.md", "active_task": "Phase 26"},
    )

    assert main(
        [
            "attach-conversation",
            f"--session-id={record['id']}",
            "--driver=codex",
            "--reference=codex-fallback",
        ]
    ) == 0
    capsys.readouterr()

    calls = []
    monkeypatch.setattr(
        "hive_ide.cli.Frame.rebuild",
        lambda _self, rec: calls.append(rec) or _rebuilt(),
    )
    assert main(
        [
            "switch-driver",
            f"--session-id={record['id']}",
            "--driver=claude",
            "--handoff",
        ]
    ) == 0
    switched = json.loads(capsys.readouterr().out)
    handoff = switched["handoff"]
    assert handoff["from_driver"] == "codex"
    assert handoff["to_driver"] == "claude"
    assert handoff["previous_resume_reference"] == "codex-fallback"
    assert handoff["target_resume_reference"] == "claude-original"
    assert handoff["plan"] == "plans/handoff.md"
    assert handoff["active_task"] == "Phase 26"
    assert "You are now the active driver" in handoff["target_driver_prompt"]
    assert "plans/handoff.md" in handoff["target_driver_prompt"]
    assert "Phase 26" in handoff["target_driver_prompt"]
    assert calls and calls[0]["handoff"] == handoff

    env = Frame(store)._environment(switched)
    assert any(item.startswith("HIVE_IDE_HANDOFF_JSON=") for item in env)
    command = Frame._agent_command(switched)
    assert "HIVE IDE handoff" in command
    assert "You are now the active driver" in command
    assert "Handoff prompt sent to claude" in command
    assert "hive-ide: driver command failed" in command


def test_switch_driver_handoff_prompt_is_passed_to_codex_resume(
    tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setattr("hive_ide.drivers.shutil.which", lambda command: f"/usr/bin/{command}")
    record = store.create_session(
        name="HIVE DRIVE",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="HIVE DRIVE",
            working_dir=str(workspace),
            conversation_reference="claude-original",
        ),
        plan={"path": "plans/hive-drive.md"},
    )
    record["agents"]["resume_ids"]["codex"] = "codex-original"
    store.write("sessions", record["id"], record)

    monkeypatch.setattr("hive_ide.cli.Frame.rebuild", lambda _self, _record: _rebuilt())
    assert main(
        [
            "switch-driver",
            f"--session-id={record['id']}",
            "--driver=codex",
            "--handoff",
        ]
    ) == 0
    switched = json.loads(capsys.readouterr().out)

    argv = Frame._argv_with_handoff_prompt(switched["driver"]["launch_argv"], switched)
    assert argv[:6] == ["codex", "resume", "--no-daemon", "-C", str(workspace), "codex-original"]
    assert argv[-1] == switched["handoff"]["target_driver_prompt"]
    command = Frame._agent_command(switched)
    assert "Handoff prompt sent to codex" in command
    assert "You are now the active driver" in command


def test_handoff_is_consumed_after_successful_frame_build(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="HANDOFF",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    record["handoff"] = {
        "session_id": record["id"],
        "session_name": record["name"],
        "from_driver": "claude",
        "to_driver": "term",
        "working_dir": str(workspace),
    }
    store.write("sessions", record["id"], record)
    frame = Frame(store)
    calls = []

    def fake_tmux(args, **kwargs):
        calls.append((args, kwargs))
        if args and args[0] in {"new-session", "new-window"}:
            return SimpleNamespace(returncode=0, stdout="@7\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)
    monkeypatch.setattr(frame, "_refresh_source_if_needed", lambda *_args: None)
    monkeypatch.setattr(frame, "_tag", lambda *_args: None)
    monkeypatch.setattr(frame, "_apply_columns", lambda *_args: None)

    assert frame.build(record) == "@7"

    stored = store.read("sessions", record["id"])
    assert stored is not None
    assert "handoff" not in stored
    assert "handoff" not in record
    assert any(
        "HIVE_IDE_HANDOFF_JSON=" in item
        for args, _kwargs in calls
        for item in args
    )


def test_codex_subagent_hooks_maintain_structured_count(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CODEX",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CODEX",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    def send(action: str, agent_id: str) -> None:
        payload = json.dumps(
            {
                "agent_id": agent_id,
                "agent_type": "general",
                "hook_event_name": f"Subagent{action.title()}",
            }
        )
        assert (
            IdeHook.main(
                [
                    "--state-home",
                    str(store.home),
                    "--subagent",
                    action,
                    "--driver",
                    "codex",
                    payload,
                ]
            )
            == 0
        )

    send("start", "agent-a")
    status = store.read("status", record["id"])
    assert status["subagents"] == {"running": 1, "ids": ["agent-a"]}
    assert status["subagents_running"] == 1

    send("start", "agent-b")
    status = store.read("status", record["id"])
    assert status["subagents"] == {"running": 2, "ids": ["agent-a", "agent-b"]}
    assert status["subagents_running"] == 2

    send("stop", "agent-a")
    status = store.read("status", record["id"])
    assert status["subagents"] == {"running": 1, "ids": ["agent-b"]}
    assert status["subagents_running"] == 1

    send("stop", "agent-b")
    status = store.read("status", record["id"])
    assert status["subagents"] == {"running": 0, "ids": []}
    assert status["subagents_running"] == 0


def test_codex_subagent_hooks_count_anonymous_lifecycle_events(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CODEX",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CODEX",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    def send(action: str) -> None:
        assert (
            IdeHook.main(
                [
                    "--state-home",
                    str(store.home),
                    "--subagent",
                    action,
                    "--driver",
                    "codex",
                ]
            )
            == 0
        )

    send("start")
    status = store.read("status", record["id"])
    assert status["subagents"] == {
        "running": 1,
        "ids": [],
        "anonymous_running": 1,
    }
    assert status["subagents_running"] == 1

    send("start")
    status = store.read("status", record["id"])
    assert status["subagents"] == {
        "running": 2,
        "ids": [],
        "anonymous_running": 2,
    }
    assert status["subagents_running"] == 2

    send("stop")
    status = store.read("status", record["id"])
    assert status["subagents"] == {
        "running": 1,
        "ids": [],
        "anonymous_running": 1,
    }
    assert status["subagents_running"] == 1

    send("stop")
    status = store.read("status", record["id"])
    assert status["subagents"] == {"running": 0, "ids": []}
    assert status["subagents_running"] == 0


def test_plan_set_resolves_relative_plan_from_workspace_when_working_dir_is_missing(
    tmp_path, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plan = workspace / "plans" / "root-plan.md"
    plan.parent.mkdir()
    plan.write_text("# Root Plan\n", encoding="utf-8")
    missing = tmp_path / "deleted-worktree"
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="STALE",
        working_dir=missing,
        source=_source(),
        driver=_term(),
    )

    assert (
        main(
            [
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(workspace),
                "plan-set",
                f"--session-id={record['id']}",
                "--path=plans/root-plan.md",
            ]
        )
        == 0
    )

    updated = json.loads(capsys.readouterr().out)
    assert updated["plan"]["path"] == "plans/root-plan.md"


def test_plan_set_resolves_worktree_session_plan_from_workspace_first(
    tmp_path, capsys
):
    workspace = tmp_path / "workspace"
    worktree = tmp_path / "worktree" / "feature"
    workspace.mkdir()
    worktree.mkdir(parents=True)
    plan = workspace / "plans" / "team" / "Simon" / "_archive" / "rolled.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Rolled Plan\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="WORKTREE",
        working_dir=worktree,
        source=_source(),
        driver=_term(),
    )

    assert (
        main(
            [
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(workspace),
                "plan-set",
                f"--session-id={record['id']}",
                "--path=plans/team/Simon/_archive/rolled.md",
            ]
        )
        == 0
    )

    updated = json.loads(capsys.readouterr().out)
    assert updated["plan"]["path"] == "plans/team/Simon/_archive/rolled.md"


def test_plan_set_accepts_absolute_plan_outside_workspace(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "personal-plans" / "own-plan.md"
    workspace.mkdir()
    outside.parent.mkdir()
    outside.write_text("# Own Plan\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PERSONAL",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )

    assert (
        main(
            [
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(workspace),
                "plan-set",
                f"--session-id={record['id']}",
                f"--path={outside}",
            ]
        )
        == 0
    )

    updated = json.loads(capsys.readouterr().out)
    assert updated["plan"]["path"] == str(outside)
    assert Frame.plan_path(updated) == outside.resolve()


def test_plan_set_refuses_missing_relative_plan_for_worktree_session(tmp_path):
    workspace = tmp_path / "workspace"
    worktree = tmp_path / "worktree" / "feature"
    workspace.mkdir()
    worktree.mkdir(parents=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="WORKTREE",
        working_dir=worktree,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/existing.md", "active_task": None},
    )

    assert (
        main(
            [
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(workspace),
                "plan-set",
                f"--session-id={record['id']}",
                "--path=plans/missing.md",
            ]
        )
        == 2
    )
    assert store.find_session(record["id"])["plan"]["path"] == "plans/existing.md"


def test_frame_plan_path_resolves_worktree_session_plan_from_workspace_first(tmp_path):
    workspace = tmp_path / "workspace"
    worktree = tmp_path / "worktree" / "feature"
    workspace_plan = workspace / "plans" / "rolled.md"
    worktree_plan = worktree / "plans" / "rolled.md"
    workspace_plan.parent.mkdir(parents=True)
    worktree_plan.parent.mkdir(parents=True)
    workspace_plan.write_text("# Workspace Plan\n", encoding="utf-8")
    worktree_plan.write_text("# Worktree Copy\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="WORKTREE",
        working_dir=worktree,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/rolled.md", "active_task": None},
    )

    assert Frame.plan_path(record) == workspace_plan.resolve()


def test_frame_plan_path_falls_back_to_working_dir_when_workspace_plan_missing(tmp_path):
    workspace = tmp_path / "workspace"
    worktree = tmp_path / "worktree" / "feature"
    worktree_plan = worktree / "plans" / "local.md"
    workspace.mkdir()
    worktree_plan.parent.mkdir(parents=True)
    worktree_plan.write_text("# Local Plan\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="WORKTREE",
        working_dir=worktree,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/local.md", "active_task": None},
    )

    assert Frame.plan_path(record) == worktree_plan.resolve()


def test_frame_plan_path_resolves_absolute_plan_outside_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "personal-plans" / "own-plan.md"
    workspace.mkdir()
    outside.parent.mkdir()
    outside.write_text("# Own Plan\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PERSONAL",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": str(outside), "active_task": None},
    )

    assert Frame.plan_path(record) == outside.resolve()


def test_frame_plan_path_refuses_missing_relative_plan_for_worktree_session(tmp_path):
    workspace = tmp_path / "workspace"
    worktree = tmp_path / "worktree" / "feature"
    workspace.mkdir()
    worktree.mkdir(parents=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="WORKTREE",
        working_dir=worktree,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/missing.md", "active_task": None},
    )

    with pytest.raises(UsageError, match="Plan file does not exist"):
        Frame.plan_path(record)


def test_current_plan_opens_linked_file_outside_the_frame(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    monkeypatch.setenv("HIVE_IDE_EDITOR", "editor --wait")
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)
    # The editor is BLOCKING, so it is only started where there is a terminal to
    # block. pytest captures both streams, so this caller has to own one before
    # the fallback will run at all.
    monkeypatch.setattr(Frame, "_caller_has_a_terminal", staticmethod(lambda: True))
    result = frame.current_plan(record)

    assert result["opened"] == "terminal"
    assert calls == [(["editor", "--wait", str(plan)], {})]


def test_plan_pane_opens_micro_readonly_and_mouse_off_by_default(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setenv("HIVE_IDE_EDITOR", "micro")

    command = frame._plan_command(record)

    assert (
        shlex.join(["micro", "-readonly", "true", "-mouse", "false", str(plan)])
        in command
    )


def test_plan_pane_uses_vim_readonly_and_mouse_off_flags(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setenv("HIVE_IDE_EDITOR", "nvim --clean")

    command = frame._plan_command(record, line=9)

    assert (
        shlex.join(["nvim", "-R", "-c", "set mouse=", "--clean", "+9", str(plan)])
        in command
    )


def test_plan_pane_leaves_unknown_editor_argv_unchanged(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setenv("HIVE_IDE_EDITOR", "code --wait")

    command = frame._plan_command(record)

    assert shlex.join(["code", "--wait", str(plan)]) in command
    assert "-readonly" not in command
    assert " -R " not in command
    assert "-mouse" not in command


def test_current_plan_marks_live_micro_readonly_without_respawning(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n\n- [ ] Task\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"plan": "%3"})
    monkeypatch.setenv("TMUX_PANE", "%2")
    calls = []

    def fake_tmux(argv, **_kwargs):
        calls.append(argv)
        if argv == ["display-message", "-p", "-t", "%3", "#{pane_current_command}"]:
            return SimpleNamespace(returncode=0, stdout="micro\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    result = frame.current_plan(record, focus=True)

    assert result["opened"] == "plan-pane"
    assert ["send-keys", "-t", "%3", "C-e"] in calls
    assert ["send-keys", "-t", "%3", "set readonly true", "Enter"] in calls
    assert ["send-keys", "-t", "%3", "goto 3", "Enter"] in calls
    assert not any("repopath.maxwidth" in " ".join(call) for call in calls)
    # micro's `set` persists a GLOBAL option to the user's settings.json, so
    # steering a live viewer must never touch `mouse` — only the launch flag may.
    assert not any("set mouse" in " ".join(call) for call in calls)
    assert not any(call[:2] == ["respawn-pane", "-k"] for call in calls)


def test_current_plan_preserves_shell_wrapped_live_micro(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    plans_root = tmp_path / "external-drive-plans"
    plan = plans_root / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": str(plan), "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"plan": "%3"})
    monkeypatch.setenv("TMUX_PANE", "%2")
    calls = []

    def fake_tmux(argv, **_kwargs):
        calls.append(argv)
        if argv == ["display-message", "-p", "-t", "%3", "#{pane_current_command}"]:
            return SimpleNamespace(returncode=0, stdout="sh\n", stderr="")
        if argv == ["display-message", "-p", "-t", "%3", "#{pane_pid}"]:
            return SimpleNamespace(returncode=0, stdout="123\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)
    monkeypatch.setattr(frame, "_process_tree", lambda pid: [pid, 456])
    monkeypatch.setattr(
        frame,
        "_process_command_name",
        lambda pid: "micro" if pid == 456 else "sh",
    )
    # The wrapped micro HOLDS the terminal, which is what makes it a reader and
    # this pane steerable. Before 2026-12-14 being a descendant was enough, and
    # these pids are invented, so the evidence has to be invented with them:
    # against the real process table pid 123 has no foreground group at all.
    # `test_plan_steer_foreground.py` drives the real thing, suspension and all.
    monkeypatch.setattr(frame, "_pane_foreground_group", lambda pid: 77)
    monkeypatch.setattr(frame, "_process_groups", lambda pids: {456: 77})

    result = frame.current_plan(record)

    assert result["opened"] == "plan-pane"
    assert ["send-keys", "-t", "%3", "set readonly true", "Enter"] in calls
    assert not any("repopath.maxwidth" in " ".join(call) for call in calls)
    assert not any("set mouse" in " ".join(call) for call in calls)
    assert not any(call[:2] == ["respawn-pane", "-k"] for call in calls)


def test_plan_focus_line_targets_first_unfinished_checkbox(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(
        "\n".join(
            [
                "# Plan",
                "",
                "### Phase 1",
                "",
                "- [x] Done",
                "- [ ] First open task",
                "- [ ] Second open task",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert Frame.plan_focus_line(plan) == 6


def test_plan_focus_line_targets_last_finished_checkbox_when_all_done(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(
        "\n".join(
            [
                "# Plan",
                "",
                "## Tasks",
                "",
                "- [x] First done task",
                "- [X] Last done task",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert Frame.plan_focus_line(plan) == 6


def test_scratchpad_is_inserted_before_tasks(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(
        "\n".join(
            [
                "# Plan",
                "",
                "## Why",
                "",
                "Context.",
                "",
                "## Tasks",
                "",
                "- [ ] Do it",
                "",
                "## Status Log",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    line = Frame.ensure_scratchpad(plan)

    text = plan.read_text(encoding="utf-8")
    assert line == 7
    assert text.index("## Scratchpad") < text.index("## Tasks")
    assert text.count("## Scratchpad") == 1


def test_scratchpad_is_inserted_before_status_log_when_tasks_missing(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n\n## Why\n\nContext.\n\n## Status Log\n", encoding="utf-8")

    line = Frame.ensure_scratchpad(plan)

    text = plan.read_text(encoding="utf-8")
    assert line == 7
    assert text.index("## Scratchpad") < text.index("## Status Log")


def test_scratchpad_reuses_existing_section(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(
        "\n".join(
            [
                "# Plan",
                "",
                "## Scratchpad",
                "",
                "Human note.",
                "",
                "## Tasks",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert Frame.ensure_scratchpad(plan) == 3
    assert plan.read_text(encoding="utf-8").count("## Scratchpad") == 1


def test_scratchpad_appends_when_plan_has_no_tasks_or_log(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n\n## Why\n", encoding="utf-8")

    line = Frame.ensure_scratchpad(plan)

    assert line == 5
    assert plan.read_text(encoding="utf-8").endswith("\n## Scratchpad\n\n")


def test_scratchpad_popup_uses_micro_at_scratchpad_line(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n\n## Tasks\n\n- [ ] Task\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setattr("hive_ide.frame.shutil.which", lambda command: "/usr/bin/micro")
    calls = []

    def fake_tmux(argv, **_kwargs):
        calls.append(argv)
        if argv == ["display-message", "-p", "#{client_width}"]:
            return SimpleNamespace(returncode=0, stdout="160", stderr="")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    result = frame.scratchpad(record)

    assert result["opened"] == "scratchpad-popup"
    assert "## Scratchpad" in plan.read_text(encoding="utf-8")
    assert calls == [
        ["display-message", "-p", "#{client_width}"],
        [
            "display-popup",
            "-E",
            "-w",
            "72%",
            "-h",
            "70%",
            shlex.join(["micro", "+3", str(plan)]),
        ]
    ]


def test_plan_popup_opens_plan_at_top(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n\n## Tasks\n\n- [ ] Task\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setattr("hive_ide.frame.shutil.which", lambda command: "/usr/bin/micro")
    calls = []

    def fake_tmux(argv, **_kwargs):
        calls.append(argv)
        if argv == ["display-message", "-p", "#{client_width}"]:
            return SimpleNamespace(returncode=0, stdout="160", stderr="")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    result = frame.plan_popup(record, mode="plan")

    assert result["opened"] == "plan-popup"
    assert result["line"] == 1
    assert calls[-1][-1] == shlex.join(["micro", str(plan)])


def test_tasks_popup_opens_first_unfinished_task(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        "# Example\n\n## Tasks\n\n- [x] Done\n- [ ] Next\n",
        encoding="utf-8",
    )
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )
    frame = Frame(store)
    monkeypatch.setattr("hive_ide.frame.shutil.which", lambda command: "/usr/bin/micro")
    calls = []

    def fake_tmux(argv, **_kwargs):
        calls.append(argv)
        if argv == ["display-message", "-p", "#{client_width}"]:
            return SimpleNamespace(returncode=0, stdout="160", stderr="")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    result = frame.plan_popup(record, mode="tasks")

    assert result["opened"] == "tasks-popup"
    assert result["line"] == 6
    assert calls[-1][-1] == shlex.join(["micro", "+6", str(plan)])


def test_tasks_popup_noops_without_tasks_section(tmp_path):
    workspace = tmp_path / "workspace"
    plan = workspace / "plans" / "example.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Example\n\n## Why\n\nContext.\n", encoding="utf-8")
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PLAN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
        plan={"path": "plans/example.md", "active_task": None},
    )

    assert Frame(store).plan_popup(record, mode="tasks") == {
        "ok": False,
        "reason": "no_tasks",
        "session_id": record["id"],
        "plan": str(plan),
    }


def test_current_chat_uses_recorded_resume_command_outside_frame(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)
    result = frame.current_chat(record)

    assert result == {
        "session_id": record["id"],
        "driver": "codex",
        "opened": "terminal",
    }
    # `chat` reads the process table first (the holder check that keeps it from
    # starting a second driver on a live conversation); these tests are about the
    # launch itself.
    launches = [call for call in calls if call[0][0] != "ps"]
    assert launches == [
        (
            ["codex", "resume", "--no-daemon", "-C", str(workspace), "conversation-1"],
            {"cwd": str(workspace)},
        )
    ]


def test_current_chat_allows_plain_agent_without_conversation_reference(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference=None,
        ),
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)
    result = frame.current_chat(record)

    assert result["opened"] == "terminal"
    assert calls == [(["claude", "--name", "CHAT"], {"cwd": str(workspace)})]


def test_current_chat_selects_plain_agent_pane_without_conversation_reference(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference=None,
        ),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"agent": "%2"})
    monkeypatch.setattr(
        frame,
        "tmux",
        lambda args, **_kwargs: calls.append(args)
        or SimpleNamespace(returncode=0, stdout="claude\n", stderr=""),
    )

    result = frame.current_chat(record)

    assert result["opened"] == "existing-agent-pane"
    assert calls == [
        ["display-message", "-p", "-t", "%2", "#{pane_current_command}"],
        # The window too: focusing a pane in a window the client is not on moved
        # nobody, which is how a woken session read as having done nothing.
        ["select-window", "-t", "%2"],
        ["select-pane", "-t", "%2"],
    ]


def test_a_failed_resume_keeps_its_conversation_instead_of_starting_another(
    tmp_path, monkeypatch
):
    """This test used to assert the opposite, and that is the whole point.

    It pinned a fallback that re-ran bare `claude --name <session>` whenever a
    promised resume exited nonzero. A green suite therefore certified the defect:
    the session kept its name and its pane, the frame recorded the NEW
    conversation, and the promised one went into `resume_history` unreported.
    Observed on the live `RFR` session 2026-12-03 — eight ids, seven of them
    forty-line stubs, while the 2632-line conversation it kept promising sat
    untouched on disk. Nothing was deleted; it was unreachable, which reads as
    loss and is worse, because nothing says so.

    A launch that promises nothing still falls back — see the test below.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)
    with pytest.raises(HiveIdeError) as failure:
        frame.current_chat(record)

    # The refusal names the conversation, so the user can act on it. Asserted as
    # the PHRASE, not the bare id, so it cannot pass on an id that merely appears
    # somewhere else in the text. It says what was observed and does NOT claim the
    # conversation went untouched — the user may have resumed, talked, then crashed.
    #
    # The phrase is what Hive ATTEMPTED, not where the session points NOW: the
    # reference was resolved before the agent ran, so a concurrent
    # `attach-conversation` can move it while the agent is alive, and a
    # present-tense claim about it would be unobserved.
    assert "was resuming conversation-1" in str(failure.value)
    assert "untouched" not in str(failure.value)
    # And it must not echo the command: a configured driver can carry a credential
    # in its arguments, and this message goes to stderr.
    assert "--name" not in str(failure.value)

    launches = [call for call in calls if call[0][0] != "ps"]
    assert launches == [
        (["claude", "--resume", "conversation-1", "--name", "CHAT"], {"cwd": str(workspace)}),
    ], "a second driver started after the promised resume failed"

    # The promise survives the failure: the record still points at it, and the
    # conversation was not filed away into history.
    current = store.find_session(record["id"])
    assert (current["driver"]["resume"] or {}).get("reference") == "conversation-1"
    history = (current.get("agents") or {}).get("resume_history") or {}
    assert "conversation-1" not in (history.get("claude") or [])


def test_a_carried_conversation_is_kept_even_though_it_was_never_promised(
    tmp_path, monkeypatch
):
    """A command this installation cannot read may still plainly contain an id.

    `carried` is that id: not a destination and never a claim, but a command that
    carries it can reach it. So it is just as betrayable as a promised one, and
    falling back past it starts a second conversation on top of work the user can
    see in their own command. Scoping the fallback on `reference` alone leaves
    this case open, and the suite stayed green when it was — which is why this
    test exists separately rather than as another assertion above.
    """
    from hive_ide.frame import LAUNCH_UNKNOWN, LaunchTarget

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference=None,
        ),
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    monkeypatch.setattr(
        frame,
        "prepare_agent_launch",
        lambda _record, **_kw: LaunchTarget(
            LAUNCH_UNKNOWN,
            "claude",
            None,
            "carried-conversation",
            ("custom-wrapper", "carried-conversation"),
            (),
        ),
    )
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)
    with pytest.raises(HiveIdeError) as failure:
        frame.current_chat(record)

    message = str(failure.value)
    assert "was resuming" in message
    assert "carried-conversation" not in message, (
        "the message named an id taken from the COMMAND. That scan matches any "
        "UUID-shaped argument, so a configured wrapper carrying `--token=<uuid>` "
        "would have its credential printed to stderr; only a reference this "
        "installation established may be quoted back"
    )
    launches = [call for call in calls if call[0][0] != "ps"]
    assert launches == [
        (["custom-wrapper", "carried-conversation"], {"cwd": str(workspace)}),
    ], "a bare claude started on top of a conversation the command carried"


def test_a_conversation_the_command_merely_names_is_not_betrayed(tmp_path, monkeypatch):
    """`reference` and `carried` can both be None while the command names an id.

    A configured `["claude", "--resume", "<uuid>"]` with no stored reference is
    exactly that shape: this installation never established the destination, so
    neither field is set, but `named` holds the id and the command plainly reaches
    it. Gating the fallback on the narrower pair let this configuration open a fresh
    chat and report success, so the gate asks `collides_with()` instead.
    """
    from hive_ide.frame import LAUNCH_UNKNOWN, LaunchTarget

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT", working_dir=str(workspace), conversation_reference=None
        ),
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    monkeypatch.setattr(
        frame,
        "prepare_agent_launch",
        lambda _record, **_kw: LaunchTarget(
            LAUNCH_UNKNOWN,
            "claude",
            None,                      # no established destination
            None,                      # and nothing carried
            ("claude", "--resume", "named-only"),
            ("named-only",),           # but the command names one
        ),
    )
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)
    with pytest.raises(HiveIdeError) as failure:
        frame.current_chat(record)

    message = str(failure.value)
    assert "was resuming" in message
    assert "named-only" not in message, "an id read off the command was quoted back"
    launches = [call for call in calls if call[0] != "ps"]
    assert launches == [["claude", "--resume", "named-only"]], (
        "a fresh chat was opened on top of a conversation the command named")


def test_a_launch_that_promises_nothing_still_retries_bare(tmp_path, monkeypatch):
    """FRESH, not UNKNOWN: only an established fresh start has nothing to betray.

    The counterfactual for the test above — the fallback is scoped, not deleted.

    The reachable case is a command this installation cannot interpret that names
    no conversation: a configured wrapper, rendered by someone else's definition.
    It promises nothing, so a bare retry betrays nothing, and that is the kindness
    the fallback was written for. A plain fresh launch cannot exercise it at all —
    its selected argv already IS the bare command — which is why this test drives
    the selection directly rather than through a record that cannot reach it.
    """
    from hive_ide.frame import LAUNCH_FRESH, LaunchTarget

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference=None,
        ),
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    monkeypatch.setattr(
        frame,
        "prepare_agent_launch",
        lambda _record, **_kw: LaunchTarget(
            LAUNCH_FRESH, "claude", None, None, ("custom-wrapper", "--odd"), ()
        ),
    )
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv == ["claude", "--name", "CHAT"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)
    result = frame.current_chat(record)

    assert result["opened"] == "claude"
    launches = [call for call in calls if call[0][0] != "ps"]
    assert launches == [
        (["custom-wrapper", "--odd"], {"cwd": str(workspace)}),
        (["claude", "--name", "CHAT"], {"cwd": str(workspace)}),
    ]


def test_claude_agent_pane_uses_normal_resume_command(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )

    command = Frame._agent_command(record)

    assert "claude --resume conversation-1 --name CHAT; status=$?" in command
    assert "hive-ide: driver command failed" in command
    assert "claude agents" not in command
    assert command.endswith('; exec "${SHELL:-/bin/sh}"')


def test_current_chat_selects_existing_agent_pane_without_respawning(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"agent": "%2"})
    monkeypatch.setattr(
        frame,
        "tmux",
        lambda args, **_kwargs: calls.append(args)
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = frame.current_chat(record)

    assert result == {
        "session_id": record["id"],
        "driver": "codex",
        "opened": "existing-agent-pane",
    }
    assert calls == [
        ["display-message", "-p", "-t", "%2", "#{pane_current_command}"],
        # The window too: focusing a pane in a window the client is not on moved
        # nobody, which is how a woken session read as having done nothing.
        ["select-window", "-t", "%2"],
        ["select-pane", "-t", "%2"],
    ]


def test_driver_rename_sends_slash_command_to_forced_codex_agent_pane(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="HIVE DRIVE",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="HIVE DRIVE",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"agent": "%2"})
    screen = ''

    def tmux(args, **_kwargs):
        calls.append(args)
        if args[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout="0\tcodex\t0\t4100\n", stderr="")
        if args[0] == "capture-pane":
            return SimpleNamespace(returncode=0, stdout=screen, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frame, "tmux", tmux)

    result = frame.driver_rename(record, force=True)

    assert result == {
        "session_id": record["id"],
        "driver": "codex",
        "name": "HIVE DRIVE",
        "sent": "/rename",
    }
    assert calls == [
        ["display-message", "-p", "-t", "%2",
         "#{pane_in_mode}\t#{pane_current_command}\t#{pane_dead}\t#{pane_pid}"],
        ["send-keys", "-l", "-t", "%2", "/rename HIVE DRIVE"],
        ["send-keys", "-t", "%2", "Enter"],
    ]


def test_driver_rename_supports_claude_agent_pane(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CLAUDE SESSION",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CLAUDE SESSION",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"agent": "%2"})
    # the rename gate decides from hook state: a Claude hook has reported
    store.write("status", record["id"], {"state": "waiting", "turns": {"driver": "claude", "turn": 0}})

    def tmux(args, **_kwargs):
        calls.append(args)
        if args[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout="0\tclaude\t0\t4100\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frame, "tmux", tmux)

    result = frame.driver_rename(record)

    assert result["driver"] == "claude"
    assert [call[0] for call in calls] == ["display-message", "send-keys", "send-keys"]
    assert calls[-2:] == [
        ["send-keys", "-l", "-t", "%2", "/rename CLAUDE SESSION"],
        ["send-keys", "-t", "%2", "Enter"],
    ]


def test_driver_rename_rejects_unsupported_driver(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="TERM SESSION",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["term"].resolve(
            name="TERM SESSION",
            working_dir=str(workspace),
            conversation_reference=None,
        ),
    )

    with pytest.raises(UsageError, match="supported only for Claude and Codex"):
        Frame(store).driver_rename(record)


def test_current_chat_respawns_dead_agent_shell_pane(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"agent": "%2"})

    def fake_tmux(args, **_kwargs):
        calls.append(args)
        stdout = "sh\n" if args[:4] == ["display-message", "-p", "-t", "%2"] else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    result = frame.current_chat(record)

    assert result["opened"] == "agent-pane"
    assert any(call[:3] == ["respawn-pane", "-k", "-t"] for call in calls)
    assert calls[-1] == ["select-pane", "-t", "%2"]


def test_sleep_agent_respawns_agent_pane_into_sleeping_shell(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"agent": "%2"})
    monkeypatch.setattr(
        frame,
        "tmux",
        lambda args, **_kwargs: calls.append(args)
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = frame.sleep_agent(record)

    assert result == {
        "session_id": record["id"],
        "driver": "codex",
        "window_existed": True,
        "agent_pane_existed": True,
        "memory_released": True,
    }
    assert calls[0][:3] == ["respawn-pane", "-k", "-t"]
    assert calls[0][3] == "%2"
    assert f"HIVE_IDE_SESSION_ID={record['id']}" in calls[0]
    assert "agent sleeping" in calls[0][-1]


def test_build_uses_sleeping_shell_for_sleeping_session(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    record["sleep"] = {
        "state": "sleeping",
        "slept_at": "2026-08-20T00:00:00+00:00",
    }
    frame = Frame(store)
    calls = []

    def fake_tmux(args, **kwargs):
        calls.append((args, kwargs))
        if args and args[0] == "has-session":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if args and args[0] == "new-session":
            return SimpleNamespace(returncode=0, stdout="@7\n", stderr="")
        if args and args[0] == "split-window":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)
    monkeypatch.setattr(frame, "_refresh_source_if_needed", lambda *_args: None)
    monkeypatch.setattr(frame, "_tag", lambda *_args: None)
    monkeypatch.setattr(frame, "_apply_columns", lambda *_args: None)

    assert frame.build(record) == "@7"

    split_commands = [args for args, _kwargs in calls if args and args[0] == "split-window"]
    assert len(split_commands) == 2
    agent_command = split_commands[0][-1]
    assert "agent sleeping" in agent_command
    assert "codex" not in agent_command
    assert "conversation-1" not in agent_command


def test_sleep_command_marks_session_and_status_sleeping(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    monkeypatch.setattr(
        Frame,
        "sleep_agent",
        lambda _self, _record: {
            "session_id": _record["id"],
            "driver": "codex",
            "window_existed": True,
            "agent_pane_existed": True,
            "memory_released": True,
        },
    )

    assert (
        main(
            [
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(workspace),
                "sleep",
                f"--session-id={record['id']}",
            ]
        )
        == 0
    )

    updated = store.find_session(record["id"])
    status = store.read("status", record["id"])
    assert updated["sleep"]["state"] == "sleeping"
    assert status["state"] == "sleeping"
    assert status["driver"] == "codex"


def test_current_chat_wakes_sleeping_shell_pane(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="CHAT",
            working_dir=str(workspace),
            conversation_reference="conversation-1",
        ),
    )
    record["sleep"] = {"state": "sleeping", "slept_at": "2026-08-20T00:00:00+00:00"}
    store.write("sessions", record["id"], record)
    store.write(
        "status",
        record["id"],
        {
            "session_id": record["id"],
            "driver": "codex",
            "state": "sleeping",
            "observed_at": "2026-08-20T00:00:00+00:00",
        },
    )
    frame = Frame(store)
    calls = []
    respawned = []
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {"agent": "%2"})
    monkeypatch.setattr(
        frame,
        "respawn_agent",
        lambda _record, pane_id: respawned.append((_record["id"], pane_id)) or True,
    )

    def fake_tmux(args, **_kwargs):
        calls.append(args)
        stdout = "sh\n" if args[:4] == ["display-message", "-p", "-t", "%2"] else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    result = frame.current_chat(record)

    assert result["opened"] == "agent-pane"
    assert respawned == [(record["id"], "%2")]
    assert store.find_session(record["id"]).get("sleep") is None
    assert store.read("status", record["id"]) is None


def test_frame_select_session_selects_window_then_agent_pane(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="TARGET",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "windows", lambda: {record["id"]: "@7"})
    monkeypatch.setattr(
        frame,
        "tmux",
        lambda args, **_kwargs: calls.append(args)
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    assert frame.select_session(record["id"])
    assert calls[0] == ["select-window", "-t", "@7"]
    assert calls[-1] == ["select-pane", "-t", "@7.1"]


def test_rebuild_keeps_existing_window_when_replacement_build_fails(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="TARGET",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "windows", lambda: {record["id"]: "@7"})
    monkeypatch.setattr(
        frame,
        "tmux",
        lambda args, **_kwargs: calls.append(args)
        or SimpleNamespace(returncode=0, stdout="3\n", stderr=""),
    )
    monkeypatch.setattr(
        frame,
        "build",
        lambda _record: (_ for _ in ()).throw(HiveIdeError("replacement failed")),
    )

    with pytest.raises(HiveIdeError, match="replacement failed"):
        frame.rebuild(record)

    assert ["kill-window", "-t", "@7"] not in calls


def test_rebuild_wakes_inactive_agent_pane_and_restores_focus(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="TARGET",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    frame = Frame(store)
    calls = []
    monkeypatch.setattr(frame, "windows", lambda: {record["id"]: "@7"})
    monkeypatch.setattr(frame, "build", lambda _record, **_kw: "@9")

    def fake_tmux(args, **_kwargs):
        calls.append(args)
        if args == [
            "display-message",
            "-p",
            "-t",
            frame.target,
            "#{window_id}.#{pane_index}",
        ]:
            return SimpleNamespace(returncode=0, stdout="@5.1\n", stderr="")
        if args == ["display-message", "-p", "-t", "@7", "#{window_index}"]:
            return SimpleNamespace(returncode=0, stdout="2\n", stderr="")
        if args == ["display-message", "-p", "-t", "@7", "#{window_active}"]:
            return SimpleNamespace(returncode=0, stdout="0\n", stderr="")
        if args == ["display-message", "-p", "-t", "@9", "#{window_index}"]:
            return SimpleNamespace(returncode=0, stdout="2\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frame, "tmux", fake_tmux)

    frame.rebuild(record)

    assert ["select-window", "-t", "@9"] in calls
    assert ["select-pane", "-t", "@9.1"] in calls
    assert ["send-keys", "-t", "@9.1", "C-l"] in calls
    assert calls[-1] == ["select-pane", "-t", "@5.1"]


def test_stable_source_patch_upgrade_refreshes_session_record(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="STALE",
        working_dir=workspace,
        source={
            "kind": "stable",
            "interpreter": sys.executable,
            "version": "1.0.8",
        },
        driver=_term(),
    )
    frame = Frame(store)
    monkeypatch.setattr(
        "hive_ide.frame.inspect_interpreter",
        lambda _interpreter: {
            "package_version": "1.0.10",
            "protocol_version": 1,
            "schema_version": 1,
        },
    )

    frame._refresh_source_if_needed(record, sys.executable)

    assert record["source"]["version"] == "1.0.10"
    assert store.find_session(record["id"])["source"]["version"] == "1.0.10"


def test_workspace_refresh_updates_stable_sources_without_touching_dev(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    stable_active = store.create_session(
        name="STABLE",
        working_dir=str(workspace),
        source={
            "kind": "stable",
            "interpreter": sys.executable,
            "version": "1.0.10",
        },
        driver=bundled_drivers()["term"].resolve(
            name="STABLE", working_dir=str(workspace), conversation_reference=None
        ),
    )
    stable_archived = store.create_session(
        name="ARCHIVE",
        working_dir=str(workspace),
        source={
            "kind": "stable",
            "interpreter": sys.executable,
            "version": "1.0.10",
        },
        driver=bundled_drivers()["term"].resolve(
            name="ARCHIVE", working_dir=str(workspace), conversation_reference=None
        ),
    )
    store.archive_session(stable_archived["id"])
    dev = store.create_session(
        name="DEV",
        working_dir=str(workspace),
        source={"kind": "dev", "interpreter": sys.executable, "version": "dev-old"},
        driver=bundled_drivers()["term"].resolve(
            name="DEV", working_dir=str(workspace), conversation_reference=None
        ),
    )
    monkeypatch.setattr(
        "hive_ide.source.inspect_interpreter",
        lambda _interpreter: {
            "interpreter": sys.executable,
            "package_version": "1.0.11",
            "protocol_version": PROTOCOL_VERSION,
            "schema_version": SCHEMA_VERSION,
        },
    )

    result = store.refresh_stable_sources(collections=("sessions", "archive"))

    assert sorted(result["refreshed"]) == sorted(
        [stable_active["id"], stable_archived["id"]]
    )
    assert store.find_session(stable_active["id"])["source"]["version"] == "1.0.11"
    assert (
        store.find_session(stable_archived["id"], archived=True)["source"]["version"]
        == "1.0.11"
    )
    assert store.find_session(dev["id"])["source"]["version"] == "dev-old"


def test_list_self_heals_stable_source_metadata(tmp_path, capsys, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    store = StateStore(state, workspace)
    record = store.create_session(
        name="STABLE",
        working_dir=str(workspace),
        source={
            "kind": "stable",
            "interpreter": sys.executable,
            "version": "1.0.10",
        },
        driver=bundled_drivers()["term"].resolve(
            name="STABLE", working_dir=str(workspace), conversation_reference=None
        ),
    )
    monkeypatch.setattr(
        "hive_ide.source.inspect_interpreter",
        lambda _interpreter: {
            "interpreter": sys.executable,
            "package_version": "1.0.11",
            "protocol_version": PROTOCOL_VERSION,
            "schema_version": SCHEMA_VERSION,
        },
    )

    assert main(["--state-home", str(state), "--workspace-key", str(workspace), "ls"]) == 0
    result = json.loads(capsys.readouterr().out)

    assert result[0]["source"]["version"] == "1.0.11"
    assert store.find_session(record["id"])["source"]["version"] == "1.0.11"


# `test_dev_source_version_skew_stays_loud` was removed here. It asserted that a
# dev source refuses ANY version drift. That strictness is what left the one
# dev-pinned session unopenable after every release: an editable install does not
# restamp its metadata when the checkout's version changes, so the pin drifted on
# its own with nothing broken. Dev now floats like stable. What must still be loud
# is covered by `test_dev_source_still_refuses_an_incompatible_protocol` (protocol
# and schema remain the compatibility gate) and
# `test_explicit_source_version_drift_still_refuses` (a human-chosen pin stays
# strict).


def test_purge_requires_confirmation_and_removes_all_session_state(
    tmp_path, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PURGE",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    base = [
        "--state-home",
        str(store.home),
        "--workspace-key",
        store.workspace_key,
        "purge",
        f"--session-id={record['id']}",
        "--tmux-socket=hive-ide-test-purge",
    ]

    assert main(base) == 2
    assert "requires --confirm" in capsys.readouterr().err
    assert store.find_session(record["id"]) is not None

    store.write(
        "status",
        record["id"],
        {
            "schema_version": 1,
            "workspace_key": store.workspace_key,
            "session_id": record["id"],
        },
    )
    assert main([*base, "--confirm"]) == 0
    assert json.loads(capsys.readouterr().out)["purged"] is True
    assert all(
        not store.path(collection, record["id"]).exists()
        for collection in store.COLLECTIONS
    )


def test_workspace_lock_serializes_cli_mutations(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    env = dict(os.environ)
    env["HIVE_IDE_CONFIG"] = str(tmp_path / "missing-config.json")
    command = [
        sys.executable,
        "-m",
        "hive_ide.cli",
        "--state-home",
        str(store.home),
        "--workspace-key",
        store.workspace_key,
        "create",
        "--name=LOCKED",
        "--driver=term",
        f"--source={sys.executable}",
    ]

    with store.mutation_lock():
        process = subprocess.Popen(
            command,
            cwd=workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.2)
        assert process.poll() is None

    stdout, stderr = process.communicate(timeout=10)
    assert process.returncode == 0, stderr
    assert json.loads(stdout)["name"] == "LOCKED"


def test_seen_acknowledges_waiting_status(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="SEEN",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    original_last_active = record["last_active"]
    store.write(
        "status",
        record["id"],
        {
            "schema_version": 1,
            "session_id": record["id"],
            "workspace_key": store.workspace_key,
            "state": "waiting",
            "driver": "term",
            "conversation_reference": None,
            "observed_at": "2026-07-23T00:00:00+00:00",
        },
    )
    assert IdeSeen.mark(store.home, store.workspace_key, record["id"])
    assert store.read("status", record["id"])["state"] == "idle"
    assert store.find_session(record["id"])["last_active"] == original_last_active


def test_create_uses_the_configured_default_source(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "default_source": "dev",
                "sources": {"dev": {"interpreter": sys.executable}},
            }
        ),
        encoding="utf-8",
    )
    assert main(
        [
            "--state-home",
            str(tmp_path / "state"),
            "--config",
            str(config),
            "--workspace-key",
            str(workspace),
            "create",
            "--name=DEV DEFAULT",
            "--driver=term",
        ]
    ) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["source"]["kind"] == "dev"


def test_explicit_source_is_validated_in_isolated_mode():
    source = resolve_source(
        sys.executable, {}, default_interpreter="/not-used"
    )
    assert source["kind"] == "explicit"
    assert source["interpreter"] == os.path.abspath(sys.executable)


def test_environment_setup_creates_stable_and_editable_dev(monkeypatch, tmp_path):
    calls = []
    manager = EnvironmentManager(tmp_path / "envs")
    dev = tmp_path / "checkout"
    dev.mkdir()
    (dev / "pyproject.toml").write_text("[build-system]\n", encoding="utf-8")

    def fake_run(argv, *, purpose):
        calls.append((argv, purpose))
        if argv[1:3] == ["-m", "venv"]:
            target = Path(argv[-1])
            (target / "bin").mkdir(parents=True)
            (target / "bin" / "python").touch()

    monkeypatch.setattr(manager, "_run", fake_run)
    monkeypatch.setattr(
        "hive_ide.environments.inspect_interpreter",
        # **_ absorbs refresh=: install() re-asks after its own upgrade.
        lambda interpreter, **_: {
            "interpreter": str(interpreter),
            "package_version": "1.2.3",
        },
    )
    result = manager.setup(stable_spec="hive-ide==1.2.3", dev_checkout=dev)

    assert result["stable"]["interpreter"] == str(
        managed_interpreter("stable", manager.home)
    )
    assert result["dev"]["editable"] is True
    installs = [argv for argv, _ in calls if "pip" in argv]
    assert installs == [
        [
            str(managed_interpreter("stable", manager.home)),
            "-m",
            "pip",
            "install",
            "--upgrade",
            "hive-ide==1.2.3",
        ],
        [
            str(managed_interpreter("dev", manager.home)),
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--editable",
            str(dev),
        ],
    ]


def test_environment_setup_force_refreshes_local_artifacts(monkeypatch, tmp_path):
    manager = EnvironmentManager(tmp_path / "envs")
    interpreter = tmp_path / "envs" / "stable" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()
    wheel = tmp_path / "hive_ide-0.1.0.dev0-py3-none-any.whl"
    wheel.touch()
    calls = []

    monkeypatch.setattr(
        manager,
        "_run",
        lambda argv, *, purpose: calls.append((argv, purpose)),
    )
    monkeypatch.setattr(
        "hive_ide.environments.inspect_interpreter",
        lambda selected, **_: {
            "interpreter": str(selected),
            "package_version": "0.1.0.dev0",
        },
    )

    manager.install("stable", str(wheel))
    assert calls[0][0] == [
        str(interpreter),
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--force-reinstall",
        str(wheel),
    ]


def test_dev_flip_changes_only_the_target_session(monkeypatch, tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "sources": {
                    "stable": {"interpreter": "/managed/stable/python"},
                    "dev": {"interpreter": "/managed/dev/python"},
                }
            }
        ),
        encoding="utf-8",
    )
    store = StateStore(state, workspace)
    first = store.create_session(
        name="FIRST",
        working_dir=workspace,
        source={"kind": "stable", "interpreter": "/managed/stable/python", "version": "1"},
        driver=_term(),
    )
    second = store.create_session(
        name="SECOND",
        working_dir=workspace,
        source={"kind": "stable", "interpreter": "/managed/stable/python", "version": "1"},
        driver=_term(),
    )
    second_path = store.path("sessions", second["id"])
    untouched = second_path.read_bytes()
    first_last_active = first["last_active"]
    rebuilt = []
    monkeypatch.setattr(
        "hive_ide.source.inspect_interpreter",
        lambda interpreter: {
            "interpreter": interpreter,
            "package_version": "2" if "dev" in interpreter else "1",
        },
    )
    monkeypatch.setattr(
        "hive_ide.cli.Frame.rebuild",
        lambda _frame, record: rebuilt.append(record["id"]) or _rebuilt(),
    )

    common = [
        "--state-home",
        str(state),
        "--config",
        str(config),
        "--workspace-key",
        str(workspace),
        "source-set",
        "--session-id",
        first["id"],
    ]
    assert main([*common, "--source", "dev"]) == 0
    capsys.readouterr()
    assert store.find_session(first["id"])["source"] == {
        "kind": "dev",
        "interpreter": "/managed/dev/python",
        "version": "2",
    }
    assert store.find_session(first["id"])["last_active"] == first_last_active
    assert second_path.read_bytes() == untouched

    assert main([*common, "--source", "stable"]) == 0
    capsys.readouterr()
    assert store.find_session(first["id"])["source"]["kind"] == "stable"
    assert store.find_session(first["id"])["last_active"] == first_last_active
    assert second_path.read_bytes() == untouched
    assert rebuilt == []


def test_source_set_updates_metadata_without_repairing_absent_window(
    monkeypatch, tmp_path, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    missing = tmp_path / "missing"
    state = tmp_path / "state"
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"sources": {"stable": {"interpreter": sys.executable}}}),
        encoding="utf-8",
    )
    store = StateStore(state, workspace)
    record = store.create_session(
        name="STALE",
        working_dir=missing,
        source={"kind": "dev", "interpreter": sys.executable, "version": "old"},
        driver=_term(),
    )
    monkeypatch.setattr("hive_ide.cli.Frame.windows", lambda _frame: {})
    monkeypatch.setattr(
        "hive_ide.cli.SessionRepair.repair",
        lambda _repair, _record: pytest.fail("absent windows must not be repaired"),
    )

    assert (
        main(
            [
                "--state-home",
                str(state),
                "--config",
                str(config),
                "--workspace-key",
                str(workspace),
                "source-set",
                "--session-id",
                record["id"],
                "--source",
                "stable",
            ]
        )
        == 0
    )
    capsys.readouterr()
    updated = store.find_session(record["id"])
    assert updated["source"]["kind"] == "stable"
    assert updated["source"]["interpreter"] == os.path.abspath(sys.executable)
    assert updated["working_dir"] == str(missing)


def test_source_set_repairs_existing_live_window(monkeypatch, tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"sources": {"stable": {"interpreter": sys.executable}}}),
        encoding="utf-8",
    )
    store = StateStore(state, workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source={"kind": "dev", "interpreter": sys.executable, "version": "old"},
        driver=_term(),
    )
    repaired = []
    monkeypatch.setattr(
        "hive_ide.cli.Frame.windows",
        lambda _frame: {record["id"]: "@1"},
    )
    monkeypatch.setattr("hive_ide.cli.Frame.bind_keys", lambda _frame: None)
    monkeypatch.setattr(
        "hive_ide.cli.SessionRepair.repair",
        lambda _repair, rec: repaired.append(rec["id"])
        or {
            "session_id": rec["id"],
            "name": rec["name"],
            "ok": True,
            "applied": True,
            "actions": ["checked live window"],
            "warnings": [],
            "errors": [],
            "working_dir": rec["working_dir"],
        },
    )

    assert (
        main(
            [
                "--state-home",
                str(state),
                "--config",
                str(config),
                "--workspace-key",
                str(workspace),
                "source-set",
                "--session-id",
                record["id"],
                "--source",
                "stable",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert repaired == [record["id"]]


def test_working_dir_set_updates_metadata_without_rebuilding_live_window(
    monkeypatch, tmp_path, capsys
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    linked = tmp_path / "linked"
    linked.mkdir()
    state = tmp_path / "state"
    store = StateStore(state, workspace)
    record = store.create_session(
        name="LIVE",
        working_dir=workspace,
        source=_source(),
        driver={
            "id": "codex",
            "label": "Codex",
            "capabilities": ["launch", "resume", "status", "conversation_check"],
            "launch_argv": ["codex", "resume", "-C", str(workspace), "conversation-1"],
            "resume": {"strategy": "conversation_id", "reference": "conversation-1"},
        },
    )
    monkeypatch.setattr(
        "hive_ide.cli.Frame.rebuild",
        lambda _frame, _record: pytest.fail("working-dir-set must not rebuild"),
    )
    monkeypatch.setattr(
        "hive_ide.cli.Frame.ensure",
        lambda _frame, session: session["working_dir"] == str(linked.resolve()),
    )
    monkeypatch.setattr("hive_ide.cli.Frame.windows", lambda _frame: {})
    monkeypatch.setattr("hive_ide.cli.Frame.bind_keys", lambda _frame: None)

    assert (
        main(
            [
                "--state-home",
                str(state),
                "--workspace-key",
                str(workspace),
                "working-dir-set",
                "--session-id",
                record["id"],
                "--working-dir",
                str(linked),
            ]
        )
        == 0
    )

    capsys.readouterr()
    updated = store.find_session(record["id"])
    assert updated["working_dir"] == str(linked.resolve())
    assert updated["driver"]["launch_argv"] == [
        "codex",
        "resume",
        "--no-daemon",
        "-C",
        str(linked.resolve()),
        "conversation-1",
    ]


def test_hook_setup_merges_preserves_and_is_idempotent(monkeypatch, tmp_path):
    home = tmp_path / "home"
    stable = tmp_path / "stable" / "bin" / "python"
    stable.parent.mkdir(parents=True)
    stable.touch()
    claude = home / ".claude" / "settings.json"
    claude.parent.mkdir(parents=True)
    claude.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {"type": "command", "command": "echo keep"},
                                {
                                    "type": "command",
                                    "command": (
                                        "/old/python -m hive_ide.hook "
                                        "--state waiting --driver claude || true"
                                    ),
                                },
                            ]
                        }
                    ]
                },
                "other": {"kept": True},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "hive_ide.hooks.inspect_interpreter",
        lambda _interpreter: {
            "interpreter": str(stable),
            "package_version": "1.2.3",
        },
    )
    installer = HookInstaller(
        home=home,
        stable_python=stable,
        selected_state_home=tmp_path / "state",
    )

    preview = installer.setup(apply=False)
    assert len(preview["changes"]) == 2
    assert not (home / ".codex" / "hooks.json").exists()
    assert json.loads(claude.read_text(encoding="utf-8"))["other"] == {"kept": True}

    applied = installer.setup(apply=True)
    assert len(applied["changes"]) == 2
    assert applied["codex_trust_required"] is True
    merged = json.loads(claude.read_text(encoding="utf-8"))
    commands = [
        handler["command"]
        for groups in merged["hooks"].values()
        for group in groups
        for handler in group["hooks"]
    ]
    assert "echo keep" in commands
    assert not any("/old/python" in command for command in commands)
    assert all(
        command.endswith("|| true")
        for command in commands
        if "-m hive_ide.hook" in command
    )
    precompact_commands = [
        handler["command"]
        for group in merged["hooks"]["PreCompact"]
        for handler in group["hooks"]
    ]
    assert any("--activity compacting" in command for command in precompact_commands)
    assert merged["other"] == {"kept": True}
    assert claude.with_suffix(".json.hive-ide.bak").is_file()
    codex = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    codex_commands = [
        handler["command"]
        for groups in codex["hooks"].values()
        for group in groups
        for handler in group["hooks"]
    ]
    assert any("--subagent start" in command for command in codex_commands)
    assert any("--subagent stop" in command for command in codex_commands)
    claude_commands = [
        handler["command"]
        for groups in merged["hooks"].values()
        for group in groups
        for handler in group["hooks"]
    ]
    assert any("--subagent start" in command for command in claude_commands)
    assert any("--subagent stop" in command for command in claude_commands)
    assert "SessionStart" in merged["hooks"]
    assert any(
        "--state waiting --driver claude" in handler["command"]
        for group in merged["hooks"]["SessionStart"]
        for handler in group["hooks"]
    )
    assert installer.setup(apply=True)["changes"] == []
    assert installer.verify() == []
    merged["hooks"].pop("Notification")
    claude.write_text(json.dumps(merged), encoding="utf-8")
    assert any("Notification" in finding for finding in installer.verify())


def test_hook_setup_rejects_malformed_existing_config(monkeypatch, tmp_path):
    home = tmp_path / "home"
    path = home / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text("{", encoding="utf-8")
    stable = tmp_path / "python"
    stable.touch()
    monkeypatch.setattr(
        "hive_ide.hooks.inspect_interpreter",
        lambda _interpreter: {
            "interpreter": str(stable),
            "package_version": "1.2.3",
        },
    )
    installer = HookInstaller(home=home, stable_python=stable)
    with pytest.raises(UsageError, match="not valid JSON"):
        installer.setup(apply=False)


def test_hook_installer_uses_configured_stable_python(monkeypatch, tmp_path):
    config_home = tmp_path / "config"
    stable = tmp_path / "global" / "python"
    stable.parent.mkdir(parents=True)
    stable.touch()
    config_path = config_home / "hive-ide" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps({"sources": {"stable": {"interpreter": str(stable)}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setattr(
        "hive_ide.hooks.inspect_interpreter",
        lambda interpreter: {
            "interpreter": str(interpreter),
            "package_version": "1.2.3",
        },
    )

    installer = HookInstaller(home=tmp_path / "home")

    assert installer.stable_python == stable.absolute()
    assert installer.verify() != ["Selected interpreter is not executable: " + str(managed_interpreter("stable"))]


def test_hook_verify_reports_a_missing_stable_interpreter(tmp_path):
    findings = HookInstaller(
        home=tmp_path / "home",
        stable_python=tmp_path / "missing" / "python",
    ).verify()
    assert len(findings) == 1
    assert "not executable" in findings[0]


def test_skill_definition_installs_to_an_explicit_target(tmp_path, capsys):
    target = tmp_path / "skills" / "hive-ide" / "SKILL.md"
    assert main(["skill-install", "--target", str(target)]) == 0
    assert target.is_file()
    assert "name: hive-ide" in target.read_text(encoding="utf-8")
    assert json.loads(capsys.readouterr().out)["installed"] == str(target)


def test_session_error_has_sidebar_priority(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="ERROR",
        working_dir=workspace,
        source=_source(),
        driver=_term(),
    )
    store.write(
        "errors",
        record["id"],
        {
            "schema_version": 1,
            "workspace_key": store.workspace_key,
            "session_id": record["id"],
            "component": "driver:test",
            "summary": "failed",
            "detail": "",
            "retryable": True,
            "recovery": "retry",
            "observed_at": "2026-07-23T00:00:00+00:00",
        },
    )
    legacy = {**record, "repo": store.workspace_key}
    assert IdeSidebar._status_dot(store.home, legacy)[0] == "!"


def _hook_session(store, name, reference):
    driver = bundled_drivers()["claude"]
    return store.create_session(
        name=name,
        working_dir=store.workspace_key,
        source=_source(),
        driver=driver.resolve(
            name=name,
            working_dir=str(store.workspace_key),
            conversation_reference=reference,
        ),
    )


def test_relayed_hook_trusts_explicit_identity_over_inherited_tmux_pane(
    tmp_path, monkeypatch
):
    """A relayed write must land on the session the relay named, not on whatever
    pane the IDE tmux server happens to have in its own environment.

    `_relay` resolves identity on the originating hop and passes it explicitly via
    `env HIVE_IDE_SESSION_ID=...`. It then runs the hook through
    `tmux -L <socket> run-shell`, i.e. ON the server, whose environment can carry an
    unrelated `TMUX_PANE`. Rediscovering identity there overrode the identity the
    relay was told to write.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    named = _hook_session(store, "NAMED", "named-1")
    other = _hook_session(store, "OTHER", "other-1")

    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", named["id"])
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", "hive-ide-test")
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    # The server's own stale pane, not the originating agent's.
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/hive-ide-test,42,0")
    monkeypatch.setenv("TMUX_PANE", "%7")

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 0, f"{store.workspace_key}\t{other['id']}\n", ""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "claude",
            "--relayed",
            '{"session_id":"relayed-ref"}',
        ]
    ) == 0

    assert store.read("status", other["id"]) is None
    assert store.read("status", named["id"])["conversation_reference"] == "relayed-ref"
    assert store.find_session(other["id"])["driver"]["resume"]["reference"] == "other-1"


def test_hook_ignores_pane_inherited_from_a_different_tmux_server(
    tmp_path, monkeypatch
):
    """A pane id is unique only within one tmux server, and each IDE workspace runs
    its own. A `TMUX_PANE` inherited from another server's pane names a real but
    unrelated window here, so it must not be resolved."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    mine = _hook_session(store, "MINE", "mine-1")
    foreign = _hook_session(store, "FOREIGN", "foreign-1")

    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", mine["id"])
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", "hive-ide-mine")
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    # Attached to a DIFFERENT server than the marker names.
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/hive-ide-other,99,0")
    monkeypatch.setenv("TMUX_PANE", "%7")

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, f"{store.workspace_key}\t{foreign['id']}\n", ""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "claude",
            "--relayed",
            '{"session_id":"cross-server"}',
        ]
    ) == 0

    assert not any("display-message" in argv for argv in calls)
    assert store.read("status", foreign["id"]) is None
    assert store.read("status", mine["id"])["conversation_reference"] == "cross-server"


def test_hook_pane_lookup_targets_the_marked_tmux_server(tmp_path, monkeypatch):
    """When the pane IS addressable on the marker's server, the lookup must name
    that server explicitly — bare `tmux` resolves through `$TMUX`."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    stale = _hook_session(store, "STALE", "stale-1")
    visible = _hook_session(store, "VISIBLE", "visible-1")

    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", stale["id"])
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", "hive-ide-test")
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/hive-ide-test,42,0")
    monkeypatch.setenv("TMUX_PANE", "%7")

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if "run-shell" in argv:
            # Relay unavailable, so this hop performs the write itself.
            return subprocess.CompletedProcess(argv, 1, "", "no server")
        return subprocess.CompletedProcess(
            argv, 0, f"{store.workspace_key}\t{visible['id']}\n", ""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "claude",
            '{"session_id":"same-server"}',
        ]
    ) == 0

    lookup = next(argv for argv in calls if "display-message" in argv)
    assert lookup[:3] == ["tmux", "-L", "hive-ide-test"]
    assert store.read("status", visible["id"])["conversation_reference"] == "same-server"


def test_dev_source_version_drift_refreshes_instead_of_refusing(tmp_path, monkeypatch):
    """An editable install does not restamp its metadata when the checkout's version
    changes, so a dev-pinned session's version drifts with nothing broken. Refusing
    left the one dev session unopenable until a human re-ran `pip install -e .`."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="DEV",
        working_dir=workspace,
        source={"kind": "dev", "interpreter": sys.executable, "version": "1.0.84"},
        driver=_term(),
    )
    frame = Frame(store)
    monkeypatch.setattr(
        "hive_ide.frame.inspect_interpreter",
        lambda _interpreter: {
            "package_version": "1.0.82",
            "protocol_version": PROTOCOL_VERSION,
            "schema_version": SCHEMA_VERSION,
        },
    )

    frame._refresh_source_if_needed(record, sys.executable)

    assert record["source"]["version"] == "1.0.82"
    assert record["source"]["kind"] == "dev"
    assert record["source"]["interpreter"] == sys.executable
    assert store.find_session(record["id"])["source"]["version"] == "1.0.82"


def test_dev_source_still_refuses_an_incompatible_protocol(tmp_path, monkeypatch):
    """Compatibility rides on protocol/schema, not the version label — so those
    must still refuse."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="DEV",
        working_dir=workspace,
        source={"kind": "dev", "interpreter": sys.executable, "version": "1.0.84"},
        driver=_term(),
    )
    frame = Frame(store)
    monkeypatch.setattr(
        "hive_ide.frame.inspect_interpreter",
        lambda _interpreter: {
            "package_version": "1.0.82",
            "protocol_version": PROTOCOL_VERSION + 1,
            "schema_version": SCHEMA_VERSION,
        },
    )

    with pytest.raises(UsageError):
        frame._refresh_source_if_needed(record, sys.executable)

    assert store.find_session(record["id"])["source"]["version"] == "1.0.84"


def test_explicit_source_version_drift_still_refuses(tmp_path, monkeypatch):
    """An explicit source's version was chosen by a human, not derived from an
    editable checkout, so it stays strict."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="PINNED",
        working_dir=workspace,
        source={"kind": "explicit", "interpreter": sys.executable, "version": "1.0.84"},
        driver=_term(),
    )
    frame = Frame(store)
    monkeypatch.setattr(
        "hive_ide.frame.inspect_interpreter",
        lambda _interpreter: {
            "package_version": "1.0.82",
            "protocol_version": PROTOCOL_VERSION,
            "schema_version": SCHEMA_VERSION,
        },
    )

    with pytest.raises(UsageError):
        frame._refresh_source_if_needed(record, sys.executable)


def test_hook_routes_an_owned_conversation_across_workspaces(tmp_path, monkeypatch):
    """The daemon leak as it actually happens: the inherited identity names a
    session in a DIFFERENT workspace from the one that owns the conversation."""
    mine = tmp_path / "repo-one"
    mine.mkdir()
    theirs = tmp_path / "repo-two"
    theirs.mkdir()
    store = StateStore(tmp_path / "state", mine)
    foreign = StateStore(tmp_path / "state", theirs)
    codex = bundled_drivers()["codex"]
    owner = foreign.create_session(
        name="DEV OPS",
        working_dir=theirs,
        source=_source(),
        driver=codex.resolve(
            name="DEV OPS", working_dir=str(theirs), conversation_reference="leaked-1"
        ),
    )
    # The pane whose environment the shared daemon kept.
    first_pane = store.create_session(
        name="ADMIN",
        working_dir=mine,
        source=_source(),
        driver=codex.resolve(
            name="ADMIN", working_dir=str(mine), conversation_reference=None
        ),
    )
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", first_pane["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "codex",
            '{"thread-id":"leaked-1"}',
        ]
    ) == 0

    assert store.read("status", first_pane["id"]) is None
    landed = foreign.read("status", owner["id"])
    assert landed["conversation_reference"] == "leaked-1"
    assert landed["workspace_key"] == foreign.workspace_key
    assert landed["session_id"] == owner["id"]


def test_hook_refuses_a_new_conversation_started_outside_the_workspace(
    tmp_path, monkeypatch
):
    """Nobody owns it yet, so ownership cannot route it — only the conversation's
    recorded origin can. A codex rollout started outside this session's workspace
    is a misattributed event, and claiming it would make the wrong session its
    permanent owner."""
    mine = tmp_path / "repo-one"
    mine.mkdir()
    elsewhere = tmp_path / "repo-two"
    elsewhere.mkdir()
    store = StateStore(tmp_path / "state", mine)
    codex = bundled_drivers()["codex"]
    first_pane = store.create_session(
        name="ADMIN",
        working_dir=mine,
        source=_source(),
        driver=codex.resolve(
            name="ADMIN", working_dir=str(mine), conversation_reference=None
        ),
    )
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", first_pane["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)
    monkeypatch.setattr(
        "hive_ide.drivers.ConversationProbe.codex_origin",
        staticmethod(lambda _reference: str(elsewhere)),
    )

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "codex",
            '{"thread-id":"brand-new"}',
        ]
    ) == 0

    assert store.read("status", first_pane["id"]) is None
    updated = store.find_session(first_pane["id"])
    assert "codex" not in updated.get("agents", {}).get("resume_ids", {})


def test_hook_keeps_a_new_conversation_started_in_the_sessions_working_dir(
    tmp_path, monkeypatch
):
    """A workspace can host a session rooted outside it. Codex records the session's
    working_dir as the rollout origin, so an origin under that working_dir is this
    session's own conversation, not a misattributed one."""
    workspace = tmp_path / "probe-workspace"
    workspace.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    codex = bundled_drivers()["codex"]
    record = store.create_session(
        name="PROBE",
        working_dir=repo,
        source=_source(),
        driver=codex.resolve(
            name="PROBE", working_dir=str(repo), conversation_reference=None
        ),
    )
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)
    monkeypatch.setattr(
        "hive_ide.drivers.ConversationProbe.codex_origin",
        staticmethod(lambda _reference: str(repo)),
    )

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "codex",
            '{"session_id":"probe-thread"}',
        ]
    ) == 0

    status = store.read("status", record["id"])
    assert status["conversation_reference"] == "probe-thread"
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["codex"] == "probe-thread"


def test_hook_keeps_a_new_conversation_whose_origin_is_unknown(tmp_path, monkeypatch):
    """Unknown is not a verdict. A driver that records no origin — claude — never
    had the shared-daemon problem, so an unanswerable check must not refuse."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = _hook_session(store, "SOLO", None)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "claude",
            '{"session_id":"no-origin"}',
        ]
    ) == 0

    assert store.read("status", record["id"])["conversation_reference"] == "no-origin"


def test_codex_origin_reads_the_rollout_header(tmp_path, monkeypatch):
    """The origin comes from codex's own rollout header, not from our bookkeeping."""
    from hive_ide.drivers import ConversationProbe

    reference = "01a0f663-a766-7c92-9ed7-46aee207ec68"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    rollout = tmp_path / "sessions" / "2026" / "10" / "01"
    rollout.mkdir(parents=True)
    (rollout / f"rollout-2026-10-01T16-35-21-{reference}.jsonl").write_text(
        json.dumps({"id": reference, "cwd": "/home/x/work/repo-one"}) + "\n",
        encoding="utf-8",
    )

    assert ConversationProbe.codex_origin(reference) == "/home/x/work/repo-one"
    assert ConversationProbe.codex_origin("not-a-uuid") is None


def _verdict_frame(tmp_path, socket="hive-ide-next-aaaa1111"):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    return Frame(store, socket=socket)


def _tmux_var(socket_name: str) -> str:
    """A well-formed `$TMUX` for this user — `Frame.socket_path()` uses os.getuid(),
    so a hardcoded uid makes the evidence conflict and the verdict go unknown."""
    return f"/tmp/tmux-{os.getuid()}/{socket_name},26021,0"


def _caller_env(monkeypatch, **values):
    for key in ("TMUX", "TMUX_PANE", "HIVE_IDE_TMUX_SOCKET", "TMUX_TMPDIR"):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_a_popup_on_this_server_is_not_the_agent_pane(tmp_path, monkeypatch):
    """The options modal runs in a tmux popup, which has no `$TMUX_PANE`. Reading
    that as "cannot tell" made every sidebar wake refuse itself with "the agent
    pane is idle but this command may be running inside it"."""
    frame = _verdict_frame(tmp_path)
    _caller_env(
        monkeypatch,
        TMUX=_tmux_var("hive-ide-next-aaaa1111"),
        HIVE_IDE_TMUX_SOCKET="hive-ide-next-aaaa1111",
    )

    assert frame.caller_server() is True
    assert frame.pane_is_caller("%16") is False


def test_marker_only_without_a_pane_id_stays_unknown(tmp_path, monkeypatch):
    """The marker alone is not enough. It is an ordinary environment variable, so
    a process can carry it from somewhere else; only `$TMUX` is tmux's own witness
    that this process is on this server.

    The environment CAN settle this shape when the kernel evidence was read and
    merely silent about the terminal (2026-11-22; see
    `test_a_caller_with_no_tmux_variables_at_all_is_outside` in
    `tests/test_repair_self_guard.py`). Not here: this frame names a server that
    does not exist, so `tmux list-panes` fails, nothing was observed at all, and
    unknown is the only honest answer.
    """
    frame = _verdict_frame(tmp_path)
    _caller_env(monkeypatch, HIVE_IDE_TMUX_SOCKET="hive-ide-next-aaaa1111")

    assert frame.caller_server() is True
    assert frame._pane_membership() == (None, False)
    assert frame.pane_is_caller("%16") is None


def test_the_agent_pane_itself_is_still_recognised(tmp_path, monkeypatch):
    """The guard must keep working where it matters: a caller running IN the agent
    pane must never have that pane killed under it.

    The affirmative answer is now corroborated against the kernel, and this frame
    names a server that does not exist — so the kernel half is held at "agrees"
    and what this asserts is the environment half: the claim is read as being
    about this pane and no other. The corroboration has its own file,
    `tests/test_claimed_pane_corroboration.py`, including the shape that a real
    in-pane caller has and the shapes that refuse a claim.
    """
    frame = _verdict_frame(tmp_path)
    _caller_env(
        monkeypatch,
        TMUX=_tmux_var("hive-ide-next-aaaa1111"),
        TMUX_PANE="%16",
        HIVE_IDE_TMUX_SOCKET="hive-ide-next-aaaa1111",
    )
    monkeypatch.setattr(frame, "caller_in_pane", lambda _pane_id: True)

    assert frame.pane_is_caller("%16") is True
    assert frame.pane_is_caller("%15") is False


def test_a_malformed_tmux_var_is_still_unknown(tmp_path, monkeypatch):
    """Evidence that cannot be read is not evidence of being elsewhere."""
    frame = _verdict_frame(tmp_path)
    _caller_env(monkeypatch, TMUX="not-a-tmux-var", TMUX_PANE="%16")

    assert frame.caller_server() is None
    assert frame.pane_is_caller("%16") is None


def test_a_stale_pane_id_with_no_server_evidence_is_still_unknown(
    tmp_path, monkeypatch
):
    """A pane id alone says nothing about which server it came from."""
    frame = _verdict_frame(tmp_path)
    _caller_env(monkeypatch, TMUX_PANE="%16")

    assert frame.caller_server() is None
    assert frame.pane_is_caller("%16") is None


def test_a_fresh_launch_that_took_a_conversation_is_not_replaced(tmp_path, monkeypatch):
    """The gate's inputs go stale while the agent is alive.

    A genuinely FRESH launch acquires a conversation as soon as its first turn
    lands -- the hook writes the id onto the record. So the honest pre-run
    verdict ("nothing here to lose") is the wrong verdict by the time the process
    exits: the user may have talked for an hour before the crash. Retrying then
    opens a SECOND chat under the same session name, which is the same loss as
    replacing a resumed conversation, just later.

    The hook writes DURING the run here, which is the only ordering that
    reproduces it -- a reference present before the launch would classify the
    launch itself differently and never reach the retry.
    """
    from hive_ide.frame import LAUNCH_FRESH, LaunchTarget

    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT", working_dir=str(workspace), conversation_reference=None,
        ),
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    monkeypatch.setattr(
        frame, "prepare_agent_launch",
        lambda _record, **_kw: LaunchTarget(
            LAUNCH_FRESH, "claude", None, None, ("claude",), (),
        ),
    )
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv == ["claude"] and len(calls) == 1:
            # The agent ran, the hook saved the conversation it started, and THEN
            # the process failed.
            live = store.read("sessions", record["id"])
            live["driver"]["resume"]["reference"] = "acquired-mid-run"
            store.write("sessions", record["id"], live)
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)

    with pytest.raises(HiveIdeError) as failure:
        frame.current_chat(record)

    message = str(failure.value)
    assert "acquired-mid-run" in message, message
    assert "did not start a second conversation" in message, message
    launches = [call for call in calls if call and call[0] == "claude"]
    assert len(launches) == 1, (
        f"the retry ran anyway ({launches!r}): a second chat now exists under the "
        "same session name and the conversation the user talked to is orphaned"
    )


def test_an_explicit_resume_that_fails_does_not_start_a_fresh_chat(tmp_path, monkeypatch):
    """`claude --resume incident-review` and `claude --continue` name NO uuid.

    The first version of this guard asked whether the launch had a conversation
    ID to lose, so an explicit resume by NAME -- or a bare `--continue` -- put
    nothing in `collides_with()`, the retry ran, and a brand-new chat replaced the
    one the user asked to continue. That is the defect the guard exists to stop,
    reached through the selector rather than around it. The kind is the right
    question: `LAUNCH_UNKNOWN` means "the destination cannot be established", and
    unknown must route to the inert outcome, never to a fresh start.
    """
    from hive_ide.drivers import rendered_destination
    from hive_ide.frame import LAUNCH_UNKNOWN, LaunchTarget

    for command in (("claude", "--resume", "incident-review"), ("claude", "--continue")):
        workspace = tmp_path / f"ws{len(command)}"
        workspace.mkdir()
        store = StateStore(tmp_path / "state", workspace)
        record = store.create_session(
            name="CHAT",
            working_dir=workspace,
            source=_source(),
            driver=bundled_drivers()["claude"].resolve(
                name="CHAT", working_dir=str(workspace), conversation_reference=None,
            ),
        )
        frame = Frame(store)
        monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})

        # The KIND comes from the real classifier, never hardcoded here. Forcing
        # LAUNCH_UNKNOWN made this test assert only "the frame refuses an unknown
        # launch" while silently skipping the step that actually broke: with no
        # reference rendered, `rendered_destination` used to answer FRESH for both
        # of these commands, so the frame's retry was permitted and started a
        # second conversation. A test that supplies the verdict under test cannot
        # observe that -- so it is derived, and asserted, from the production path.
        def _real_target(_record, _c=command, **_kw):
            kind, ref = rendered_destination(
                {"launch_argv": list(_c), "resume": {"strategy": "none", "reference": None}}
            )
            assert kind == LAUNCH_UNKNOWN, (
                f"{' '.join(_c)} classified {kind!r}: a command that names a "
                "conversation Hive cannot resolve must not be callable FRESH, or "
                "the retry below is allowed to replace it with a new chat"
            )
            return LaunchTarget(kind, "claude", ref, None, _c, ())

        monkeypatch.setattr(frame, "prepare_agent_launch", _real_target)
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        monkeypatch.setattr("hive_ide.frame.subprocess.run", fake_run)
        with pytest.raises(HiveIdeError):
            frame.current_chat(record)

        launches = [argv for argv in calls if argv and argv[0] != "ps"]
        assert launches == [list(command)], (
            f"{' '.join(command)} failed and Hive started a fresh chat on top of "
            f"the conversation it was asked to continue: {launches}"
        )


def test_a_credential_in_the_command_is_never_printed(tmp_path, monkeypatch):
    """The id scan matches ANY uuid-shaped argument, `--token=<uuid>` included.

    `collides_with()` reports every conversation a command can reach, and it finds
    them by shape. A configured wrapper authenticating with a UUID token therefore
    puts that token in the list -- and this message goes to stderr, where a CI log
    or a shared terminal keeps it. Only a reference this installation established
    may be named back.
    """
    from hive_ide.frame import LAUNCH_UNKNOWN, LaunchTarget

    secret = "fa11bade-dead-4bee-8fed-0123456789ab"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="CHAT",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="CHAT", working_dir=str(workspace), conversation_reference=None,
        ),
    )
    frame = Frame(store)
    monkeypatch.setattr(frame, "role_panes", lambda _session_id: {})
    monkeypatch.setattr(
        frame, "prepare_agent_launch",
        lambda _record, **_kw: LaunchTarget(
            LAUNCH_UNKNOWN, "claude", None, secret,
            ("custom-wrapper", f"--token={secret}"), (),
        ),
    )
    monkeypatch.setattr(
        "hive_ide.frame.subprocess.run",
        lambda argv, **kw: SimpleNamespace(returncode=1, stdout="", stderr=""),
    )
    with pytest.raises(HiveIdeError) as failure:
        frame.current_chat(record)

    assert secret not in str(failure.value), "the token reached stderr"
