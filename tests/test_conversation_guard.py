"""Conversation reference reconciliation on launch, in repair, and on attach."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from hive_ide.agents import AgentResumeState
from hive_ide.cli import main
from hive_ide.config import configured_registry, load_config
from hive_ide.conversation import ConversationGuard
from hive_ide.drivers import (
    ConversationProbe,
    ConversationState,
    DriverRegistry,
    bundled_drivers,
)
from hive_ide.frame import Frame
from hive_ide.hook import IdeHook
from hive_ide.repair import SessionRepair
from hive_ide.store import StateStore

REF = "01e5e081-63f1-4c38-a6c2-644acd2f655a"
OTHER = "cd9c4573-1111-4222-8333-944455556666"


def _source() -> dict:
    return {"kind": "stable", "interpreter": sys.executable, "version": "test"}


@pytest.fixture
def stores(tmp_path, monkeypatch) -> dict[str, Path]:
    claude = tmp_path / "claude-config"
    codex = tmp_path / "codex-home"
    (claude / "projects").mkdir(parents=True)
    (codex / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    return {"claude": claude / "projects", "codex": codex}


def _transcript(projects: Path, reference: str = REF) -> Path:
    path = projects / "-some-project" / f"{reference}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


def _session(tmp_path: Path, driver_id: str = "claude", reference: str | None = REF):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="ALPHA",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()[driver_id].resolve(
            name="ALPHA",
            working_dir=str(workspace),
            conversation_reference=reference,
        ),
    )
    return store, record, workspace


# -- probe state beyond exists/gone -------------------------------------------------


def test_codex_archived_rollout_is_archived_with_unarchive_remedy(stores):
    archived = stores["codex"] / "archived_sessions" / f"rollout-2026-09-28T19-24-45-{REF}.jsonl"
    archived.parent.mkdir(parents=True)
    archived.write_text("{}\n", encoding="utf-8")

    status = bundled_drivers()["codex"].conversation_status(REF, "/anywhere")

    assert status.state == ConversationState.ARCHIVED
    assert f"codex unarchive {REF}" in status.detail


# -- the guard -------------------------------------------------------------------------


def test_guard_drops_a_gone_active_reference_and_launches_fresh(tmp_path, stores):
    store, record, workspace = _session(tmp_path)
    assert "--resume" in record["driver"]["launch_argv"]

    result = ConversationGuard(store).check(record, working_dir=str(workspace), apply=True)

    assert result["changed"] is True
    saved = store.find_session(record["id"])
    assert "--resume" not in saved["driver"]["launch_argv"]
    assert saved["driver"]["resume"]["reference"] is None
    assert "claude" not in saved["agents"]["resume_ids"]


def test_guard_keeps_a_gone_parked_reference_it_cannot_speak_for(tmp_path, stores):
    """A parked claim has no launch of its own, so nothing here can delete it.

    This used to assert the opposite — the parked reference dropped, the active
    one kept — and the deletion was authorized by the ACTIVE driver's command.
    That is one wrapper away from a loss: open Claude through a wrapper with its
    own store, switch to bundled Codex, and the Codex command (ours, so
    authoritative) licenses the bundled Claude probe to forget the wrapper's
    live conversation. Authority is per driver now, and a record describes one
    launch.

    The parked reference is PERSISTED before the call. Left only on the
    in-memory record, as it was, this test passes whichever way the rule goes:
    a guard that declines to change anything writes nothing, and the assertion
    then reads a record that never held the reference at all.
    """
    store, record, workspace = _session(tmp_path)
    _transcript(stores["claude"])
    record["agents"]["resume_ids"]["codex"] = OTHER
    store.write("sessions", record["id"], record)

    result = ConversationGuard(store).check(
        record, working_dir=str(workspace), apply=True
    )

    saved = store.find_session(record["id"])
    assert saved["agents"]["resume_ids"] == {"claude": REF, "codex": OTHER}
    assert saved["driver"]["resume"]["reference"] == REF
    assert any("cannot speak for" in warning for warning in result["warnings"])


def test_guard_leaves_an_unknown_reference_untouched(tmp_path):
    store, record, workspace = _session(tmp_path)
    before = json.dumps(store.find_session(record["id"]), sort_keys=True)
    # conftest points both stores at a missing dir: every probe is unknown.

    result = ConversationGuard(store).check(record, working_dir=str(workspace), apply=True)

    assert result == {"changed": False, "actions": [], "warnings": []}
    assert json.dumps(store.find_session(record["id"]), sort_keys=True) == before


def test_guard_preview_reports_but_does_not_write(tmp_path, stores):
    store, record, workspace = _session(tmp_path)
    before = json.dumps(store.find_session(record["id"]), sort_keys=True)

    result = ConversationGuard(store).check(record, working_dir=str(workspace), apply=False)

    assert result["changed"] is True
    assert json.dumps(store.find_session(record["id"]), sort_keys=True) == before


def test_guard_keeps_an_archived_reference_and_warns(tmp_path, stores):
    store, record, workspace = _session(tmp_path, driver_id="codex")
    archived = stores["codex"] / "archived_sessions" / f"rollout-x-{REF}.jsonl"
    archived.parent.mkdir(parents=True)
    archived.write_text("{}\n", encoding="utf-8")

    result = ConversationGuard(store).check(record, working_dir=str(workspace), apply=True)

    assert result["changed"] is False
    assert any("codex unarchive" in warning for warning in result["warnings"])
    assert store.find_session(record["id"])["driver"]["resume"]["reference"] == REF


# -- launch path: a dead reference starts fresh instead of exiting 1 ------------------


def _recording_tmux(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_tmux(_self, args, **_kwargs):
        calls.append(args)
        if args[:1] in (["new-window"], ["new-session"]):
            return subprocess.CompletedProcess(args, 0, "@9\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(Frame, "tmux", fake_tmux)
    monkeypatch.setattr(Frame, "_refresh_source_if_needed", lambda *_args: None)
    return calls


def _agent_split(calls: list[list[str]]) -> list[str]:
    splits = [call for call in calls if call[:1] == ["split-window"]]
    return splits[0]


def test_build_launches_fresh_when_the_reference_is_gone(tmp_path, stores, monkeypatch):
    store, record, _workspace = _session(tmp_path)
    calls = _recording_tmux(monkeypatch)

    Frame(store, socket="test").build(record)

    command = _agent_split(calls)[-1]
    assert "--resume" not in command
    assert REF not in command


def test_build_keeps_an_unknown_reference(tmp_path, monkeypatch):
    store, record, workspace = _session(tmp_path)
    calls = _recording_tmux(monkeypatch)

    Frame(store, socket="test").build(record)

    split = _agent_split(calls)
    assert f"--resume {REF}" in split[-1]
    assert split[split.index("-c") + 1] == str(workspace)


def test_build_still_opens_when_the_guard_fails(tmp_path, monkeypatch):
    store, record, _workspace = _session(tmp_path)
    calls = _recording_tmux(monkeypatch)

    def broken(*_args, **_kwargs):
        raise OSError("state dir is read-only")

    monkeypatch.setattr(ConversationGuard, "check", broken)

    Frame(store, socket="test").build(record)

    assert f"--resume {REF}" in _agent_split(calls)[-1]


def test_respawn_agent_launches_fresh_when_the_reference_is_gone(
    tmp_path, stores, monkeypatch
):
    store, record, _workspace = _session(tmp_path)
    calls = _recording_tmux(monkeypatch)

    Frame(store, socket="test").respawn_agent(record, "%2")

    respawn = next(call for call in calls if call[:1] == ["respawn-pane"])
    assert "--resume" not in respawn[-1]


# -- repair ----------------------------------------------------------------------------


def test_repair_preview_reports_a_gone_reference_and_apply_drops_it(
    tmp_path, stores, monkeypatch
):
    store, record, _workspace = _session(tmp_path)
    monkeypatch.setattr(Frame, "windows", lambda _self: {})
    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "apply_columns", lambda _self, _record: None)
    repair = SessionRepair(store, Frame(store, socket="test"))

    preview = repair.repair(dict(store.find_session(record["id"])), apply=False)
    assert any("no longer exists" in action for action in preview["actions"])
    assert store.find_session(record["id"])["driver"]["resume"]["reference"] == REF

    repair.repair(store.find_session(record["id"]), apply=True)
    assert store.find_session(record["id"])["driver"]["resume"]["reference"] is None


# -- attach-conversation ---------------------------------------------------------------


def _attach(store: StateStore, session_id: str, driver: str, reference: str) -> int:
    return main(
        [
            "--state-home",
            str(store.home),
            "--workspace-key",
            store.workspace_key,
            "attach-conversation",
            f"--session-id={session_id}",
            f"--driver={driver}",
            f"--reference={reference}",
        ]
    )


def test_attach_refuses_a_gone_claude_conversation(tmp_path, stores, capsys):
    store, record, _workspace = _session(tmp_path, reference=None)

    assert _attach(store, record["id"], "claude", REF) != 0
    assert "cannot find conversation" in capsys.readouterr().err
    _transcript(stores["claude"])
    assert _attach(store, record["id"], "claude", REF) == 0


def test_attach_refuses_an_archived_codex_conversation(tmp_path, stores, capsys):
    store, record, _workspace = _session(tmp_path, driver_id="codex", reference=None)
    archived = stores["codex"] / "archived_sessions" / f"rollout-x-{REF}.jsonl"
    archived.parent.mkdir(parents=True)
    archived.write_text("{}\n", encoding="utf-8")

    assert _attach(store, record["id"], "codex", REF) != 0
    assert "codex unarchive" in capsys.readouterr().err


def test_attach_refuses_a_conversation_owned_in_another_workspace(tmp_path, capsys):
    store, record, _workspace = _session(tmp_path, driver_id="codex", reference=None)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    foreign = StateStore(tmp_path / "state", elsewhere)
    owner = foreign.create_session(
        name="FLEET",
        working_dir=elsewhere,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="FLEET", working_dir=str(elsewhere), conversation_reference=REF
        ),
    )

    assert store.find_conversation_owner(driver_id="codex", reference=REF)["id"] == owner["id"]
    assert _attach(store, record["id"], "codex", REF) != 0
    assert "FLEET" in capsys.readouterr().err


def test_owner_search_skips_an_unreadable_foreign_record(tmp_path):
    store, _record, _workspace = _session(tmp_path, driver_id="codex", reference=None)
    broken = store.home / "workspaces" / "zz-broken" / "sessions" / "bad.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{not json", encoding="utf-8")

    assert store.find_conversation_owner(driver_id="codex", reference=REF) is None


def test_adoption_sees_a_reference_owned_in_another_workspace(tmp_path):
    """Adoption asks "is this conversation already wrapped?" — the same question
    `find_conversation_owner` answers, so it must cover the same ground. A
    local-workspace-only scan let adoption mint a second wrapper for a
    conversation another workspace already owned."""
    from hive_ide.adoption import ConversationAdopter

    store, _record, _workspace = _session(tmp_path, driver_id="codex", reference=None)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    foreign = StateStore(tmp_path / "state", elsewhere)
    foreign.create_session(
        name="FLEET",
        working_dir=elsewhere,
        source=_source(),
        driver=bundled_drivers()["codex"].resolve(
            name="FLEET", working_dir=str(elsewhere), conversation_reference=REF
        ),
    )

    adopter = ConversationAdopter(store, {})
    assert REF in adopter.existing_references(driver_id="codex")


def test_adoption_sees_a_parked_reference(tmp_path):
    """A session that switched driver still owns the conversation it switched away
    from; that reference lives in `agents.resume_ids`, not in the active driver."""
    from hive_ide.adoption import ConversationAdopter

    store, record, workspace = _session(tmp_path, driver_id="claude", reference=OTHER)
    record["agents"] = {"active": "claude", "resume_ids": {"claude": OTHER, "codex": REF}}
    store.write("sessions", record["id"], record)

    adopter = ConversationAdopter(store, {})
    assert REF in adopter.existing_references(driver_id="codex")
    assert OTHER in adopter.existing_references(driver_id="claude")


# -- a session keeps the conversation it actually had (Phase 84) --------------------
#
# All three defects come from one night: 2026-11-22, session DJ DEV. The agent
# pane's scope was OOM-killed after 4d 23h; a `claude` launch that was never
# typed into minted `44dcfed8`; its hook event replaced `b5050320` (live since
# 10-30, 69 MB of transcript) in the record; and the guard then found no
# transcript for `44dcfed8`, dropped it, and reset the driver to a bare
# `claude --name "DJ DEV"`. Only a hand-edit kept the conversation.


def _hook_env(monkeypatch, tmp_path, store, record) -> None:
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)


def _hook(store, *, state: str, payload: dict) -> None:
    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            state,
            "--driver",
            "claude",
            json.dumps(payload),
        ]
    ) == 0


def test_a_conversation_with_no_transcript_cannot_displace_one_that_has_it(
    tmp_path, stores, monkeypatch
):
    """The write that cost DJ DEV its conversation, refused.

    `44dcfed8` is a real id from a real launch — it just never held a turn, so
    no transcript was ever written for it. The status dot may follow it (the
    pane IS running that process); the resume reference may not.
    """
    store, record, _ = _session(tmp_path)
    _transcript(stores["claude"], REF)
    _hook_env(monkeypatch, tmp_path, store, record)

    _hook(store, state="waiting", payload={"session_id": OTHER, "hook_event_name": "SessionStart"})

    assert store.read("status", record["id"])["conversation_reference"] == OTHER
    held = store.find_session(record["id"])
    assert held["agents"]["resume_ids"]["claude"] == REF
    assert held["driver"]["resume"]["reference"] == REF
    assert held["driver"]["launch_argv"] == [
        "claude", "--resume", REF, "--name", "ALPHA",
    ]


def test_the_same_id_is_taken_once_it_has_a_transcript(tmp_path, stores, monkeypatch):
    """The other half of the proof rule: proof is all that was being asked for.

    Nothing about the id changes here — only that the conversation now exists on
    disk. A gate that refused this too would stop the record ever following a
    `/clear`. The launch is left to launch time (see the test above); what an
    event owns is `resume_ids` and the displaced reference behind it.
    """
    store, record, _ = _session(tmp_path)
    _transcript(stores["claude"], REF)
    _transcript(stores["claude"], OTHER)
    _hook_env(monkeypatch, tmp_path, store, record)

    _hook(store, state="waiting", payload={"session_id": OTHER, "hook_event_name": "SessionStart"})

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == OTHER
    # The displaced reference is kept, which is what the fallback needs.
    assert updated["agents"]["resume_history"]["claude"] == [REF]


def test_a_turn_proves_a_conversation_a_driver_cannot_show_a_transcript_for(
    tmp_path, stores, monkeypatch
):
    """`codex` keeps its rollouts where this package will not look for them, so
    every reference probes UNKNOWN. A real turn is then the only proof available,
    and refusing it would stop that driver recording anything at all."""
    store, record, _ = _session(tmp_path, driver_id="codex", reference=REF)
    _hook_env(monkeypatch, tmp_path, store, record)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "codex",
            json.dumps({"session_id": OTHER, "hook_event_name": "UserPromptSubmit"}),
        ]
    ) == 0

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["codex"] == OTHER
    assert updated["agents"]["resume_history"]["codex"] == [REF]


def test_an_unproven_reference_still_fills_an_empty_slot(tmp_path, stores, monkeypatch):
    """A session with nothing recorded loses nothing by trusting what arrives."""
    store, record, _ = _session(tmp_path, reference=None)
    _hook_env(monkeypatch, tmp_path, store, record)

    _hook(store, state="waiting", payload={"session_id": OTHER, "hook_event_name": "SessionStart"})

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == OTHER


def test_the_guard_falls_back_to_the_newest_reference_that_still_exists(
    tmp_path, stores
):
    """What repair should have done at 22:20:08 instead of resetting the driver."""
    store, record, workspace = _session(tmp_path, reference=OTHER)
    agents = AgentResumeState(record)
    agents.remember("claude", REF)
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)  # OTHER has no transcript: it is gone

    result = ConversationGuard(store).check(
        record, working_dir=str(workspace), apply=True
    )

    assert result["changed"] is True
    assert any("now resumes" in action for action in result["actions"])
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REF
    assert updated["driver"]["resume"]["reference"] == REF
    assert updated["driver"]["launch_argv"] == [
        "claude", "--resume", REF, "--name", "ALPHA",
    ]
    assert updated["agents"].get("resume_history", {}).get("claude", []) == []


def test_the_guard_starts_fresh_only_when_no_remembered_reference_survives(
    tmp_path, stores
):
    """A history of nothing but gone conversations still ends in a fresh one —
    and the dead references are pruned rather than retried forever."""
    store, record, workspace = _session(tmp_path, reference=OTHER)
    agents = AgentResumeState(record)
    agents.remember("claude", REF)
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)

    result = ConversationGuard(store).check(
        record, working_dir=str(workspace), apply=True
    )

    assert result["changed"] is True
    assert any("starts fresh" in action for action in result["actions"])
    updated = store.find_session(record["id"])
    assert "claude" not in updated["agents"]["resume_ids"]
    assert updated["driver"]["resume"]["reference"] is None
    assert "--resume" not in updated["driver"]["launch_argv"]
    assert updated["agents"].get("resume_history", {}).get("claude", []) == []


def test_a_remembered_reference_the_driver_cannot_speak_for_is_kept_not_resumed(
    tmp_path, stores, monkeypatch
):
    """UNKNOWN is not EXISTS: resuming it is what makes a pane exit on
    `--resume`. So it is skipped — and kept, because it may be readable again
    once whatever hid it (an unmounted home, a renamed config dir) is back."""
    store, record, workspace = _session(tmp_path, reference=OTHER)
    agents = AgentResumeState(record)
    agents.remember("claude", REF)
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "gone-config"))

    guard = ConversationGuard(store)
    assert guard.status("claude", REF, str(workspace)).state == ConversationState.UNKNOWN
    # The ACTIVE reference is unknown too, so nothing is dropped at all.
    result = guard.check(record, working_dir=str(workspace), apply=True)

    assert result["changed"] is False
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == OTHER
    assert updated["agents"]["resume_history"]["claude"] == [REF]


def test_the_fallback_refuses_a_remembered_reference_it_cannot_prove(tmp_path, stores):
    """The active conversation IS gone, and the one behind it cannot be probed.

    A reference the driver cannot speak for is not a survivor: resuming it is
    what leaves a pane exiting on `--resume`, which is the failure the guard was
    written for in the first place. So it is skipped — and kept, because unknown
    is not gone — and the launch starts fresh.

    `not-a-uuid` probes UNKNOWN rather than GONE for `claude`: the id never
    matches a transcript name, so absence proves nothing about it.
    """
    store, record, workspace = _session(tmp_path, reference=OTHER)
    agents = AgentResumeState(record)
    agents.remember("claude", "not-a-uuid")
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)

    guard = ConversationGuard(store)
    assert guard.status("claude", OTHER, str(workspace)).state == ConversationState.GONE
    assert (
        guard.status("claude", "not-a-uuid", str(workspace)).state
        == ConversationState.UNKNOWN
    )
    result = guard.check(record, working_dir=str(workspace), apply=True)

    assert any("starts fresh" in action for action in result["actions"])
    updated = store.find_session(record["id"])
    assert "claude" not in updated["agents"]["resume_ids"]
    assert updated["driver"]["resume"]["reference"] is None
    assert updated["agents"]["resume_history"]["claude"] == ["not-a-uuid"]


# -- cross-model review of Phase 84 (round 1) ---------------------------------------


def test_the_fallback_never_reclaims_a_conversation_another_session_took(
    tmp_path, stores
):
    """A displaced reference is fair game for another session to attach.

    Found in review: `_previous_that_survives` asked only whether a candidate
    still EXISTS. If session B attached it in the meantime, adopting it here
    would put two drivers on one conversation — the fault that leaves a pane
    permanently blank, and the reason `refuse_held_conversation` exists.
    """
    store, record, workspace = _session(tmp_path, reference=OTHER)
    agents = AgentResumeState(record)
    agents.remember("claude", REF)
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)  # REF exists, OTHER does not
    neighbour = store.create_session(
        name="BETA",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="BETA", working_dir=str(workspace), conversation_reference=REF
        ),
    )
    assert store.find_conversation_owner(
        driver_id="claude", reference=REF, exclude_session_id=record["id"]
    )["id"] == neighbour["id"]

    result = ConversationGuard(store).check(
        record, working_dir=str(workspace), apply=True
    )

    assert any("starts fresh" in action for action in result["actions"])
    updated = store.find_session(record["id"])
    assert "claude" not in updated["agents"]["resume_ids"]
    assert updated["driver"]["resume"]["reference"] is None
    # BETA keeps it, untouched.
    assert store.find_session(neighbour["id"])["driver"]["resume"]["reference"] == REF


def test_the_status_event_command_applies_the_same_displacement_rule(
    tmp_path, stores, capsys
):
    """The hook's own CLI entry point is the one an external hook config calls.

    Found in review: gating only the in-process receiver left this one wide
    open, and a `waiting` event through it replaced the reference while the
    launch command still pointed at the real conversation.
    """
    store, record, workspace = _session(tmp_path)
    _transcript(stores["claude"], REF)

    assert main([
        "--state-home", str(store.home),
        "--workspace-key", store.workspace_key,
        "status-event",
        f"--session-id={record['id']}",
        "--state=waiting",
        "--driver=claude",
        f"--conversation-reference={OTHER}",
    ]) == 0
    capsys.readouterr()

    held = store.find_session(record["id"])
    assert held["agents"]["resume_ids"]["claude"] == REF
    assert store.read("status", record["id"])["conversation_reference"] == OTHER

    # `working` IS a prompt, so the same id is taken.
    assert main([
        "--state-home", str(store.home),
        "--workspace-key", store.workspace_key,
        "status-event",
        f"--session-id={record['id']}",
        "--state=working",
        "--driver=claude",
        f"--conversation-reference={OTHER}",
    ]) == 0
    capsys.readouterr()

    assert store.find_session(record["id"])["agents"]["resume_ids"]["claude"] == OTHER


def test_reactivating_a_remembered_reference_keeps_the_oldest_fallback(tmp_path):
    """Found in review: the history was trimmed BEFORE the reactivated entry was
    removed, so reopening the newest remembered conversation spent a slot on it
    and evicted the oldest — which may be the only survivor left."""
    _, record, _ = _session(tmp_path, reference=None)
    agents = AgentResumeState(record)
    references = [f"{i:08d}-0000-4000-8000-000000000000" for i in range(10)]
    for reference in references:
        agents.remember("claude", reference)

    history = agents.history_for("claude")
    assert len(history) == AgentResumeState.HISTORY_LIMIT
    oldest = history[-1]

    # Reopen the newest remembered conversation: no slot may be spent on it.
    agents.remember("claude", history[0])

    assert oldest in agents.history_for("claude")
    assert agents.history_for("claude").count(history[0]) == 0


# -- cross-model review of Phase 84 (round 2) ---------------------------------------


def test_the_fallback_re_renders_with_the_registry_it_was_given(tmp_path, stores):
    """Re-rendering a launch must use the drivers THIS installation defines.

    Found in review: the guard was built with the bundled registry, so adopting
    a fallback rewrote a configured `/custom/claude --resume B` into a bare
    `claude --resume A --name S`, and every later launch bypassed the configured
    wrapper and its flags.

    The driver here stands in for a PLUGIN driver, which is the only kind this
    is reachable with: `add_declarative` does not carry a conversation probe, so
    a config-declared driver answers UNKNOWN for every reference and the guard
    never reconciles it at all. That is its own gap, noted on the plan.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "label": "Claude",
            "command": ["/custom/claude", "--house-flag"],
            "resume_strategy": "conversation_id",
            "resume_argv": ["/custom/claude", "--house-flag", "--resume"],
        },
    )
    registry.get("claude").conversation_probe = "claude"

    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S",
        working_dir=workspace,
        source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=OTHER
        ),
    )
    agents = AgentResumeState(record)
    agents.remember("claude", REF)
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)

    ConversationGuard(store, registry=registry).check(
        record, working_dir=str(workspace), apply=True
    )

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REF
    argv = updated["driver"]["launch_argv"]
    assert argv[0] == "/custom/claude" and "--house-flag" in argv
    assert REF in argv and "claude" != argv[0]


