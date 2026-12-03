"""A conversation claim is MADE, not inferred from a leftover command.

Phase 84 established that `driver.resume.reference` is not evidence of what a
session is on, and made ownership read `agents.resume_ids` alone. It left one
door open, which Codex found on the shipped commit: `AgentResumeState.__init__`
calls `seed_current_driver`, which writes the LAUNCH's reference into an EMPTY
slot. So merely CONSTRUCTING the state object can acquire a conversation, and
the field that is supposed to exclude the launch gets it back.

The sequence below is the one that matters, and every step of it is ordinary:

    A is on X  ->  A moves to Y  ->  Y is deleted, the guard forgets it
                -> B attaches X  ->  one status event for A

After that last step A claims X again — from nothing but its stale argv — and B,
which legitimately holds X, is refused its own conversation.

What makes this test different from the round-11 regression it replaces: that
one manufactured the empty map and called the refusal predicate directly, so it
never ran the writer that does the damage. Here the guard really forgets, the
event really arrives through the CLI entry point, and both records are reloaded
from disk before anything is asserted.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pytest

from hive_ide.agents import AgentResumeState
from hive_ide.conversation import ConversationGuard, ConversationState
from hive_ide.drivers import ConversationProbe, bundled_drivers
from hive_ide.errors import HeldConversationError
from hive_ide.frame import Frame
from hive_ide.store import StateStore


X = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"   # the conversation B ends up on
LEGACY_REF = "cccccccc-3333-4333-8333-cccccccccccc"  # claimed by a launch alone
X_STALE = "dddddddd-4444-4444-8444-dddddddddddd"     # named by an argv left behind
MOVED_TO = "eeeeeeee-5555-4555-8555-eeeeeeeeeeee"    # where that session actually went
Y = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"   # A moves here, then it is deleted


@pytest.fixture
def claude_store(tmp_path, monkeypatch) -> Path:
    projects = tmp_path / "claude-config" / "projects"
    projects.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    return projects


def _transcript(projects: Path, reference: str) -> Path:
    path = projects / "-some-project" / f"{reference}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


def _session(store: StateStore, name: str, reference: str | None):
    return store.create_session(
        name=name,
        working_dir=store.workspace_key,
        source={"kind": "stable", "interpreter": sys.executable, "version": "test"},
        driver=bundled_drivers()["claude"].resolve(
            name=name,
            working_dir=str(store.workspace_key),
            conversation_reference=reference,
        ),
    )


def test_reference_free_status_event_after_forget_does_not_reclaim_another_sessions_conversation(
    tmp_path, claude_store
):
    """The whole sequence, with the real guard and the real event entry point."""
    from hive_ide import cli

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    # X exists throughout. Y exists until A has moved onto it.
    _transcript(claude_store, X)
    y_transcript = _transcript(claude_store, Y)

    # A is launched on X, then a status event moves it to Y.
    a = _session(store, "A", X)
    AgentResumeState(a).remember("claude", Y)
    store.write("sessions", a["id"], a)

    # Y is deleted and the REAL guard forgets it. A's argv still names X.
    y_transcript.unlink()
    guard = ConversationGuard(store)
    assert guard.status("claude", Y, str(workspace)).state == ConversationState.GONE
    assert guard.status("claude", X, str(workspace)).state == ConversationState.EXISTS
    guard.check(a, working_dir=str(workspace), apply=True)
    assert "claude" not in (store.find_session(a["id"])["agents"]["resume_ids"]), (
        "the guard forgets a conversation that is gone"
    )

    # B legitimately attaches X. Its LAUNCH has to name X too, not just its
    # slot: `refuse_owned_conversation` is bounded by the rendered argv, so a B
    # whose command carries no reference makes the "B can still launch"
    # assertion below vacuous — it would pass on any code at all.
    b = _session(store, "B", X)
    assert X in " ".join(b["driver"]["launch_argv"]), "B's command really resumes X"
    assert b["agents"]["resume_ids"]["claude"] == X

    # One status event for A, carrying NO conversation reference.
    cli.cmd_status_event(
        argparse.Namespace(
            session_id=a["id"],
            state_home=str(store.home),
            workspace_key=str(workspace),
            config=None,
            driver="claude",
            state="waiting",
            conversation_reference=None,
            subagents_running=None,
        )
    )

    a_after = store.find_session(a["id"])
    b_after = store.find_session(b["id"])

    # The first failing assertion on 2eca7d6.
    assert "claude" not in a_after["agents"]["resume_ids"], (
        "a reference-free event must not reclaim the conversation A forgot; "
        "constructing AgentResumeState re-seeded it from A's stale argv"
    )
    assert b_after["agents"]["resume_ids"]["claude"] == X, "B still holds X"

    # And the consequences, which are what the user would actually hit. Both
    # records now carry X in their rendered command, so the ownership guard
    # really does look up an owner for each of them.
    frame = Frame(store, socket="sock")
    frame.refuse_owned_conversation(b_after)        # B can launch its own chat
    with pytest.raises(HeldConversationError) as refusal:
        frame.refuse_owned_conversation(a_after)    # A may not resume B's
    assert "B" in str(refusal.value), "the refusal names the session that owns X"


def test_creating_a_session_on_a_conversation_claims_it_on_the_first_write(
    tmp_path, claude_store
):
    """Adoption's claim is persisted by `create_session`, not by a side effect.

    `_create_adopted_session` resolves the launch against the conversation the
    user picked, and the record used to acquire it only because constructing
    `AgentResumeState` filled the empty slot. With that seeding gone the claim
    has to be made outright, or adoption silently stops owning what it adopted —
    and the next session to come along takes it.
    """
    store = StateStore(tmp_path / "state", str(tmp_path / "ws"))
    record = _session(store, "ADOPTED", X)

    assert record["agents"]["resume_ids"]["claude"] == X, "claimed in the record"
    on_disk = store.find_session(record["id"])
    assert on_disk["agents"]["resume_ids"]["claude"] == X, (
        "the claim must be on the FIRST write; a claim that only exists in the "
        "returned dict is lost the moment anything re-reads the session"
    )
    assert store.find_conversation_owner(driver_id="claude", reference=X)["id"] == record["id"]


def test_a_record_with_no_agents_block_still_claims_its_launched_conversation(
    tmp_path, claude_store
):
    """Legacy conversion is where an old record's existing claim becomes explicit.

    A record written before per-driver references has no `agents` block at all,
    so its launch is the only claim it has ever been able to make. Converting it
    must carry that across — otherwise upgrading the package silently releases
    every pre-existing session's conversation.

    This is the ONLY case where the launch still speaks. An `agents` block that
    exists with an empty `resume_ids` is the opposite: a session that recorded a
    reference and gave it up (see the forget test above).
    """
    store = StateStore(tmp_path / "state", str(tmp_path / "ws"))
    record = _session(store, "OLD", X)
    record.pop("agents")                      # as an older version wrote it
    store.write("sessions", record["id"], record)

    reloaded = store.find_session(record["id"])
    assert "agents" not in reloaded, "fixture must present a genuinely legacy record"
    AgentResumeState(reloaded)
    assert reloaded["agents"]["resume_ids"]["claude"] == X, (
        "a legacy record's launch is its claim; conversion must not drop it"
    )

    forgetful = store.find_session(record["id"])
    forgetful["agents"] = {"resume_ids": {}, "resume_history": {}}
    AgentResumeState(forgetful)
    assert forgetful["agents"]["resume_ids"] == {}, (
        "an EMPTY block is not legacy — it is a session that forgot, and "
        "conversion must not hand the conversation back to it"
    )


def test_an_empty_slot_does_not_push_the_launch_into_history(tmp_path, claude_store):
    """History records a DISAGREEMENT, and an empty slot disagrees with nothing.

    `seed_current_driver` still pushes a launched reference that contradicts
    `resume_ids` into history, so an inconsistent record cannot lose the last
    trace of a real conversation. That branch needs a current reference to
    contradict. If an empty slot reached it instead, every session that had
    forgotten a conversation would leave the launch sitting in history — where
    the fallback would pick it up and resume it, re-entering by the back door
    exactly what removing the seeding closed at the front.
    """
    store = StateStore(tmp_path / "state", str(tmp_path / "ws"))
    record = _session(store, "FORGOT", X)
    state = AgentResumeState(record)
    state.forget("claude")

    reloaded = dict(record)
    AgentResumeState(reloaded)
    assert reloaded["agents"]["resume_ids"] == {}, "still forgotten"
    assert not reloaded["agents"]["resume_history"].get("claude"), (
        "an empty slot must leave history empty; a launch parked there is a "
        "claim the fallback would act on"
    )


def test_the_in_process_hook_is_the_same_entry_point_for_the_claim_rule(
    tmp_path, claude_store, monkeypatch
):
    """The CLI is not the only way an event arrives.

    `cmd_status_event` is what an external hook config calls; a pane that the
    package wired itself goes through `IdeHook.main` instead, and that path
    builds its own `AgentResumeState`. Both are writers, so both can acquire a
    conversation the moment construction does it for them — a rule enforced at
    one of two doors is not enforced.
    """
    import json

    from hive_ide.hook import IdeHook

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    _transcript(claude_store, X)

    a = _session(store, "A", X)
    AgentResumeState(a).forget("claude")      # A gave up its claim
    store.write("sessions", a["id"], a)

    b = _session(store, "B", None)
    AgentResumeState(b).remember("claude", X)
    store.write("sessions", b["id"], b)

    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", a["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)

    assert IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "waiting",
            "--driver",
            "claude",
            json.dumps({"session_id": "", "hook_event_name": "Stop"}),
        ]
    ) == 0

    assert "claude" not in store.find_session(a["id"])["agents"]["resume_ids"], (
        "the hook entry point must not re-seed A's claim from its stale argv"
    )
    assert store.find_session(b["id"])["agents"]["resume_ids"]["claude"] == X


def test_repair_leaves_nothing_for_a_later_read_to_infer_a_claim_from(
    tmp_path, claude_store
):
    """Repair builds state several times per run; a reload must stay harmless.

    The sweep hoists ONE state object precisely because rebuilding one used to
    re-seed what the previous iteration had removed. That hoist only ever
    covered the sweep's own loop — `ConversationGuard.check` constructs state
    again later in the SAME run, and the next run constructs it again from disk.

    What makes those later constructions safe is not the hoist and not the
    removed seeding: it is that clearing a duplicate clears the LAUNCH too, and
    re-renders the argv without it. Nothing is left on the record for a later
    read to infer a claim from.

    That is worth pinning because it is the load-bearing half. The first draft
    of this test asserted the slot stayed empty across a reload and passed with
    the seeding restored — it could not go red, because by then the launch was
    already gone. The assertion that moves is the one below.
    """
    from hive_ide.repair import SessionRepair

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    _transcript(claude_store, X)

    # B owns X. A's record names it too — the duplicate the sweep exists to clear.
    b = _session(store, "B", X)
    a = _session(store, "A", X)

    repair = SessionRepair(store, Frame(store, socket="sock"))
    a_record = store.find_session(a["id"])
    repair._remove_duplicate_conversation_refs(a_record, [], [], apply=True)
    store.write("sessions", a_record["id"], a_record)

    assert "claude" not in a_record["agents"]["resume_ids"], "the duplicate is cleared"
    assert AgentResumeState.reference_from_driver(a_record["driver"]) is None, (
        "the LAUNCH must be cleared with the slot; a conversation left in the "
        "stored command is a claim waiting for the next thing that reads it"
    )
    assert X not in " ".join(a_record["driver"].get("launch_argv") or []), (
        "and the argv is re-rendered without it"
    )

    # So the stages that follow — a reload, the sweep again, and the guard's own
    # construction inside the same run — have nothing to hand back.
    a_again = store.find_session(a["id"])
    AgentResumeState(a_again)
    repair._remove_duplicate_conversation_refs(a_again, [], [], apply=True)
    ConversationGuard(store).check(a_again, working_dir=str(workspace), apply=True)

    assert "claude" not in store.find_session(a["id"])["agents"]["resume_ids"]
    assert store.find_session(b["id"])["agents"]["resume_ids"]["claude"] == X, (
        "B keeps the conversation it owns throughout"
    )


def test_the_first_unproven_event_still_fills_a_slot_that_is_now_genuinely_empty(
    tmp_path, claude_store
):
    """Removing the seeding makes an old asymmetry reachable for the first time.

    `remember(proven=False)` has always been allowed to FILL an empty slot and
    forbidden to REPLACE a different one — the 2026-11-22 DJ DEV rule. Until
    now the fill arm was nearly unreachable, because constructing the state
    object had already put the launch there. With seeding gone the slot really
    can be empty when an unproven event arrives, so the arm needs its own test
    rather than inheriting one.

    Filling it is still right: a session holding no reference loses nothing by
    trusting the only one on offer. What it must not do is reach that state by
    reading its own argv, which is what the tests above pin.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    record = _session(store, "A", X)
    state = AgentResumeState(record)
    state.forget("claude")
    assert record["agents"]["resume_ids"] == {}

    # No transcript was written for Y, so this reference is unproven.
    assert state.remember("claude", Y, proven=False) is True
    assert record["agents"]["resume_ids"]["claude"] == Y

    # And it still may not displace a reference that is there.
    assert state.remember("claude", X, proven=False) is False
    assert record["agents"]["resume_ids"]["claude"] == Y, (
        "an unproven reference fills an empty slot but never replaces one"
    )