def test_a_frame_reconciles_with_the_configured_drivers_not_the_bundled_ones(
    tmp_path, monkeypatch
):
    """The other half of that finding: which registry a launch's reconcile uses.

    `prepare_agent_launch` used to build the guard with no registry at all,
    which means the bundled one whatever this installation configures.
    """
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "drivers": {
                    "claude": {
                        "label": "Claude",
                        "command": ["/custom/claude", "--house-flag"],
                        "resume_strategy": "conversation_id",
                        "resume_argv": ["/custom/claude", "--house-flag", "--resume"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    store, _record, _workspace = _session(tmp_path)
    # No environment channel: `--config` is visible only to the command that was
    # given it, so the frame must be HANDED the path. Pinning it through the
    # environment instead would outlive the call and fix every later resolution
    # in the process.
    monkeypatch.delenv("HIVE_IDE_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "elsewhere"))

    assert Frame(store, config_file=config).driver_registry().get("claude").command == [
        "/custom/claude",
        "--house-flag",
    ]

    # Handed nothing, a frame resolves the config the way every other process
    # does — here an empty one, so the bundled drivers stand.
    assert Frame(store).driver_registry().get("claude").command == ["claude"]

    # And a config that will not load leaves the bundled set rather than
    # raising into the middle of a launch.
    assert Frame(
        store, config_file=tmp_path / "nothing-here.json"
    ).driver_registry().get("claude").command == ["claude"]


def test_an_event_records_the_conversation_and_the_launch_follows_at_launch_time(
    tmp_path, stores, capsys
):
    """The contract after six review rounds: an event records, a launch renders.

    An event observes which conversation a session is on, and `resume_ids` is
    where an observation belongs. It no longer rewrites the command, because
    rendering from an event rebuilds it out of whatever config THAT process
    resolved — which cost a `--config`-selected wrapper, a name-based `codex`
    launch and, through `wake`, a prompt delivered to the previous conversation.

    The launch catches up at launch time, where the session's own drivers are
    known. That is what makes the split safe rather than merely safer, so both
    halves are asserted here together.
    """
    store, record, workspace = _session(tmp_path)
    _transcript(stores["claude"], REF)
    _transcript(stores["claude"], OTHER)

    assert main([
        "--state-home", str(store.home),
        "--workspace-key", store.workspace_key,
        "status-event",
        f"--session-id={record['id']}",
        "--state=working",
        "--driver=claude",
        f"--conversation-reference={OTHER}",
    ]) == 0
    capsys.readouterr()

    recorded = store.find_session(record["id"])
    assert recorded["agents"]["resume_ids"]["claude"] == OTHER
    assert recorded["driver"]["resume"]["reference"] == REF  # untouched by the event

    result = ConversationGuard(store).check(
        recorded, working_dir=str(workspace), apply=True
    )

    assert any("now resumes" in action for action in result["actions"])
    launched = store.find_session(record["id"])["driver"]
    assert launched["resume"]["reference"] == OTHER
    assert OTHER in launched["launch_argv"] and REF not in launched["launch_argv"]


def test_a_record_whose_launch_disagrees_keeps_the_live_conversation(
    tmp_path, stores
):
    """An upgrade case: `resume_ids` says B, the launch still resumes A.

    Older versions of this package could write exactly that. B is gone and A is
    alive, so the only correct outcome is the one the launch already has: B is
    forgotten, A keeps running, and nothing is reset to a fresh conversation.
    """
    store, record, workspace = _session(tmp_path, reference=REF)
    record["agents"]["resume_ids"]["claude"] = OTHER  # the inconsistent state
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)  # A is alive; B was never written

    reloaded = store.find_session(record["id"])
    agents = AgentResumeState(reloaded)
    assert agents.reference_for("claude") == OTHER
    assert agents.history_for("claude") == [REF]

    result = ConversationGuard(store).check(
        reloaded, working_dir=str(workspace), apply=True
    )

    assert any("forgot" in action for action in result["actions"])
    updated = store.find_session(record["id"])
    assert updated["driver"]["resume"]["reference"] == REF
    assert REF in updated["driver"]["launch_argv"]


def test_a_configured_wrapper_does_not_inherit_a_conversation_probe(tmp_path):
    """A probe is opt-IN for a configured driver, and this test asserted the
    opposite for one round.

    Inheriting it looked like a clear win: a wrapper around `claude` keeps its
    conversations where `claude` does, so without a probe every reference reads
    UNKNOWN, nothing can be reconciled, and `open` relaunches a dead
    conversation forever (review round 3). But the probe reads the IDE's OWN
    environment to find the store, so a wrapper that sets its own
    `CLAUDE_CONFIG_DIR` or `CODEX_HOME` would have its LIVE conversations
    reported GONE and their references deleted — the exact loss this phase
    exists to prevent, and the opposite of inert (review round 4).

    So the limit stands, and a wrapper that shares the store it wraps says so
    with the explicit key.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "label": "Claude",
            "command": ["/custom/claude", "--house-flag"],
            "resume_strategy": "conversation_id",
            "resume_argv": ["/custom/claude", "--house-flag", "--resume"],
        },
    )
    assert registry.get("claude").conversation_probe is None

    registry.add_declarative(
        "codex",
        {"label": "C", "command": ["/c"], "conversation_probe": "claude"},
    )
    assert registry.get("codex").conversation_probe == "claude"



# -- cross-model review of Phase 84 (round 4) ---------------------------------------


def test_the_fallback_re_renders_the_launch_of_a_record_that_disagreed(
    tmp_path, stores
):
    """Found in review: whether the LAUNCH must be rebuilt is a question about
    the driver, not about one reference.

    An older record can launch A while `resume_ids` says B. Dropping B used to
    match on the reference, decide the launch was not involved, adopt the
    survivor and report a successful fallback — while `launch_argv` still
    resumed a dead A. A second repair then found nothing to do.
    """
    third = "7f6e5d4c-3b2a-4190-8876-554433221100"
    store, record, workspace = _session(tmp_path, reference=third)  # launches a dead A
    record["agents"]["resume_ids"]["claude"] = OTHER  # and remembers a dead B
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)  # the survivor, one step back

    reloaded = store.find_session(record["id"])
    agents = AgentResumeState(reloaded)
    agents._set_history("claude", [REF, *agents.history_for("claude")])
    store.write("sessions", reloaded["id"], reloaded)

    result = ConversationGuard(store).check(
        reloaded, working_dir=str(workspace), apply=True
    )

    assert any("now resumes" in action for action in result["actions"])
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REF
    assert updated["driver"]["resume"]["reference"] == REF
    assert third not in updated["driver"]["launch_argv"]


def test_an_unproven_event_cannot_move_a_launch_that_names_something_else(
    tmp_path, stores, capsys
):
    """Found in review: `remember` short-circuits when `resume_ids` already
    names the incoming reference, which on an inconsistent record says nothing
    about what the launch is running. A bare `waiting` event for an unprobeable
    id could therefore re-render the launch away from a real conversation."""
    store, record, workspace = _session(tmp_path, reference=REF)
    record["agents"]["resume_ids"]["claude"] = OTHER
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)

    assert main([
        "--state-home", str(store.home),
        "--workspace-key", store.workspace_key,
        "status-event",
        f"--session-id={record['id']}",
        "--state=waiting",
        "--driver=claude",
        f"--conversation-reference={OTHER}",
    ]) == 0
    capsys.readouterr()

    held = store.find_session(record["id"])
    assert held["driver"]["resume"]["reference"] == REF
    assert REF in held["driver"]["launch_argv"]


def test_an_event_that_changes_nothing_keeps_the_configured_launch(
    tmp_path, stores, capsys
):
    """Found in review: the handler re-resolved the launch for every accepted
    reference, so an ordinary event for the conversation ALREADY running
    rebuilt the command from this process's config — replacing a wrapper that
    had been selected with `--config` when the session was created."""
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "label": "Claude",
            "command": ["/custom/claude", "--house-flag"],
            "resume_strategy": "conversation_id",
            "resume_argv": ["/custom/claude", "--house-flag", "--resume"],
        },
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S",
        working_dir=workspace,
        source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=REF
        ),
    )
    _transcript(stores["claude"], REF)

    assert main([
        "--state-home", str(store.home),
        "--workspace-key", store.workspace_key,
        "status-event",
        f"--session-id={record['id']}",
        "--state=working",
        "--driver=claude",
        f"--conversation-reference={REF}",
    ]) == 0
    capsys.readouterr()

    updated = store.find_session(record["id"])
    assert updated["driver"]["launch_argv"][0] == "/custom/claude"
    assert "--house-flag" in updated["driver"]["launch_argv"]


def test_the_hook_receiver_applies_the_same_launch_rule_as_its_cli_twin(
    tmp_path, stores, monkeypatch
):
    """The in-process receiver and `status-event` are two doors to one rule.

    Found by mutation: the CLI side had a test for "an unproven event may not
    move a launch that names something else" and the hook side did not, so the
    hook's narrowing could be reverted with the suite still green.
    """
    store, record, _ = _session(tmp_path, reference=REF)
    record["agents"]["resume_ids"]["claude"] = OTHER
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)
    _hook_env(monkeypatch, tmp_path, store, record)

    _hook(store, state="waiting", payload={"session_id": OTHER, "hook_event_name": "SessionStart"})

    held = store.find_session(record["id"])
    assert held["driver"]["resume"]["reference"] == REF
    assert REF in held["driver"]["launch_argv"]


# -- cross-model review of Phase 84 (round 5): one rule, three faces ---------------
#
# Rounds 1-4 patched the launch re-render case by case and rounds 4 and 5 kept
# finding another face of it. They are all one mistake: `resolve()` is the only
# renderer, so re-rendering a launch this package did not produce replaces it
# with the shape this package knows. Phase 83 settled the same question for the
# kill path — only the launch this package DEFINES may authorize acting on it.


def _wrapper_registry() -> DriverRegistry:
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "label": "Claude",
            "command": ["/custom/claude", "--house-flag"],
            "resume_strategy": "conversation_id",
            "resume_argv": ["/custom/claude", "--house-flag", "--resume"],
            "conversation_probe": "claude",
        },
    )
    return registry


def test_an_event_without_the_sessions_config_leaves_its_launch_alone(
    tmp_path, stores, capsys
):
    """Face one: a session opened with `--config`, an event arriving without it.

    The reference still moves — the next launch this package renders will pick
    it up — but the wrapper's own command is not rebuilt into the bundled one.
    """
    registry = _wrapper_registry()
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S",
        working_dir=workspace,
        source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=REF
        ),
    )
    _transcript(stores["claude"], OTHER)

    assert main([
        "--state-home", str(store.home),
        "--workspace-key", store.workspace_key,
        "status-event",
        f"--session-id={record['id']}",
        "--state=working",
        "--driver=claude",
        f"--conversation-reference={OTHER}",
    ]) == 0
    capsys.readouterr()

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == OTHER
    assert updated["driver"]["launch_argv"][0] == "/custom/claude"
    assert "--house-flag" in updated["driver"]["launch_argv"]


def test_a_launch_that_resumes_by_name_survives_a_dead_reference_beside_it(
    tmp_path, stores
):
    """Face two: a `codex` session launched by NAME, with a stale dead UUID in
    `resume_ids`. Codex resumes by name perfectly well, so the dead UUID
    establishes nothing about the launch the user is actually using — and
    resetting it to a bare `codex` discards a working session."""
    store, record, workspace = _session(tmp_path, driver_id="codex", reference=None)
    named = dict(record["driver"])
    named["launch_argv"] = ["codex", "resume", "--name", "ALPHA"]
    named["resume"] = {"reference": None, "strategy": "name"}
    record["driver"] = named
    record["agents"]["resume_ids"]["codex"] = REF  # a UUID with no rollout: gone
    store.write("sessions", record["id"], record)

    reloaded = store.find_session(record["id"])
    guard = ConversationGuard(store)
    assert guard.launch_is_ours(reloaded, "codex") is False
    guard.check(reloaded, working_dir=str(workspace), apply=True)

    updated = store.find_session(record["id"])
    assert updated["driver"]["launch_argv"] == ["codex", "resume", "--name", "ALPHA"]


def test_a_driver_that_cannot_resume_is_not_a_fallback(tmp_path, stores):
    """Face three: `conversation_probe` is independent of `resume_strategy`, so a
    wrapper can prove a conversation EXISTS and still have no way to resume it.
    Adopting one would be a fresh chat wearing a resumed conversation's name."""
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "label": "Claude",
            "command": ["/custom/claude"],
            "conversation_probe": "claude",
        },  # no resume_strategy: cannot resume anything
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S",
        working_dir=workspace,
        source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=OTHER
        ),
    )
    agents = AgentResumeState(record)
    agents.remember("claude", REF)
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)  # REF exists, OTHER does not

    guard = ConversationGuard(store, registry=registry)
    assert guard.launch_would_resume(record, "claude", REF) is False
    result = guard.check(record, working_dir=str(workspace), apply=True)

    assert not any("now resumes" in action for action in result["actions"])
    assert REF in agents.history_for("claude")


def test_the_hook_receiver_also_refuses_to_rebuild_a_launch_it_cannot_vouch_for(
    tmp_path, stores, monkeypatch
):
    """The hook and `status-event` are two doors to one rule, and mutation has
    now twice found a rule tested on only one of them."""
    registry = _wrapper_registry()
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S",
        working_dir=workspace,
        source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=REF
        ),
    )
    _transcript(stores["claude"], OTHER)
    # The hook process resolves a config that knows nothing of the wrapper.
    _hook_env(monkeypatch, tmp_path, store, record)

    _hook(store, state="working", payload={"session_id": OTHER, "hook_event_name": "UserPromptSubmit"})

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == OTHER
    assert updated["driver"]["launch_argv"][0] == "/custom/claude"


# -- cross-model review of Phase 84 (round 6): what the split closes --------------


def test_a_first_event_on_a_configured_session_leaves_its_wrapper_alone(
    tmp_path, stores, capsys
):
    """Round 6: `not launched` bypassed every vouch check, so the FIRST event on
    a freshly created configured session rewrote its wrapper into the bundled
    driver. With events out of the rendering business there is no bypass left to
    find — the command is rendered once, at launch, from the session's own
    drivers."""
    registry = _wrapper_registry()
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S",
        working_dir=workspace,
        source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=None
        ),
    )
    assert record["driver"]["launch_argv"][0] == "/custom/claude"
    _transcript(stores["claude"], OTHER)

    assert main([
        "--state-home", str(store.home),
        "--workspace-key", store.workspace_key,
        "status-event",
        f"--session-id={record['id']}",
        "--state=working",
        "--driver=claude",
        f"--conversation-reference={OTHER}",
    ]) == 0
    capsys.readouterr()

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == OTHER
    assert updated["driver"]["launch_argv"][0] == "/custom/claude"
    assert "--house-flag" in updated["driver"]["launch_argv"]