# -- the readers that answer "what is this session on right now" ---------------
#
# `session_reference` falls back to the launch when the slot is empty. That was
# harmless while the slot was never empty — construction filled it. Now that a
# forgotten conversation stays forgotten, the fallback is reachable, and it
# answers a question nobody asked it: the argv's conversation, reported as the
# session's own. Codex finding 2 on the shipped claim fix.


def test_a_session_that_forgot_its_conversation_reports_none_not_its_argv(
    tmp_path, claude_store
):
    """The accessor needs the same absent-vs-empty rule the constructor uses.

    An absent `agents` block is a record from before per-driver references, and
    its launch is the only claim it has. An EMPTY `resume_ids` is a session that
    had a reference and gave it up — asking its argv hands back exactly what it
    released.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    record = _session(store, "A", X)
    AgentResumeState(record).forget("claude")
    assert AgentResumeState.reference_from_driver(record["driver"]) == X, (
        "the stored command still names X — that is the whole hazard"
    )
    assert AgentResumeState.session_reference(record) is None, (
        "a session that forgot its conversation is ON nothing; the launch "
        "speaks for the next command, never for the session"
    )

    legacy = store.find_session(record["id"])
    legacy.pop("agents")
    assert AgentResumeState.session_reference(legacy) == X, (
        "a record with no agents block at all still falls back to its launch"
    )


def test_a_sleeping_session_does_not_advertise_a_conversation_it_released(
    tmp_path, claude_store
):
    """The sleeping status row is what the sidebar renders.

    It is a report ABOUT the session, so a released conversation showing up here
    tells the user the sleeping agent is sitting on a chat that another session
    may now own.
    """
    from hive_ide import cli

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    record = _session(store, "A", X)
    AgentResumeState(record).forget("claude")
    store.write("sessions", record["id"], record)

    cli._write_sleeping_status(store, record, "2026-11-23T12:00:00+00:00")
    row = store.read("status", record["id"])
    assert row["conversation_reference"] is None, (
        "a sleeping session reports the conversation it is on, and it is on none"
    )


def test_the_sidebar_projection_does_not_put_a_released_conversation_back(
    tmp_path, claude_store
):
    """`StateIO._legacy` projects a thin record for the sidebar and plugins.

    It re-`remember`s whatever the accessor returns, so the launch fallback was
    being copied straight into the projection's own `resume_ids` — the sidebar
    naming the conversation the session had just left.
    """
    from hive_ide.state_compat import StateIO

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    record = _session(store, "A", X)
    AgentResumeState(record).forget("claude")
    store.write("sessions", record["id"], record)

    projected = StateIO._legacy(store.find_session(record["id"]))
    assert X not in str(projected.get("agents")), (
        "the projection must not re-acquire the released conversation"
    )
    assert record["agents"]["resume_ids"] == {}, "and the real record is untouched"


def test_the_stranded_holder_release_declines_a_conversation_no_longer_claimed(
    tmp_path, claude_store
):
    """Repair would otherwise hunt a process on a conversation the session released.

    The release path exists to stop a driver stranded on THIS session's
    conversation. Once the session claims none, there is nothing of its own to
    be stranded on, and a process found on the old argv's conversation belongs
    to whoever owns it now.
    """
    from hive_ide.repair import SessionRepair

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    record = _session(store, "A", X)
    AgentResumeState(record).forget("claude")
    store.write("sessions", record["id"], record)

    repair = SessionRepair(store, Frame(store, socket="sock"))

    def _first_probe(_record):
        # Fail HERE, not after the call returns. This runs with apply=True, so
        # letting the regression proceed past this point lets repair scan real
        # host processes and SIGTERM a matching driver on a detached server —
        # a test that terminates one of the machine's own processes to prove a
        # bug. Codex round 2, finding 2.
        pytest.fail(
            "the release must decline on the empty claim, before it probes for "
            "a holder of a conversation this session no longer claims"
        )

    repair._has_live_shell_agent = _first_probe
    repair._release_stranded_holder(
        store.find_session(record["id"]), [], [], apply=True
    )


# -- what AUTHORIZES a claim: one rule, three paths that did not follow it ----------
#
# Phase 84 settled where a claim LIVES (`agents.resume_ids`, never the argv).
# These three settle what may create and destroy one. Each was reproduced against
# the real package before it was written, and each fails on the commit before
# this one for the reason its own message gives.


def _repair(store: StateStore, monkeypatch):
    """A `SessionRepair` that touches no real tmux server."""
    from hive_ide.repair import SessionRepair

    monkeypatch.setattr(Frame, "windows", lambda _self: {})
    monkeypatch.setattr(Frame, "ensure", lambda _self, _record, **_kw: False)
    monkeypatch.setattr(Frame, "apply_columns", lambda _self, _record: None)
    return SessionRepair(store, Frame(store, socket="test"))


def test_a_probe_that_cannot_speak_for_this_session_does_not_delete_its_claim(
    tmp_path, claude_store, monkeypatch
):
    """A deletion needs a driver that can answer for THIS session's own store.

    A session launched from a configured wrapper, reconciled later by a process
    running WITHOUT that config — an ordinary repair, or a hook event. `claude`
    then resolves to the bundled driver, whose probe reads `~/.claude/projects`;
    the wrapper sets its own `CLAUDE_CONFIG_DIR` and never writes there, so the
    probe answers GONE for a conversation that is alive, and the claim is
    deleted. Nothing brings it back: the conversation is then free for any
    session to take, and the wrapper's own pane goes blank behind it.

    The same call already KNOWS it cannot speak for this session — it declines
    to re-render the launch for exactly that reason, in the warning below. One
    reconcile, two answers to one question, and the destructive half wins.
    """
    from hive_ide.drivers import DriverRegistry

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    wrapper = DriverRegistry()
    wrapper.add_declarative(
        "claude",
        {
            "command": ["/custom/claude", "--house-flag"],
            "resume_strategy": "conversation_id",
            "resume_argv": ["/custom/claude", "--house-flag", "--resume"],
        },
    )
    record = store.create_session(
        name="WRAPPED",
        working_dir=workspace,
        source={"kind": "stable", "interpreter": sys.executable, "version": "test"},
        driver=wrapper.get("claude").resolve(
            name="WRAPPED", working_dir=str(workspace), conversation_reference=X
        ),
    )
    # A PARKED claim as well, persisted before repair runs: it has no stored
    # launch of its own to vouch for it, so nothing here can speak for it either.
    AgentResumeState(record).remember("codex", Y)
    store.write("sessions", record["id"], record)
    wrapper_argv = list(store.find_session(record["id"])["driver"]["launch_argv"])
    assert store.find_session(record["id"])["agents"]["resume_ids"] == {
        "claude": X,
        "codex": Y,
    }

    # TWICE, through the whole of repair, re-read from disk each time. Once is
    # not enough: `repair()` reconciles and then refreshes the launch, and a
    # refresh that rebuilt the wrapper command would make the SECOND pass think
    # this installation renders it — authority established by having destroyed
    # the evidence for it.
    repair = _repair(store, monkeypatch)
    first = repair.repair(store.find_session(record["id"]), apply=True)
    second = repair.repair(store.find_session(record["id"]), apply=True)

    saved = store.find_session(record["id"])
    assert saved["agents"]["resume_ids"] == {"claude": X, "codex": Y}, (
        "a probe belonging to a configuration that did not launch this session "
        "deleted its claim on a live conversation"
    )
    assert saved["driver"]["launch_argv"] == wrapper_argv, (
        "the wrapper's own command was rebuilt from the drivers resolved here"
    )
    for result in (first, second):
        assert any(
            "cannot speak for" in warning for warning in result["warnings"]
        ), "the stalemate has to be visible on every pass, not just the first"


def test_a_session_this_installation_launched_still_loses_a_dead_conversation(
    tmp_path, claude_store, monkeypatch
):
    """The positive control for the gate above.

    Same repair, same empty store, a launch this installation DOES generate — so
    the probe reading `~/.claude/projects` is reading this session's own store
    and its GONE is authoritative. The claim goes and the launch starts fresh.
    Without this, "keep the claim" passes by never deleting anything.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = _session(store, "OURS", X)

    _repair(store, monkeypatch).repair(store.find_session(record["id"]), apply=True)

    saved = store.find_session(record["id"])
    assert saved["agents"]["resume_ids"] == {}
    assert saved["driver"]["resume"]["reference"] is None
    assert X not in saved["driver"]["launch_argv"]


def test_a_released_conversation_is_offered_for_adoption(tmp_path, claude_store):
    """Adoption and ownership must answer about one conversation the same way.

    `conversation_references` counts `driver.resume.reference` — the stored
    launch — which is the one field ownership deliberately excludes. So after a
    session releases X, `attach-conversation` finds X free while
    `create --adopt --reference=X` reports nothing to adopt. Two commands, one
    conversation, opposite answers.

    The archived half is the one this must NOT lose: an archived wrapper's claim
    still counts, because adoption is about minting a new wrapper rather than
    resolving a conflict between two live ones.
    """
    from hive_ide.adoption import ConversationAdopter

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    released = _session(store, "RELEASER", X)
    AgentResumeState(released).forget("claude")
    store.write("sessions", released["id"], released)
    archived = _session(store, "ARCHIVED", Y)
    store.archive_session(archived["id"])

    saved = store.find_session(released["id"])
    assert X in saved["driver"]["launch_argv"], "the stale argv still names it"
    assert store.find_conversation_owner(driver_id="claude", reference=X) is None

    # A record from before per-driver references, where the launch IS the only
    # claim there has ever been, and a session that MOVED while its argv stayed.
    legacy = _session(store, "LEGACY", LEGACY_REF)
    legacy.pop("agents", None)
    store.write("sessions", legacy["id"], legacy)
    moved = _session(store, "MOVER", X_STALE)
    AgentResumeState(moved).remember("claude", MOVED_TO)
    store.write("sessions", moved["id"], moved)

    references = ConversationAdopter(store, {}).existing_references(driver_id="claude")
    assert X not in references, (
        "the stored launch of a session that released this conversation hid it "
        "from adoption, while attach-conversation considered it free"
    )
    assert Y in references, "an archived wrapper's claim still counts"
    assert LEGACY_REF in references, (
        "a record with no agents block still speaks through its launch"
    )
    assert MOVED_TO in references and X_STALE not in references, (
        "the conversation a session moved TO is the one that is wrapped"
    )