def test_a_bundled_codex_launch_by_name_survives_a_stale_dead_uuid(tmp_path, stores):
    """Round 6: the name-based `codex` case was NOT fixed, and the test that
    claimed it was hand-built its argv and took a different branch.

    This one renders the launch with the BUNDLED driver, exactly as `create`
    does, and puts a gone UUID beside it in `resume_ids`. Codex resumes by name
    perfectly well, so the dead UUID says nothing about this launch.
    """
    # A name-based launch: codex takes the session NAME in the same slot a
    # rollout id would go, and `ALPHA` probes UNKNOWN rather than GONE.
    store, record, workspace = _session(tmp_path, driver_id="codex", reference="ALPHA")
    assert "ALPHA" in record["driver"]["launch_argv"]
    before = list(record["driver"]["launch_argv"])
    record["agents"]["resume_ids"]["codex"] = REF  # a UUID with no rollout: gone
    store.write("sessions", record["id"], record)

    reloaded = store.find_session(record["id"])
    result = ConversationGuard(store).check(
        reloaded, working_dir=str(workspace), apply=True
    )

    assert any("forgot" in action for action in result["actions"])
    updated = store.find_session(record["id"])
    assert updated["driver"]["launch_argv"] == before
    assert "ALPHA" in updated["driver"]["launch_argv"]
    # The name is seeded back as the driver's own reference; the dead UUID is
    # gone for good.
    assert updated["agents"]["resume_ids"].get("codex") in (None, "ALPHA")


def test_a_reference_inside_an_argv_element_counts_as_resumable(tmp_path, stores):
    """Round 6: `launch_would_resume` demanded a whole argv element, so a plugin
    rendering `--resume=<id>` had every fallback rejected."""
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "label": "Claude",
            "command": ["/p"],
            "resume_strategy": "conversation_id",
            "resume_argv": ["/p", "--resume="],
            "conversation_probe": "claude",
        },
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S", working_dir=workspace, source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=OTHER
        ),
    )
    guard = ConversationGuard(store, registry=registry)
    rendered = registry.get("claude").resolve(
        name="S", working_dir=str(workspace), conversation_reference=REF
    )

    assert any(REF in part for part in rendered["launch_argv"])
    assert guard.launch_would_resume(record, "claude", REF) is True


class _FusedDriver:
    """A plugin-shaped driver that fuses the reference into one argv element.

    `add_declarative` always appends the reference as its own element, so a
    `--resume=<id>` renderer can only come from a plugin. This stands in for
    one — the registry below is what `load_entry_points` would have produced.
    """

    id = "claude"
    label = "Fused"
    launch_flags: list[str] = []

    def resolve(self, *, name, working_dir, conversation_reference):
        argv = ["/p"]
        if conversation_reference:
            argv.append(f"--resume={conversation_reference}")
        return {
            "id": self.id,
            "label": self.label,
            "launch_argv": argv,
            "resume": {
                "reference": conversation_reference,
                "strategy": "conversation_id",
            },
            "capabilities": ["launch", "resume", "conversation_check"],
        }

    def conversation_status(self, reference, working_dir):
        return ConversationProbe.claude(reference)