def test_a_rival_claim_in_another_workspace_is_reported_not_resolved(
    tmp_path, claude_store, monkeypatch
):
    """Two workspaces, one conversation, and no lock that spans them.

    `StateStore.mutation_lock` is per workspace while the ownership scan reads
    every workspace, so two workspaces can each scan X as free and claim it. The
    sweep then deletes whichever claim belongs to the session being repaired —
    so the survivor is decided by which workspace ran repair first, not by which
    session claimed legitimately. An archive -> attach-elsewhere -> restore
    leaves the same two claims with no evidence in either of which one won.

    A hard cross-workspace guarantee is out of scope: it needs a lock above the
    workspace. What is in scope is that the ambiguity is REPORTED, and that
    neither claim is deleted on scan order alone.
    """
    from hive_ide.repair import SessionRepair

    state = tmp_path / "state"
    mine = tmp_path / "mine"
    theirs = tmp_path / "theirs"
    mine.mkdir()
    theirs.mkdir()
    my_store = StateStore(state, mine)
    their_store = StateStore(state, theirs)

    their_record = _session(their_store, "THEIRS", X)
    my_record = _session(my_store, "MINE", X)

    # Repaired from BOTH sides, in both orders: whichever workspace runs first
    # used to win, so a test that only ever repairs one of them cannot tell the
    # fix from the fault.
    _transcript(claude_store, X)
    for store, record in (
        (my_store, my_record),
        (their_store, their_record),
        (my_store, my_record),
    ):
        result = _repair(store, monkeypatch).repair(
            store.find_session(record["id"]), apply=True
        )
        assert any(
            "is also claimed by" in warning for warning in result["warnings"]
        ), "the ambiguity has to be reported on every pass from either side"
        assert not any(
            "removed duplicate" in action for action in result["actions"]
        ), "nothing was resolved, so nothing may be reported as done"

    mine = my_store.find_session(my_record["id"])
    theirs = their_store.find_session(their_record["id"])
    assert mine["agents"]["resume_ids"] == {"claude": X}, (
        "my own claim was deleted because another WORKSPACE also claims it"
    )
    assert theirs["agents"]["resume_ids"] == {"claude": X}, (
        "the other workspace's claim must not be touched either"
    )
    warning = next(
        w
        for w in _repair(my_store, monkeypatch)
        .repair(mine, apply=False)["warnings"]
        if "is also claimed by" in w
    )
    assert "THEIRS" in warning and str(theirs["workspace_key"]) in warning, (
        "the report has to name the rival session AND where it lives, or the "
        "user cannot go and resolve it"
    )