class _FusedRegistry(DriverRegistry):
    def __init__(self):
        super().__init__()
        self._drivers["claude"] = _FusedDriver()


def test_a_reference_fused_into_an_argv_element_counts_as_resumable(tmp_path, stores):
    """Round 6: `launch_would_resume` demanded a whole argv element, so a plugin
    rendering `--resume=<id>` had every surviving fallback rejected and started
    fresh instead."""
    registry = _FusedRegistry()
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S", working_dir=workspace, source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=OTHER
        ),
    )
    agents = AgentResumeState(record)
    agents.remember("claude", REF)
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)  # REF survives, OTHER does not

    guard = ConversationGuard(store, registry=registry)
    assert guard.launch_would_resume(record, "claude", REF) is True
    result = guard.check(record, working_dir=str(workspace), apply=True)

    assert any("now resumes" in action for action in result["actions"])
    assert f"--resume={REF}" in store.find_session(record["id"])["driver"]["launch_argv"]


def test_a_launch_this_installation_cannot_render_is_left_alone_with_a_warning(
    tmp_path, stores
):
    """The vouch gate, asserted where it now lives: at launch time.

    A wrapper's session whose conversation is gone, reconciled by a process that
    knows nothing of the wrapper. Rewriting the command would replace
    `/custom/claude --house-flag` with the bundled `claude`; saying so instead
    leaves a visible stalemate, which beats a silent substitution.
    """
    registry = _wrapper_registry()
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S", working_dir=workspace, source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=OTHER
        ),
    )
    agents = AgentResumeState(record)
    agents.remember("claude", REF)
    agents.remember("claude", OTHER)
    store.write("sessions", record["id"], record)
    _transcript(stores["claude"], REF)  # a survivor is available...

    # ...but this guard has the BUNDLED drivers, so it cannot render /custom/claude.
    result = ConversationGuard(store).check(
        record, working_dir=str(workspace), apply=True
    )

    assert any("not a command this installation" in w for w in result["warnings"])
    updated = store.find_session(record["id"])
    assert updated["driver"]["launch_argv"][0] == "/custom/claude"
    assert "--house-flag" in updated["driver"]["launch_argv"]