def test_switch_driver_refuses_a_conversation_claimed_in_another_workspace(
    tmp_path, claude_store, capsys, drivers_on_path
):
    """The sixth path to the same deletion, found by the design review.

    `switch-driver` resolves the target driver's parked claim through the same
    global owner scan and forgot it on any hit — so a claim the repair sweep had
    just preserved disappeared on the next switch, and the switch that was asked
    to resume that conversation started a fresh one instead.
    """
    from hive_ide.cli import main

    state = tmp_path / "state"
    mine = tmp_path / "mine"
    theirs = tmp_path / "theirs"
    mine.mkdir()
    theirs.mkdir()
    my_store = StateStore(state, mine)
    their_store = StateStore(state, theirs)

    record = _session(my_store, "MINE", None)
    AgentResumeState(record).remember("codex", X)
    my_store.write("sessions", record["id"], record)
    theirs_record = _session(their_store, "THEIRS", None)
    AgentResumeState(theirs_record).remember("codex", X)
    their_store.write("sessions", theirs_record["id"], theirs_record)

    code = main([
        "--state-home", str(state),
        "--workspace-key", str(mine),
        "switch-driver",
        f"--session-id={record['id']}",
        "--driver=codex",
    ])

    assert code != 0
    error = capsys.readouterr().err
    assert "THEIRS" in error and "also claimed" in error
    saved = my_store.find_session(record["id"])
    assert saved["agents"]["resume_ids"]["codex"] == X, "the claim survives"
    assert saved["driver"]["id"] == "claude", "and nothing was switched"


def test_restore_refuses_to_create_a_second_claim_on_one_conversation(
    tmp_path, claude_store, capsys
):
    """Archive -> attach elsewhere -> restore, inside ONE workspace.

    Every step is serialized by the same lock, so the lock proves nothing about
    which session legitimately holds the conversation at the end. The restore is
    the moment that creates the ambiguity, and the only moment where the user
    still has both halves in view — so it is refused there rather than resolved
    later by whichever session repair happens to visit.
    """
    from hive_ide.cli import main

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    _transcript(claude_store, X)

    archived = _session(store, "AWAY", X)
    store.archive_session(archived["id"])
    taker = _session(store, "TAKER", None)
    base = ["--state-home", str(store.home), "--workspace-key", store.workspace_key]
    assert main([*base, "attach-conversation", f"--session-id={taker['id']}",
                 "--driver=claude", f"--reference={X}"]) == 0
    capsys.readouterr()

    assert main([*base, "resume", f"--session-id={archived['id']}"]) != 0

    error = capsys.readouterr().err
    assert "TAKER" in error and "two sessions claiming it" in error
    assert store.read("archive", archived["id"]) is not None, "still archived"
    assert store.find_session(archived["id"]) is None
    assert store.find_session(taker["id"])["agents"]["resume_ids"] == {"claude": X}