# -- a claim needs a command that would really resume it ----------------------------


def _config(tmp_path: Path, drivers: dict) -> Path:
    path = tmp_path / "hive-ide.json"
    path.write_text(json.dumps({"drivers": drivers}), encoding="utf-8")
    return path


def test_attach_refuses_a_driver_whose_command_cannot_resume(tmp_path, stores, capsys):
    """The user naming a conversation is authority; it is not a destination.

    A driver that declares no resume strategy renders the plain executable and
    carries the reference only as metadata. Attaching used to write the claim
    and that command — so the session held a conversation it could never open,
    and every session that COULD open it was refused it from then on.

    The conversation here is free and its transcript is on disk, so the probe
    and the owner check both pass: the only thing standing in the way is the
    command, which is the point.
    """
    store, record, _workspace = _session(tmp_path, reference=None)
    _transcript(stores["claude"])
    config = _config(tmp_path, {"claude": {
        "command": ["claude"], "resume_strategy": "none",
        "conversation_probe": "claude",
    }})
    before = store.find_session(record["id"])["driver"]["launch_argv"]

    code = main([
        "--state-home", str(store.home),
        "--workspace-key", store.workspace_key,
        f"--config={config}",
        "attach-conversation",
        f"--session-id={record['id']}",
        "--driver=claude",
        f"--reference={REF}",
    ])

    assert code != 0
    assert "cannot resume conversation" in capsys.readouterr().err
    saved = store.find_session(record["id"])
    assert saved["agents"]["resume_ids"] == {}
    assert saved["driver"]["launch_argv"] == before