def test_the_first_write_does_not_claim_what_its_command_cannot_reach(
    tmp_path, claude_store
):
    """The contract at the write itself, under the two paths that call it.

    `create_session` used to claim any reference the resolved launch carried in
    its metadata. A driver that declares resume-by-id and renders a command
    without the id is the shape that exposes it — a plugin returning a
    `resume.reference` for a creation that asked for None reaches the same place —
    and the reference is not a destination in either case.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)

    record = store.create_session(
        name="DECLARED", working_dir=workspace,
        source={"kind": "stable", "interpreter": sys.executable, "version": "test"},
        driver={
            "id": "claude",
            "label": "Claude",
            "capabilities": ["launch", "resume"],
            "launch_argv": ["claude"],
            "resume": {"strategy": "conversation_id", "reference": X},
        },
    )

    assert store.find_session(record["id"])["agents"]["resume_ids"] == {}
    assert store.find_conversation_owner(driver_id="claude", reference=X) is None, (
        "and nothing else may be refused the conversation on the strength of it"
    )


def test_restore_checks_a_legacy_archive_that_owns_through_its_launch(
    tmp_path, claude_store, capsys
):
    """The restore preflight read `resume_ids`, which a legacy record has none of.

    A record written before per-driver references owns the conversation its
    LAUNCH names — the one exception the ownership rule keeps — so the preflight
    made zero lookups for exactly the records most likely to have been archived
    long enough for someone else to take their conversation.
    """
    from hive_ide.cli import main

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    _transcript(claude_store, X)

    legacy = _session(store, "OLD", X)
    legacy.pop("agents", None)
    store.write("sessions", legacy["id"], legacy)
    store.archive_session(legacy["id"])
    assert "agents" not in store.read("archive", legacy["id"]), "the premise"

    taker = _session(store, "TAKER", None)
    base = ["--state-home", str(store.home), "--workspace-key", store.workspace_key]
    assert main([*base, "attach-conversation", f"--session-id={taker['id']}",
                 "--driver=claude", f"--reference={X}"]) == 0
    capsys.readouterr()

    assert main([*base, "resume", f"--session-id={legacy['id']}"]) != 0
    assert "TAKER" in capsys.readouterr().err
    assert store.read("archive", legacy["id"]) is not None


def test_switch_driver_proceeds_when_the_target_could_not_take_the_conversation(
    tmp_path, claude_store, capsys, drivers_on_path
):
    """A refusal has to be about a collision that could actually happen.

    The disputed claim belongs to a target driver that renders no resume at all,
    so switching to it cannot take the conversation from anyone — and refusing
    blocked a provably safe switch over a conflict it was not part of. It
    proceeds, and the claim it is not using is left alone rather than dropped.
    """
    from hive_ide.cli import main

    state = tmp_path / "state"
    mine = tmp_path / "mine"
    theirs = tmp_path / "theirs"
    mine.mkdir()
    theirs.mkdir()
    my_store = StateStore(state, mine)
    their_store = StateStore(state, theirs)
    config = tmp_path / "config.json"
    config.write_text(
        '{"drivers": {"codex": {"command": ["codex"], "resume_strategy": "none"}}}',
        encoding="utf-8",
    )

    record = _session(my_store, "MINE", None)
    AgentResumeState(record).remember("codex", X)
    my_store.write("sessions", record["id"], record)
    rival = _session(their_store, "THEIRS", None)
    AgentResumeState(rival).remember("codex", X)
    their_store.write("sessions", rival["id"], rival)

    code = main([
        "--state-home", str(state),
        "--workspace-key", str(mine),
        f"--config={config}",
        "switch-driver",
        f"--session-id={record['id']}",
        "--driver=codex",
    ])
    capsys.readouterr()

    assert code == 0, "a fresh launch collides with nobody"
    saved = my_store.find_session(record["id"])
    assert saved["driver"]["id"] == "codex"
    assert saved["agents"]["resume_ids"].get("codex") == X, (
        "the disputed claim is preserved, not dropped, and not used"
    )
    assert X not in " ".join(saved["driver"]["launch_argv"])


def test_a_store_it_could_not_fully_read_keeps_the_claim_and_the_history(
    tmp_path, claude_store, monkeypatch
):
    """Phase 89 task 23: the probe's negative answer is what deletes a claim.

    `Path.glob` reports a directory it cannot open as an EMPTY one — it yields
    nothing and raises nothing — so a transcript sitting in an unreadable
    project directory read as confirmed-gone, and a live conversation's
    reference was deleted along with the history that could have brought it
    back. `unknown-is-not-a-verdict` on the one probe whose negative answer is
    destructive. Exercised as a user who cannot read the directory, through the
    full repair rather than the predicate.
    """
    if os.geteuid() == 0:
        pytest.skip("root can read a directory with mode 000")
    store = StateStore(tmp_path / "state", tmp_path / "workspace")
    (tmp_path / "workspace").mkdir(exist_ok=True)
    record = _session(store, "A", X)
    held = _transcript(claude_store, X)
    agents = AgentResumeState(record)
    agents.remember("claude", Y)
    agents.remember("claude", X)   # Y is displaced into the history, X is the claim
    store.write("sessions", record["id"], record)

    repair = _repair(store, monkeypatch)
    was = held.parent.stat().st_mode
    os.chmod(held.parent, 0o000)
    try:
        assert ConversationProbe.claude(X).state == ConversationState.UNKNOWN
        repair.repair(store.find_session(record["id"]))
    finally:
        os.chmod(held.parent, was)

    fresh = store.find_session(record["id"])
    state = AgentResumeState(fresh)
    assert state.reference_for("claude") == X, "a blind probe forgot a claim"
    assert Y in state.history_for("claude"), "the fallback history went with it"
    assert X in fresh["driver"]["launch_argv"]