def test_attach_without_a_driver_does_not_replace_a_wrapper_launch(
    tmp_path, stores, capsys
):
    """Attaching a conversation must not switch the session's driver as well.

    With no `--driver` the driver comes off the record, and the record here was
    launched from a wrapper this process knows nothing about. Re-rendering is how
    `/custom/claude --house-flag` becomes a bare `claude` — the substitution the
    guard and the refresh both refuse, reached through a command that is not
    about the launch at all. Naming the driver asks for it deliberately.
    """
    registry = _wrapper_registry()
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S", working_dir=workspace, source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=None
        ),
    )
    _transcript(stores["claude"])
    argv = ["--state-home", str(store.home), "--workspace-key", store.workspace_key,
            "attach-conversation", f"--session-id={record['id']}", f"--reference={REF}"]

    assert main(argv) != 0
    assert "does not generate" in capsys.readouterr().err
    saved = store.find_session(record["id"])
    assert saved["agents"]["resume_ids"] == {}
    assert saved["driver"]["launch_argv"][0] == "/custom/claude"

    assert main([*argv, "--driver=claude"]) == 0
    capsys.readouterr()
    replaced = store.find_session(record["id"])
    assert replaced["agents"]["resume_ids"] == {"claude": REF}
    assert replaced["driver"]["launch_argv"][0] == "claude", (
        "asked for by name, the driver change is the user's decision"
    )


def test_adopting_a_conversation_a_driver_cannot_resume_creates_nothing(
    tmp_path, capsys, monkeypatch
):
    """The other entry point to the same write, and it must leave no session.

    `adopt` renders the launch against the conversation it found and persists
    both together. A driver that cannot resume produced a wrapper session on a
    fresh chat, named after a conversation it was not on.
    """
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    project = home / ".claude" / "projects" / (
        "-" + "-".join(workspace.resolve().parts[1:])
    )
    project.mkdir(parents=True)
    (project / f"{REF}.jsonl").write_text(
        json.dumps(
            {"sessionId": REF, "timestamp": "2026-07-28T10:00:00.000Z",
             "type": "assistant"}
        ) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    config = _config(tmp_path, {"claude": {
        "command": ["claude"], "resume_strategy": "none",
    }})

    code = main([
        "--state-home", str(state),
        "--workspace-key", str(workspace),
        f"--config={config}",
        "adopt", "--driver=claude", "--limit=1",
    ])

    assert code != 0
    assert "cannot resume conversation" in capsys.readouterr().err
    assert StateStore(state, workspace).list("sessions") == []


# -- authority is per driver, and nothing rebuilds a command we did not write -------


def _no_tmux(monkeypatch):
    monkeypatch.setattr(Frame, "windows", lambda _self: {})
    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "apply_columns", lambda _self, _record: None)


def test_an_active_driver_we_render_cannot_authorize_deleting_another_drivers_claim(
    tmp_path, stores, monkeypatch
):
    """The move that broke the first shape of this fix, found by review.

    Authority was read off the RECORD: if its current launch was one we render,
    every claim on it was fair game. So open Claude through a wrapper with its
    own store, switch to bundled Codex, and repair without the wrapper's
    config — the Codex command is ours, so the bundled Claude probe was licensed
    to forget the wrapper's live Claude conversation. A record describes one
    launch, and that command says nothing about the store another driver used.
    """
    registry = _wrapper_registry()
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S", working_dir=workspace, source=_source(),
        driver=registry.get("claude").resolve(
            name="S", working_dir=str(workspace), conversation_reference=REF
        ),
    )
    # ...then switched to bundled Codex, which IS a command this package renders.
    record["driver"] = bundled_drivers()["codex"].resolve(
        name="S", working_dir=str(workspace), conversation_reference=None
    )
    store.write("sessions", record["id"], record)
    assert store.find_session(record["id"])["agents"]["resume_ids"] == {"claude": REF}
    _no_tmux(monkeypatch)

    result = SessionRepair(store, Frame(store, socket="test")).repair(
        store.find_session(record["id"]), apply=True
    )

    assert store.find_session(record["id"])["agents"]["resume_ids"] == {"claude": REF}
    assert any("cannot speak for" in warning for warning in result["warnings"])


def test_repair_does_not_rebuild_a_configured_command_that_shares_an_executable(
    tmp_path, stores, monkeypatch
):
    """A wrapper is not only a different executable.

    The first shape of the refresh gate asked for the same executable and no
    option we do not render — which a configured `codex resume project-chat`
    satisfies, so repair rebuilt it into a bare `codex` and dropped the session
    the wrapper existed to resume. The ordered comparison tolerates only the
    values refresh exists to move: the name and the working directory.

    This also pins the warning, which `repair()` gave no list to collect, so the
    whole diagnostic was unreachable while its gate still worked.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    stored_argv = ["codex", "resume", "project-chat", "--no-daemon"]
    record = store.create_session(
        name="S", working_dir=workspace, source=_source(),
        driver={
            "id": "codex", "label": "Codex", "capabilities": ["launch", "resume"],
            "launch_argv": list(stored_argv),
            "resume": {"strategy": "conversation_id", "reference": None},
        },
    )
    _no_tmux(monkeypatch)

    result = SessionRepair(store, Frame(store, socket="test")).repair(
        store.find_session(record["id"]), apply=True
    )

    assert store.find_session(record["id"])["driver"]["launch_argv"] == stored_argv
    assert any("does not generate" in warning for warning in result["warnings"]), (
        "and the skipped refresh has to say so"
    )


def test_clearing_a_contested_launch_does_not_rebuild_a_wrapper(
    tmp_path, stores, monkeypatch
):
    """The compound failure: one repair clearing a wrapper, then deleting behind it.

    The wrapper moved from REF to OTHER and another session legitimately owns
    REF, which its argv still names. Clearing that reference by re-rendering
    replaced `/custom/claude` with the bundled command — and `may_speak_for`
    then returned true for the same record, in the same repair, so the bundled
    probe could delete OTHER as well. The conflict is still reported; the
    command is not rebuilt out of drivers that are not this session's.
    """
    registry = _wrapper_registry()
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="MOVER", working_dir=workspace, source=_source(),
        driver=registry.get("claude").resolve(
            name="MOVER", working_dir=str(workspace), conversation_reference=REF
        ),
    )
    AgentResumeState(record).remember("claude", OTHER)
    store.write("sessions", record["id"], record)
    store.create_session(
        name="OWNER", working_dir=workspace, source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="OWNER", working_dir=str(workspace), conversation_reference=REF
        ),
    )
    _no_tmux(monkeypatch)

    result = SessionRepair(store, Frame(store, socket="test")).repair(
        store.find_session(record["id"]), apply=True
    )

    saved = store.find_session(record["id"])
    assert saved["driver"]["launch_argv"][0] == "/custom/claude"
    assert "--house-flag" in saved["driver"]["launch_argv"]
    assert saved["agents"]["resume_ids"] == {"claude": OTHER}, (
        "the conversation this session moved to survives the same repair"
    )
    assert any("cannot be re-rendered here" in w for w in result["warnings"])
