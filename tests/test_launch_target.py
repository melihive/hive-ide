"""Where a launch is going is decided ONCE, by the driver that would run it.

Four call sites used to answer "what conversation will this launch land on?"
and each answered differently: two by searching an argv for the reference, one
by reading the reference and the attach decision separately, and one —
`_agent_command` — by actually deciding. Searching the argv cannot answer it:

- a session NAMED after a conversation puts the id in the argv of a launch that
  cannot resume it, and a `resume_strategy: none` driver carries a reference it
  never renders;
- `agy -c` joins a conversation its argv never names;
- a declarative driver can render byte-identical argv with and without its
  reference and genuinely resume in both, so comparing the two renderings is no
  better than searching one of them;
- and a command this installation did not generate cannot be read by rendering
  our own, which is the reading half of the mistake `launch_is_ours` guards.

So `select_launch` makes one `LaunchTarget` per launch, from the strategy the
driver declares and one process snapshot, and validation, the collision guards,
the command tmux is given and the cleanup afterwards all read that one value.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from hive_ide.agents import AgentResumeState
from hive_ide.conversation import ConversationGuard
from hive_ide.drivers import (
    LAUNCH_FRESH,
    LAUNCH_RESUME,
    LAUNCH_UNKNOWN,
    DriverRegistry,
    bundled_drivers,
)
from hive_ide.errors import HeldConversationError
from hive_ide.frame import LAUNCH_ATTACH, Frame, LaunchTarget
from hive_ide.holders import ConversationHolders
from hive_ide.store import StateStore

REF = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"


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


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return StateStore(tmp_path / "state", workspace)


def _session(store, name, driver, reference=None):
    return store.create_session(
        name=name,
        working_dir=store.workspace_key,
        source={"kind": "stable", "interpreter": sys.executable, "version": "test"},
        driver=driver.resolve(
            name=name,
            working_dir=str(store.workspace_key),
            conversation_reference=reference,
        ),
    )


def _frame(store, monkeypatch, registry: DriverRegistry | None = None) -> Frame:
    frame = Frame(store, socket="sock")
    if registry is not None:
        monkeypatch.setattr(Frame, "driver_registry", lambda self: registry)
    return frame


class _NamedFresh:
    """A plugin-shaped driver that renders the session NAME and cannot resume.

    `add_declarative` does not propagate `name_argv`, so a driver that emits the
    name while declaring `resume_strategy: none` can only come from a plugin —
    and that is the shape where searching the argv for the reference reports a
    resume that cannot happen.
    """

    id = "claude"
    label = "Named"
    launch_flags: list[str] = []

    def resolve(self, *, name, working_dir, conversation_reference):
        return {
            "id": self.id,
            "label": self.label,
            "launch_argv": ["claude", "--name", name],
            "resume": {"strategy": "none", "reference": conversation_reference},
            "capabilities": ["launch"],
        }

    def conversation_exists(self, reference, working_dir):
        return None     # no probe of its own: UNKNOWN, never "gone"


class _PluginContinuesAWorkspace:
    """A plugin that declares its strategy in `resolve()` and nowhere else.

    The protocol asks for `resolve()`, not for a `resume_strategy` attribute, so
    reading the attribute to decide whether a command may land on the record's
    conversation lost the reference for every plugin-shaped driver.
    """

    id = "antigravity"
    label = "Wrapper"
    launch_flags: list[str] = []

    def resolve(self, *, name, working_dir, conversation_reference):
        argv = ["wrapper"] + (["reopen"] if conversation_reference else [])
        return {
            "id": self.id,
            "label": self.label,
            "launch_argv": argv,
            "resume": {
                "strategy": "workspace_continue",
                "reference": conversation_reference,
            },
            "capabilities": ["launch", "resume"],
        }

    def conversation_exists(self, reference, working_dir):
        return None


class _ClaimsResumeRendersNothing:
    """Declares id-resume and renders no id — the destination is unknowable."""

    id = "claude"
    label = "Opaque"
    launch_flags: list[str] = []

    def resolve(self, *, name, working_dir, conversation_reference):
        return {
            "id": self.id,
            "label": self.label,
            "launch_argv": ["claude"],
            "resume": {"strategy": "conversation_id", "reference": conversation_reference},
            "capabilities": ["launch", "resume"],
        }

    def conversation_exists(self, reference, working_dir):
        return None     # no probe of its own: UNKNOWN, never "gone"


class _NamedExists(_NamedFresh):
    """Renders the NAME, cannot resume — and can prove a conversation exists.

    The combination the adoption rule turns on: a candidate the driver vouches
    for, in a command that would not go there.
    """

    def conversation_exists(self, reference, working_dir):
        return reference == OTHER


def test_an_exact_resume_is_the_conversation_it_names(store, monkeypatch):
    """The compatibility control: the ordinary case keeps its answer.

    It stays green on the implementation this replaces, so it is evidence of no
    regression and of nothing else — every other test here is the discriminating
    one.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    target = _frame(store, monkeypatch).select_launch(record)

    assert (target.kind, target.reference) == (LAUNCH_RESUME, REF)
    assert list(target.argv) == record["driver"]["launch_argv"]
    # An established destination carries nothing beside it: `collides_with`
    # prefers `reference`, so a `carried` set here would be a second answer to
    # the same question, read by whichever caller looked at the wrong field.
    assert target.carried is None


def test_a_driver_that_cannot_resume_starts_a_fresh_conversation(store, monkeypatch):
    """A reference it never renders is not a destination, and not a collision.

    Searching the argv for the reference said `resume` for any driver carrying
    one, so the owner guard refused a launch that was never a collision and the
    holder guard refused an ordinary new `claude` because something else held a
    conversation this command would not have resumed.
    """
    registry = DriverRegistry({"claude": _NamedFresh()})
    record = _session(store, "SOME SESSION", registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)

    target = frame.select_launch(record)
    assert (target.kind, target.reference, target.carried) == (LAUNCH_FRESH, None, None)

    # And the owner guard declines, even though another session owns REF.
    _session(store, "B", bundled_drivers()["claude"], REF)
    frame.refuse_owned_conversation(record)


def test_a_session_named_after_a_conversation_is_not_assumed_to_be_fresh(
    store, monkeypatch
):
    """The one case the renderer cannot settle, and the direction chosen for it.

    `claude --name <id>` and a configured `command` of `["claude", "--resume",
    <id>]` with the default `resume_strategy: none` are the same two facts — the
    renderings do not vary with the reference, and the argv contains it — so no
    rule can tell the pathological name from the baked-in resume. Treating them
    as fresh told both guards there was nothing to collide over, and a second
    driver on a live conversation is the blank pane the guards exist for.
    Treating them as UNKNOWN costs a refusal for a session named exactly after a
    conversation id. That is the cheaper mistake, and this is where it is paid.
    """
    registry = DriverRegistry({"claude": _NamedFresh()})
    record = _session(store, REF, registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)

    target = frame.select_launch(record)
    assert REF in " ".join(record["driver"]["launch_argv"]), "the id IS in the argv"
    assert (target.kind, target.reference) == (LAUNCH_UNKNOWN, None)
    assert target.carried == REF, "a guard still has something to ask about"

    _session(store, "B", bundled_drivers()["claude"], REF)
    with pytest.raises(HeldConversationError):
        frame.refuse_owned_conversation(record)


def test_a_configured_command_that_bakes_in_a_resume_is_not_read_as_fresh(
    store, monkeypatch
):
    """`command = ["claude", "--resume", X]` with `resume_strategy` left at `none`.

    The driver declares nothing and the command resumes X anyway. Reading the
    declaration alone classified it fresh and dropped the reference, so both
    collision guards skipped it and a second driver started on X — which the
    argv search this replaced did catch.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "claude", {"command": ["claude", "--resume", REF], "capabilities": ["launch"]}
    )
    record = _session(store, "A", registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)

    target = frame.select_launch(record)
    assert (target.kind, target.carried) == (LAUNCH_UNKNOWN, REF)

    _session(store, "B", bundled_drivers()["claude"], REF)
    with pytest.raises(HeldConversationError):
        frame.refuse_owned_conversation(record)


def test_a_driver_that_renders_the_same_command_either_way_still_resumes(
    store, monkeypatch
):
    """The counterexample that rules out comparing the two renderings.

    `command` already carries `--resume <id>`, so the with-reference and
    without-reference renderings are byte-identical — and both resume. A diff
    sees no difference and would call a real resume `fresh`, which loses the
    owner check entirely.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "command": ["claude", "--resume", REF],
            "resume_argv": ["claude", "--resume"],
            "resume_strategy": "conversation_id",
            "capabilities": ["launch", "resume"],
        },
    )
    definition = registry.get("claude")
    assert definition.resolve(
        name="A", working_dir=str(store.workspace_key), conversation_reference=None
    )["launch_argv"] == definition.resolve(
        name="A", working_dir=str(store.workspace_key), conversation_reference=REF
    )["launch_argv"], "the premise: one command, both ways"

    record = _session(store, "A", definition, REF)
    target = _frame(store, monkeypatch, registry).select_launch(record)
    assert (target.kind, target.reference) == (LAUNCH_RESUME, REF)


def test_a_command_this_installation_did_not_generate_has_no_known_destination(
    store, monkeypatch
):
    """A wrapper's own command is read by nobody, and refuses nothing.

    `resolve()` is the only renderer there is, so interpreting a foreign command
    through it would take the wrapper's flags and store selection to be ours.
    Unknown routes to the inert outcome for an interactive launch: the user's
    intact command still runs, and repair and `verify` still report the holder.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["driver"]["launch_argv"] = [
        "/opt/custom/claude", "--profile", "work", "--resume", REF,
    ]
    frame = _frame(store, monkeypatch)

    target = frame.select_launch(record)
    assert (target.kind, target.reference) == (LAUNCH_UNKNOWN, None)

    # It still refuses a collision, on what the command CARRIES: this one
    # plainly contains the id, and a command that carries the id can reach it.
    # That is what this package has always done, and for the common case — a
    # record rendered by an older version of the same driver definition — it is
    # right. What is gone is refusing on metadata alone.
    _session(store, "B", bundled_drivers()["claude"], REF)
    assert target.carried == REF
    with pytest.raises(HeldConversationError):
        frame.refuse_owned_conversation(record)

    # And a wrapper that does not carry the id is still asked about, because a
    # command this installation cannot interpret may land anywhere — it is a
    # wrapper around the same driver, reading its own configuration. That is what
    # main did for every record, and narrowing it to "the argv contains the id"
    # lost the guard for a wrapper whose own continuation word no option list
    # knows (`["wrapper", "reopen"]`). What is gone is promising through it.
    record["driver"]["launch_argv"] = ["/opt/custom/claude", "--profile", "work"]
    quiet = frame.select_launch(record)
    assert (quiet.kind, quiet.reference) == (LAUNCH_UNKNOWN, None)
    assert quiet.carried == REF and quiet.collides_with() == (REF,)
    with pytest.raises(HeldConversationError):
        frame.refuse_owned_conversation(record)


def test_a_driver_that_claims_id_resume_and_renders_no_id_is_unknown(store, monkeypatch):
    """Declared strategy and rendered command disagree, so neither answer holds.

    Calling it `fresh` would be a guess — it may resume through something we
    cannot see — and calling it `resume` would be a claim with no evidence.
    """
    registry = DriverRegistry({"claude": _ClaimsResumeRendersNothing()})
    record = _session(store, "A", registry.get("claude"), REF)
    target = _frame(store, monkeypatch, registry).select_launch(record)
    assert (target.kind, target.reference) == (LAUNCH_UNKNOWN, None)


def test_bare_agy_is_fresh_and_a_continuation_is_unknown(store, monkeypatch):
    """Classify the COMMAND, not the driver.

    `agy` with nothing to resume starts a new conversation and is known to; only
    `agy -c` is unknowable, because it joins whatever that workspace considers
    current. Marking the whole driver unknown loses the first half.

    The bundled continuation is caught twice over — `-c` is also in the
    self-selecting option list — so the strategy rule that covers a CONFIGURED
    workspace continuation is pinned by the test below, not by this one.
    """
    frame = _frame(store, monkeypatch)
    antigravity = bundled_drivers()["antigravity"]

    fresh = _session(store, "A", antigravity, None)
    assert list(fresh["driver"]["launch_argv"]) == ["agy"]
    assert frame.select_launch(fresh).kind == LAUNCH_FRESH

    continued = _session(store, "B", antigravity, REF)
    assert list(continued["driver"]["launch_argv"]) == ["agy", "-c"]
    target = frame.select_launch(continued)
    assert (target.kind, target.reference) == (LAUNCH_UNKNOWN, None)


def test_the_command_is_selected_once_and_never_re_derived(store, monkeypatch):
    """One process snapshot per launch, and no second look when the command is built.

    Round 4: `prepare_agent_launch` read the background host and `_agent_command`
    read it again, so a host appearing in between turned the command into an
    attach and dropped the one-shot prompt it was supposed to carry, while the
    command reported success. That was fixed by adding another check beside the
    first; this pins that there is only one read to disagree with.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    snapshots: list[int] = []
    monkeypatch.setattr(
        ConversationHolders, "snapshot",
        classmethod(lambda cls: snapshots.append(1) or []),
    )
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})

    target = frame.prepare_agent_launch(record)
    assert len(snapshots) == 1, snapshots

    looks: list[int] = []
    monkeypatch.setattr(
        Frame, "_attach_argv",
        staticmethod(lambda driver, **kw: looks.append(1) or None),
    )
    Frame._agent_command(record, target)
    assert looks == [], "the command is the one already selected"


def test_an_attach_keeps_the_full_reference_its_argv_abbreviates(store, monkeypatch):
    """`claude attach` takes a short id; ownership is asked about the conversation.

    Carrying the short form as the destination would ask the owner and holder
    questions about a string no record holds.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    monkeypatch.setattr(
        ConversationHolders, "background_hosts",
        classmethod(lambda cls, ref, **kw: [{"pid": 4242, "background": True}]),
    )
    target = _frame(store, monkeypatch).select_launch(record)

    assert target.kind == LAUNCH_ATTACH
    assert target.reference == REF, "the full id, not the attach form"
    assert list(target.argv) == ["claude", "attach", ConversationHolders.attach_id(REF)]
    assert target.carries_a_prompt() is False


def test_a_pending_prompt_attaches_and_stays_unspent(store, monkeypatch):
    """An attach carries no prompt — so it keeps the prompt, it does not resume.

    Suppressing the attach to make room for the prompt was the wrong half of the
    trade: the launch resumed instead, which starts a SECOND driver on a
    conversation whose host is live, and the window build then cleared the
    prompt the moment tmux made the panes. The attach now wins, the prompt stays
    pending for the next real launch, and a caller that PROMISED to deliver one
    refuses here rather than delivering it into a second driver.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["launch_prompt"] = "carry on"
    monkeypatch.setattr(
        ConversationHolders, "background_hosts",
        classmethod(lambda cls, ref, **kw: [{"pid": 4242, "background": True}]),
    )
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    frame = _frame(store, monkeypatch)

    target = frame.select_launch(record)
    assert target.kind == LAUNCH_ATTACH
    assert target.carries_a_prompt() is False, "the cleanup must leave it pending"
    assert "carry on" not in " ".join(target.argv)

    # And the launch refuses rather than delivering it into a second driver.
    with pytest.raises(HeldConversationError) as refusal:
        frame.prepare_agent_launch(record)
    assert "carries no prompt" in str(refusal.value)


def test_the_direct_chat_path_attaches_instead_of_starting_a_second_driver(
    store, monkeypatch, claude_store
):
    """`chat` assembled its own argv, so it validated an attach and ran a resume.

    That is a second driver on a conversation whose host is live — the blank pane
    the holder guard exempts that host FOR — and `chat` is the command a
    driverless pane tells the user to run.
    """
    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(
        ConversationHolders, "background_hosts",
        classmethod(lambda cls, ref, **kw: [{"pid": 4242, "background": True}]),
    )
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(Frame, "clear_sleep", lambda self, rec: None)
    monkeypatch.setattr(Frame, "_clear_open_error", lambda self, rec: None)
    launched: list[list[str]] = []

    def run(argv, **kw):
        # `ps` comes through the same patched module; the launch is what matters.
        if list(argv)[:1] != ["ps"]:
            launched.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", run)

    frame.current_chat(record)
    assert launched == [
        ["claude", "attach", ConversationHolders.attach_id(REF)]
    ], launched


def test_cleanup_follows_the_command_that_launched_not_a_later_probe(
    store, monkeypatch, claude_store
):
    """A host appearing after the panes exist must not un-deliver a prompt.

    The handoff is cleared because the command that ran carried it. Re-probing
    the process table here instead reads "attach", leaves the prompt pending,
    and the next launch delivers it a second time.
    """
    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["handoff"] = {"target_driver_prompt": "carry on"}
    frame = _frame(store, monkeypatch)
    reads: list[int] = []

    def hosts(cls, ref, **kw):
        reads.append(1)
        # Nothing at selection; a host from the next read on.
        return [] if len(reads) <= 1 else [{"pid": 4242, "background": True}]

    monkeypatch.setattr(ConversationHolders, "background_hosts", classmethod(hosts))
    monkeypatch.setattr(Frame, "_plan_command", lambda self, rec: "true")
    monkeypatch.setattr(Frame, "_tag", lambda self, t, rec: None)
    monkeypatch.setattr(Frame, "_apply_columns", lambda self, t: None)
    monkeypatch.setattr(Frame, "_environment", lambda self, rec, role, **kw: [])
    monkeypatch.setattr(Frame, "_is_sleeping", lambda self, rec: False)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(
        Frame, "tmux",
        lambda self, argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    cleared: list[dict] = []
    monkeypatch.setattr(
        Frame, "_clear_consumed_handoff", lambda self, rec: cleared.append(rec)
    )

    frame._finish_build(record, "@7", str(store.workspace_key))
    assert len(cleared) == 1, "the launched command carried the prompt"


def test_a_holder_does_not_refuse_a_launch_that_would_not_join_it(
    store, monkeypatch, claude_store
):
    """A process on REF must not refuse a command that starts a fresh chat.

    `refuse_held_conversation` read the record's metadata reference — the same
    one the owner check already skipped for this shape — so an ordinary
    `claude --resume REF` process refused a launch that would have run a plain
    `claude`. Exercised through `prepare_agent_launch`, because each predicate
    alone was green while the pair was not.
    """
    _transcript(claude_store, REF)      # a live conversation, not a dropped one
    registry = DriverRegistry({"claude": _NamedFresh()})
    record = _session(store, "A", registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(
        ConversationHolders, "holders",
        classmethod(
            lambda cls, ref, **kw: [
                {"pid": 9191, "ppid": 1, "command": f"claude --resume {ref}",
                 "orphaned": True, "background": False}
            ]
        ),
    )

    frame.prepare_agent_launch(record)          # must not raise

    # The inverse, so this cannot become a guard that never refuses: the same
    # holder against a launch that WOULD join the conversation. A bundled
    # registry, because the driver above is the one that cannot resume.
    bundled = DriverRegistry()
    monkeypatch.setattr(Frame, "driver_registry", lambda self: bundled)
    resuming = _session(store, "B", bundled.get("claude"), REF)
    with pytest.raises(HeldConversationError):
        Frame(store, socket="sock").prepare_agent_launch(resuming)


def test_a_promise_is_refused_when_the_launch_would_not_keep_it(
    store, monkeypatch, claude_store
):
    """`wake` PROMISES a conversation, and a metadata reference is not a promise.

    The check compared the record's reference and nothing else, so two commands
    passed it that cannot keep it: a driver whose `resume_strategy` is `none`,
    which carries a reference it never renders, and a command this installation
    did not generate, whose destination cannot be established at all. In both
    cases the prompt went to a conversation nobody had established, and `wake`
    reported success.

    Checked here rather than through the CLI because this is the last place that
    can still refuse — another reconcile follows every earlier check.
    """
    _transcript(claude_store, REF)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})

    registry = DriverRegistry({"claude": _NamedFresh()})
    fresh = _session(store, "A", registry.get("claude"), REF)
    with pytest.raises(Exception) as fresh_refusal:
        _frame(store, monkeypatch, registry).prepare_agent_launch(
            fresh, expect_reference=REF
        )
    assert "start a new conversation" in str(fresh_refusal.value)

    bundled = DriverRegistry()
    monkeypatch.setattr(Frame, "driver_registry", lambda self: bundled)
    opaque = _session(store, "B", bundled.get("claude"), REF)
    opaque["driver"]["launch_argv"] = ["/opt/custom/claude", "--resume", REF]
    with pytest.raises(Exception) as opaque_refusal:
        Frame(store, socket="sock").prepare_agent_launch(opaque, expect_reference=REF)
    assert "did not generate" in str(opaque_refusal.value)


def test_the_guard_does_not_adopt_a_survivor_the_driver_cannot_resume(
    store, monkeypatch
):
    """Adoption writes a CLAIM, so it needs the command to actually go there.

    The fallback walks displaced references and adopts the newest that still
    exists. It asked whether the candidate rendering CONTAINED the reference,
    and a session named after a conversation contains it in its `--name` — so a
    driver that cannot resume at all adopted a conversation it would never open,
    and the claim then said the session was on it. The session name here is the
    candidate's id, which is the coincidence that made the old test pass.
    """
    registry = DriverRegistry({"claude": _NamedExists()})
    record = _session(store, OTHER, registry.get("claude"), REF)
    record.setdefault("agents", {}).setdefault("resume_history", {})["claude"] = [OTHER]
    store.write("sessions", record["id"], record)
    assert OTHER in " ".join(record["driver"]["launch_argv"]), "the premise"

    guard = ConversationGuard(store, registry=registry)
    guard.check(record, working_dir=str(store.workspace_key), apply=True)

    reloaded = store.read("sessions", record["id"]) or {}
    assert AgentResumeState(reloaded).reference_for("claude") is None, (
        "a conversation this launch cannot resume is not adopted"
    )
    assert OTHER not in " ".join(
        (reloaded.get("driver") or {}).get("resume", {}).get("reference") or ""
    )


def test_the_direct_chat_path_delivers_no_one_shot_input(
    store, monkeypatch, claude_store
):
    """It runs in the FOREGROUND for as long as the agent lives.

    A prompt cleared only when that exits is delivered twice by two overlapping
    `chat` calls — both build their argv while the record still holds it. So this
    path carries none: the input is taken off the record before the command is
    built and stays pending in the store for the window build, which is where a
    one-shot input is delivered and spent. That is also what this path did before
    the selection was threaded through it, and restoring a prompt to it is a
    feature, not a fix.
    """
    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["handoff"] = {"target_driver_prompt": "pick up the plan"}
    store.write("sessions", record["id"], record)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(Frame, "clear_sleep", lambda self, rec: None)
    monkeypatch.setattr(Frame, "_clear_open_error", lambda self, rec: None)
    launched: list[str] = []

    def run(argv, **kw):
        if list(argv)[:1] != ["ps"]:
            launched.append(" ".join(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", run)

    frame.current_chat(store.read("sessions", record["id"]))
    frame.current_chat(store.read("sessions", record["id"]))

    assert len(launched) == 2, launched
    assert not any("pick up the plan" in call for call in launched)
    after = store.read("sessions", record["id"]) or {}
    assert after.get("handoff"), "it is still owed, not thrown away"


def test_a_launch_consumes_the_input_that_rode_and_not_the_other(
    store, monkeypatch, claude_store
):
    """A session can hold both a `create --prompt` and a handoff prompt.

    Exactly one rides — the handoff's — and clearing both discarded a prompt the
    driver never saw, with nothing left to deliver it later.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["handoff"] = {"target_driver_prompt": "from the handoff"}
    record["launch_prompt"] = "from create --prompt"
    store.write("sessions", record["id"], record)
    frame = _frame(store, monkeypatch)

    assert Frame._delivered_inputs(record) == ("handoff",)
    assert "from the handoff" in " ".join(Frame.agent_launch_argv(record))
    assert "from create --prompt" not in " ".join(Frame.agent_launch_argv(record))

    frame._clear_consumed_handoff(record)

    after = store.read("sessions", record["id"]) or {}
    assert "handoff" not in after
    assert after.get("launch_prompt") == "from create --prompt", "still owed"


def test_a_record_saved_before_a_launch_flag_existed_still_resumes(
    store, monkeypatch, claude_store
):
    """Codex isolation is applied at the execution boundary, including to a
    stored pre-fix argv — so a record saved before `--no-daemon` existed differs
    from the current rendering by exactly that flag. Reading it as a command this
    installation did not generate made its destination unknown, and `wake`
    refused every legacy Codex session.
    """
    codex = bundled_drivers()["codex"]
    record = _session(store, "A", codex, REF)
    modern = list(record["driver"]["launch_argv"])
    assert "--no-daemon" in modern, "the premise: the flag is in the current shape"
    record["driver"]["launch_argv"] = [a for a in modern if a != "--no-daemon"]
    store.write("sessions", record["id"], record)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})

    target = frame.select_launch(record)
    assert (target.kind, target.reference) == (LAUNCH_RESUME, REF)
    # The promise a `wake` makes is kept by this record.
    frame.prepare_agent_launch(record, expect_reference=REF)
    # And the flag is still applied to what actually runs.
    assert "--no-daemon" in target.argv


def test_a_malformed_resume_block_does_not_escape_the_launch(store, monkeypatch):
    """`"resume": "bad"` made `.get` raise AttributeError out of the selection.

    `open` handles a per-session `HiveIdeError` and carries on to the next
    window; an AttributeError escapes that, so one unreadable record stopped
    every later session from opening.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["driver"]["resume"] = "bad"
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})

    target = frame.select_launch(record)          # must not raise
    assert target.reference is None               # nothing readable promises one
    # The command still NAMES a conversation, and an unreadable `resume` block is
    # no reason not to ask who is on it: the stored `claude --resume <REF>` will
    # resume REF whatever this package can read about it. Before the guards were
    # told about every id a command names, a malformed block made both of them
    # return early and the launch went ahead against an owned conversation.
    assert target.collides_with() == (REF,)
    frame.prepare_agent_launch(record)            # nor here


def test_a_queued_launch_carries_its_own_destination_to_the_gate(store, monkeypatch):
    """The gate re-checks for a holder at the end of its wait, in another process.

    It read the RECORD there, so a session that moved on during the wait had its
    frozen command released against a conversation that command does not name.
    The destination selected for this launch goes into the pane's ENVIRONMENT
    instead — never a new flag: the pane's interpreter may be pinned to an older
    package whose gate parser exits 2 on an argument it has never seen, after the
    shell has already `exec`ed it, so the pane would close with no agent.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    selected = frame.select_launch(record)

    env = " ".join(frame._environment(record, role="agent", gate=selected))
    assert f"HIVE_IDE_LAUNCH_REFERENCE={REF}" in env
    monkeypatch.setattr(Frame, "_launch_path", lambda self: "/usr/bin")
    gated = " ".join(frame._driver_argv("claude --resume " + REF, delay=4.0))
    assert "--delay" in gated and "--reference" not in gated

    # A launch that joins no conversation carries no question to the gate.
    fresh = _session(store, "B", bundled_drivers()["claude"], None)
    assert frame.select_launch(fresh).collides_with() == ()
    assert "HIVE_IDE_LAUNCH_REFERENCE" not in " ".join(
        frame._environment(fresh, role="agent", gate=None)
    )


def test_the_build_hands_the_queued_launch_its_own_destination(
    store, monkeypatch, claude_store
):
    """The window build is where a launch gets queued, so it is where the gate's
    question is set. Passing nothing left the gate re-deriving it from the record
    at the end of its wait — a record the session may have moved on from, while
    the frozen command has not.
    """
    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    calls: list[list[str]] = []

    def tmux(self, argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(Frame, "tmux", tmux)
    monkeypatch.setattr(Frame, "_plan_command", lambda self, rec: "true")
    monkeypatch.setattr(Frame, "_tag", lambda self, t, rec: None)
    monkeypatch.setattr(Frame, "_apply_columns", lambda self, t: None)
    # `_environment` is NOT faked here: it is what carries the question.
    monkeypatch.setattr(Frame, "_is_sleeping", lambda self, rec: False)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(Frame, "_launch_path", lambda self: "/usr/bin")

    frame._finish_build(record, "@7", str(store.workspace_key), launch_delay=4.0)

    agent = [c for c in calls if any("launch_gate" in str(part) for part in c)]
    assert agent, "the agent pane was not queued behind the gate"
    assert f"HIVE_IDE_LAUNCH_REFERENCE={REF}" in " ".join(agent[0])
    plan = [c for c in calls if "true" in [str(part) for part in c]]
    assert plan and "HIVE_IDE_LAUNCH_REFERENCE" not in " ".join(plan[0]), (
        "only the pane that waits behind the gate is asked the question"
    )

    # And an ATTACH is asked nothing: it joins that host on purpose, so the host
    # is not a collision for it, and the gate would refuse its own command.
    calls.clear()
    monkeypatch.setattr(
        ConversationHolders, "background_hosts",
        classmethod(lambda cls, ref, **kw: [{"pid": 4242, "background": True}]),
    )
    frame._finish_build(record, "@7", str(store.workspace_key), launch_delay=4.0)
    attaching = [c for c in calls if any("launch_gate" in str(part) for part in c)]
    assert attaching, "the attach was not queued behind the gate"
    joined = " ".join(attaching[0])
    # Set, and EMPTY: a frame that speaks this protocol always answers, so the
    # gate can tell a considered "nothing to check" from an older frame that
    # carried no answer and must fall back to the record.
    assert "HIVE_IDE_LAUNCH_REFERENCE=" in joined
    assert f"HIVE_IDE_LAUNCH_REFERENCE={REF}" not in joined


def test_consuming_a_prompt_never_writes_back_a_session_that_is_gone(
    store, monkeypatch, claude_store
):
    """On the `chat` path this runs after an interactive driver EXITS.

    That can be hours, and the read used to fall back to the in-memory record
    and write it back — so a session archived or deleted while the driver was
    open came back from the dead, with whatever else the record held at launch
    time.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["handoff"] = {"target_driver_prompt": "pick up the plan"}
    store.write("sessions", record["id"], record)
    frame = _frame(store, monkeypatch)

    store.delete("sessions", record["id"])      # archived while the driver ran
    frame._clear_consumed_handoff(record)

    assert store.read("sessions", record["id"]) is None, "it stayed gone"
    assert "handoff" not in record, "and the in-memory copy is still consumed"


def test_a_prompt_queued_after_delivery_is_not_consumed_by_the_old_launch(
    store, monkeypatch, claude_store
):
    """Only the inputs THIS launch carried are spent.

    The cleanup popped the keys by name, so a handoff queued while the driver was
    running was deleted by the launch that never delivered it — and the next
    launch had nothing to deliver.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["handoff"] = {"target_driver_prompt": "the first one"}
    store.write("sessions", record["id"], record)
    frame = _frame(store, monkeypatch)

    queued = store.read("sessions", record["id"])
    queued["handoff"] = {"target_driver_prompt": "queued while it ran"}
    store.write("sessions", record["id"], queued)

    frame._clear_consumed_handoff(record)

    after = store.read("sessions", record["id"]) or {}
    assert after.get("handoff") == {"target_driver_prompt": "queued while it ran"}


def test_a_background_host_only_exempts_a_launch_that_is_attaching(
    store, monkeypatch, claude_store
):
    """The exemption exists because an attach JOINS that host on purpose.

    Applied to every launch kind, it also exempted a queued `--resume` released
    after the conversation moved into the background — which is a second driver
    on a live conversation, the exact fault this guard exists for. The launch
    gate reaches that state by construction: it freezes a command and re-checks
    seconds later.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    host = {
        "pid": 4242, "ppid": 1, "command": f"claude bg-pty-host --session-id {REF}",
        "orphaned": False, "background": True,
    }
    monkeypatch.setattr(
        ConversationHolders, "holders", classmethod(lambda cls, ref, **kw: [host])
    )
    monkeypatch.setattr(
        ConversationHolders, "background_tree", classmethod(lambda cls, ref, **kw: {4242})
    )

    resuming = LaunchTarget(LAUNCH_RESUME, "claude", REF, None, ())
    with pytest.raises(HeldConversationError):
        frame.refuse_held_conversation(record, resuming)

    attaching = LaunchTarget(LAUNCH_ATTACH, "claude", REF, None, ())
    frame.refuse_held_conversation(record, attaching)      # must not raise


def test_the_respawn_path_keeps_a_handoff_an_attach_could_not_deliver(
    store, monkeypatch, claude_store
):
    """`chat` into an idle agent pane cleared the handoff whatever it launched.

    With a background host the respawn attaches, an attach carries no argv, and
    the prompt was dropped without ever being delivered. The respawn now
    consumes what the command it launched carried, which is the same rule the
    window build uses.
    """
    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["handoff"] = {"target_driver_prompt": "pick up the plan"}
    store.write("sessions", record["id"], record)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {"agent": "%2"})
    monkeypatch.setattr(Frame, "pane_pid", lambda self, pane: 100)
    monkeypatch.setattr(Frame, "safe_working_dir", lambda self, rec: "/tmp")
    monkeypatch.setattr(Frame, "_environment", lambda self, rec, role, **kw: [])
    monkeypatch.setattr(Frame, "_clear_open_error", lambda self, rec: None)
    monkeypatch.setattr(
        Frame, "tmux",
        lambda self, argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    monkeypatch.setattr(
        ConversationHolders, "background_hosts",
        classmethod(lambda cls, ref, **kw: [{"pid": 4242, "background": True}]),
    )

    assert frame.respawn_agent(store.read("sessions", record["id"]), "%2") is True

    after = store.read("sessions", record["id"]) or {}
    assert after.get("handoff"), "an attach delivered nothing, so nothing is spent"

    # The inverse, so this cannot become a respawn that never consumes: with no
    # host the command is a resume, the prompt rides on its argv, and it is spent.
    monkeypatch.setattr(
        ConversationHolders, "background_hosts", classmethod(lambda cls, ref, **kw: [])
    )
    assert frame.respawn_agent(store.read("sessions", record["id"]), "%2") is True
    assert not (store.read("sessions", record["id"]) or {}).get("handoff")


def test_the_gate_asks_about_the_frozen_command_not_the_current_record(
    store, monkeypatch, claude_store
):
    """The whole round trip, in the shape the gate really runs in.

    The gate is a separate process with no record in hand. Two earlier versions
    of this test observed nothing: one asserted None with the store environment
    removed, which is None whether the environment is read or not; the other gave
    the environment and the record the SAME reference and returned a holder for
    anything, so an implementation that merely checked the variable EXISTED and
    then read the record still passed. Here the record has moved on — which is
    the whole point of freezing the destination — and only the frozen one is
    held.
    """
    from hive_ide import launch_gate

    record = _session(store, "A", bundled_drivers()["claude"], REF)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", str(store.workspace_key))
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    # The session moved to OTHER while the command for REF waited.
    moved = store.read("sessions", record["id"])
    moved["driver"] = bundled_drivers()["claude"].resolve(
        name="A", working_dir=str(store.workspace_key), conversation_reference=OTHER
    )
    store.write("sessions", record["id"], moved)
    monkeypatch.setattr(
        ConversationHolders, "holders",
        classmethod(
            lambda cls, ref, **kw: [
                {"pid": 9191, "ppid": 1, "command": f"claude --resume {ref}",
                 "orphaned": True, "background": False}
            ]
            if ref == REF      # only the FROZEN conversation is held
            else []
        ),
    )

    monkeypatch.setenv("HIVE_IDE_LAUNCH_REFERENCE", REF)
    reason = launch_gate.held_conversation_reason()
    assert reason and "9191" in reason, reason

    # EMPTY: this frame considered the question and there is none to ask, even
    # though the record names a conversation.
    monkeypatch.setenv("HIVE_IDE_LAUNCH_REFERENCE", "")
    assert launch_gate.held_conversation_reason() is None

    # ABSENT: an older frame built this command and carried no answer, so the
    # record is asked exactly as that frame's own gate asked it — which here
    # names OTHER, and nothing holds OTHER.
    monkeypatch.delenv("HIVE_IDE_LAUNCH_REFERENCE")
    assert launch_gate.held_conversation_reason() is None

    # ...and the same absent case DOES refuse when the record's own conversation
    # is the held one, which is the guard the mixed pairing would otherwise lose.
    back = store.read("sessions", record["id"])
    back["driver"] = bundled_drivers()["claude"].resolve(
        name="A", working_dir=str(store.workspace_key), conversation_reference=REF
    )
    store.write("sessions", record["id"], back)
    legacy = launch_gate.held_conversation_reason()
    assert legacy and "9191" in legacy, legacy


def test_a_command_that_forks_is_not_the_conversation_it_names(store, monkeypatch):
    """`--fork-session` starts a NEW conversation from the one it resumes.

    The id beside it is the SOURCE, so a command carrying it lands somewhere the
    record cannot name — and `wake` promised delivery into the source while the
    prompt went to the fork. The option list is the one the holder path already
    keeps for this exact reason, and like there it can only ever refuse.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "command": ["claude"],
            "resume_argv": ["claude", "--fork-session", "--resume"],
            "resume_strategy": "conversation_id",
            "capabilities": ["launch", "resume"],
        },
    )
    record = _session(store, "A", registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    assert REF in " ".join(record["driver"]["launch_argv"]), "the id IS in the argv"

    target = frame.select_launch(record)
    assert (target.kind, target.reference) == (LAUNCH_UNKNOWN, None)
    assert target.carried == REF, "a guard still asks about what it carries"

    with pytest.raises(Exception) as refusal:
        frame.prepare_agent_launch(record, expect_reference=REF)
    assert "did not generate" in str(refusal.value) or "new conversation" in str(
        refusal.value
    )


def test_a_configured_continuation_still_guards_the_conversation_it_may_rejoin(
    store, monkeypatch, claude_store
):
    """`claude --continue` names no id and rejoins the latest conversation.

    With the record naming X and a `claude --resume X` process alive, reading the
    command as fresh dropped the guard for a launch that can genuinely collide —
    main asked about that reference. It carries no destination, so it cannot be
    promised; it carries a possible one, so it is still asked about.
    """
    _transcript(claude_store, REF)
    registry = DriverRegistry()
    registry.add_declarative(
        "claude", {"command": ["claude", "--continue"], "capabilities": ["launch"]}
    )
    record = _session(store, "A", registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    assert REF not in " ".join(record["driver"]["launch_argv"]), "and names no id"

    target = frame.select_launch(record)
    assert (target.kind, target.carried) == (LAUNCH_UNKNOWN, REF)

    monkeypatch.setattr(
        ConversationHolders, "holders",
        classmethod(
            lambda cls, ref, **kw: [
                {"pid": 9191, "ppid": 1, "command": f"claude --resume {ref}",
                 "orphaned": True, "background": False}
            ]
        ),
    )
    with pytest.raises(HeldConversationError):
        frame.prepare_agent_launch(record)


def test_a_configured_workspace_continuation_names_no_conversation(store, monkeypatch):
    """A driver can continue a workspace under a flag of its own.

    The bundled `agy -c` is caught by the self-selecting option list as well, so
    only a configured continuation reaches the strategy rule — and without this
    the rule could be removed with every other test still green (found by a
    surviving mutant, not by reading).
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "antigravity",
        {
            "command": ["agy"],
            "resume_argv": ["agy", "--pick-up-where-i-left-off"],
            "resume_strategy": "workspace_continue",
            "capabilities": ["launch", "resume"],
        },
    )
    record = _session(store, "A", registry.get("antigravity"), REF)
    frame = _frame(store, monkeypatch, registry)
    argv = " ".join(record["driver"]["launch_argv"])
    assert "--pick-up" in argv and REF not in argv, "the premise"

    target = frame.select_launch(record)
    assert (target.kind, target.reference) == (LAUNCH_UNKNOWN, None)


def test_a_foreground_chat_never_erases_the_inputs_it_does_not_deliver(
    store, monkeypatch, claude_store
):
    """The reconcile inside the launch PERSISTS the record it is given.

    So taking the one-shot inputs off that record to keep them off the command
    wrote the stripped copy back, and a pending handoff and launch prompt were
    gone for good with neither reaching a driver. Here the reference has no
    transcript, so the guard really drops it and really writes — which is what
    the first version of this test never reached, and why it passed over the bug.
    """
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    record["handoff"] = {"target_driver_prompt": "pick up the plan"}
    record["launch_prompt"] = "and start here"
    store.write("sessions", record["id"], record)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(Frame, "clear_sleep", lambda self, rec: None)
    monkeypatch.setattr(Frame, "_clear_open_error", lambda self, rec: None)
    launched: list[str] = []

    def run(argv, **kw):
        if list(argv)[:1] != ["ps"]:
            launched.append(" ".join(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("hive_ide.frame.subprocess.run", run)

    frame.current_chat(store.read("sessions", record["id"]))

    after = store.read("sessions", record["id"]) or {}
    assert (after.get("driver") or {}).get("resume", {}).get("reference") is None, (
        "the premise: the guard dropped the gone conversation and WROTE"
    )
    assert after.get("handoff") == {"target_driver_prompt": "pick up the plan"}
    assert after.get("launch_prompt") == "and start here"
    assert launched and not any(
        "pick up the plan" in call or "and start here" in call for call in launched
    ), "and neither rode on the command"


def test_a_wrappers_own_continuation_word_still_guards_the_conversation(
    store, monkeypatch, claude_store
):
    """No option list knows `["wrapper", "reopen"]`.

    A driver whose whole strategy is to continue a WORKSPACE may reopen the
    conversation the record names while naming nothing, so the guards are given
    that reference even though nothing can be promised through it. Checking only
    the recognized continuation flags left this shape unguarded, and the test
    that came with it checked the destination kind and never the guard.
    """
    _transcript(claude_store, REF)
    registry = DriverRegistry()
    registry.add_declarative(
        "antigravity",
        {
            "command": ["wrapper"],
            "resume_argv": ["wrapper", "reopen"],
            "resume_strategy": "workspace_continue",
            "capabilities": ["launch", "resume"],
        },
    )
    record = _session(store, "A", registry.get("antigravity"), REF)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    argv = " ".join(record["driver"]["launch_argv"])
    assert "reopen" in argv and REF not in argv, "the premise"

    target = frame.select_launch(record)
    assert (target.kind, target.reference, target.carried) == (
        LAUNCH_UNKNOWN, None, REF,
    )
    monkeypatch.setattr(
        ConversationHolders, "holders",
        classmethod(
            lambda cls, ref, **kw: [
                {"pid": 9191, "ppid": 1, "command": f"claude --resume {ref}",
                 "orphaned": True, "background": False}
            ]
        ),
    )
    with pytest.raises(HeldConversationError):
        frame.prepare_agent_launch(record)


def test_reconciliation_does_not_claim_the_source_of_a_fork(store, monkeypatch):
    """Adoption asks the same question a launch does, so it needs the same rule.

    With the self-selecting check in the frame only, the guard's history recovery
    reached `rendered_destination` directly and adopted a survivor whose rendered
    command FORKS it — writing a claim on a conversation this session never
    joins, which can then stop another session attaching to it.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "command": ["claude"],
            "resume_argv": ["claude", "--fork-session", "--resume"],
            "resume_strategy": "conversation_id",
            "capabilities": ["launch", "resume", "conversation_check"],
            "conversation_probe": "claude",
        },
    )
    record = _session(store, "A", registry.get("claude"), REF)
    record.setdefault("agents", {}).setdefault("resume_history", {})["claude"] = [OTHER]
    store.write("sessions", record["id"], record)

    guard = ConversationGuard(store, registry=registry)
    assert guard.launch_would_resume(record, "claude", OTHER) is False, (
        "a command that forks the candidate cannot adopt it"
    )


def test_an_older_frames_queued_attach_is_not_refused_by_its_own_host(
    store, monkeypatch, claude_store
):
    """The compatibility path must keep the exemption that goes with its answer.

    An older frame carries no destination, and labelling its command a RESUME
    made the gate report that session's own background host as a conflicting
    holder — so a queued `claude attach` opened a shell instead of joining the
    session it was queued for. Handing the check no target lets it select for
    itself, exactly as that frame's own gate did.
    """
    from hive_ide import launch_gate

    record = _session(store, "A", bundled_drivers()["claude"], REF)
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", str(store.workspace_key))
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.delenv("HIVE_IDE_LAUNCH_REFERENCE", raising=False)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    host = {
        "pid": 4242, "ppid": 1, "command": f"claude bg-pty-host --session-id {REF}",
        "orphaned": False, "background": True,
    }
    monkeypatch.setattr(
        ConversationHolders, "holders", classmethod(lambda cls, ref, **kw: [host])
    )
    monkeypatch.setattr(
        ConversationHolders, "background_hosts", classmethod(lambda cls, ref, **kw: [host])
    )
    monkeypatch.setattr(
        ConversationHolders, "background_tree", classmethod(lambda cls, ref, **kw: {4242})
    )

    assert launch_gate.held_conversation_reason() is None, (
        "its own host is what it is queued to attach to"
    )


def test_a_plugin_declares_its_strategy_in_what_it_renders(store, monkeypatch):
    """`resolve()` is the whole protocol — an attribute is not part of it.

    A plugin returning `resume.strategy = "workspace_continue"` without a
    `resume_strategy` attribute was classified correctly (unknown) and then lost
    the reference a guard needs, because the two answers came from two places.
    Both now come from the rendered result.
    """
    registry = DriverRegistry({"antigravity": _PluginContinuesAWorkspace()})
    record = _session(store, "A", registry.get("antigravity"), REF)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    assert not hasattr(registry.get("antigravity"), "resume_strategy"), "the premise"

    target = frame.select_launch(record)
    assert (target.kind, target.reference, target.carried) == (
        LAUNCH_UNKNOWN, None, REF,
    )
    assert target.collides_with() == (REF,)

    monkeypatch.setattr(
        ConversationHolders, "holders",
        classmethod(
            lambda cls, ref, **kw: [
                {"pid": 9191, "ppid": 1, "command": f"claude --resume {ref}",
                 "orphaned": True, "background": False}
            ]
        ),
    )
    with pytest.raises(HeldConversationError):
        frame.prepare_agent_launch(record)


def _baked_in_registry(baked: str) -> DriverRegistry:
    """A wrapper whose resume command already names a conversation of its own."""
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "command": ["claude"],
            "resume_argv": ["claude", "--resume", baked],
            "resume_strategy": "conversation_id",
            "capabilities": ["launch", "resume", "conversation_check"],
            "conversation_probe": "claude",
        },
    )
    return registry


def test_a_resume_command_with_a_second_id_baked_in_promises_nothing(
    store, monkeypatch, claude_store
):
    """`claude --resume B <A>` resumes B and reads A as a prompt.

    The declaration says resume-by-id and the argv does carry A, so both tests
    the destination used to apply are satisfied — and it reported A. Nothing in
    `OVERRIDING_SELECTION_OPTIONS` sees this: the baked id is a bare positional,
    not an option. So the command itself has to be read, and a resume command
    that already names a conversation cannot vouch for the one we appended.
    """
    registry = _baked_in_registry(OTHER)
    record = _session(store, "A", registry.get("claude"), REF)
    argv = record["driver"]["launch_argv"]
    assert argv[:3] == ["claude", "--resume", OTHER] and REF in argv, "the premise"

    target = _frame(store, monkeypatch, registry).select_launch(record)

    assert (target.kind, target.reference) == (LAUNCH_UNKNOWN, None)
    assert target.carried == REF, (
        "a collision guard is still told which conversation the command may land on"
    )
    # The guards are told about the BAKED id too, which is where this command
    # actually lands — see `test_the_guard_asks_who_is_on_the_id_a_command_bakes_in`.
    # This test is about the DESTINATION: a command that names two conversations
    # promises neither, so nothing may be claimed or adopted through it.
    guard = ConversationGuard(store, registry=registry)
    assert guard.launch_would_resume(record, "claude", REF) is False, (
        "and it may not be adopted or claimed through either"
    )


def test_a_truthful_resume_command_still_resumes(store, monkeypatch, claude_store):
    """The positive control: the same wrapper shape, without a baked-in id.

    Otherwise "promises nothing" passes by promising nothing ever, and every
    configured driver that genuinely resumes by id loses its wake and its
    history fallback.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {
            "command": ["/custom/claude"],
            "resume_argv": ["/custom/claude", "--resume"],
            "resume_strategy": "conversation_id",
            "capabilities": ["launch", "resume", "conversation_check"],
            "conversation_probe": "claude",
        },
    )
    record = _session(store, "A", registry.get("claude"), REF)

    target = _frame(store, monkeypatch, registry).select_launch(record)

    assert (target.kind, target.reference) == (LAUNCH_RESUME, REF)
    assert ConversationGuard(store, registry=registry).launch_would_resume(
        record, "claude", REF
    ) is True


def test_a_working_directory_holding_an_id_is_not_a_baked_in_conversation(
    store, monkeypatch, claude_store
):
    """A path component is not a conversation the command names.

    `codex resume -C /srv/<uuid>/repo <REF>` carries two UUID-shaped strings and
    resumes exactly one conversation. Scanning for ids anywhere in the argv — the
    obvious way to write this check — refuses that launch and strands the
    session.
    """
    workspace = store.home.parent / f"srv-{OTHER}" / "repo"
    workspace.mkdir(parents=True)
    moved = StateStore(store.home, workspace)
    record = _session(moved, "A", bundled_drivers()["codex"], REF)
    assert OTHER in " ".join(record["driver"]["launch_argv"]), "the premise"

    target = _frame(moved, monkeypatch).select_launch(record)

    assert (target.kind, target.reference) == (LAUNCH_RESUME, REF)


def test_a_configured_resume_template_ending_in_a_bare_word_promises_nothing(
    store, monkeypatch, claude_store
):
    """A baked selector need not be UUID-shaped: `codex resume project-chat`.

    Rendering appends our reference, so codex gets `resume project-chat <A>` —
    it resumes `project-chat` and reads A as the prompt. The id scan cannot see
    this, because `project-chat` is not id-shaped, and nothing structural
    separates it from the legitimate `resume` subcommand in front of it. So a
    DECLARED template whose last token is a bare word is not vouched for, and
    the command promises nothing.

    The cost is real and accepted: a configured driver mirroring `codex resume`
    is UNKNOWN and loses its wake. The cost the other way is a prompt delivered
    into somebody else's conversation.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "codex",
        {
            "command": ["codex"],
            "resume_argv": ["codex", "resume", "project-chat"],
            "resume_strategy": "conversation_id",
            "capabilities": ["launch", "resume"],
        },
    )
    record = _session(store, "A", registry.get("codex"), REF)
    assert "project-chat" in record["driver"]["launch_argv"], "the premise"

    target = _frame(store, monkeypatch, registry).select_launch(record)

    assert (target.kind, target.reference) == (LAUNCH_UNKNOWN, None)
    assert ConversationGuard(store, registry=registry).launch_would_resume(
        record, "codex", REF
    ) is False


def test_the_bundled_drivers_own_templates_are_vouched_for(
    store, monkeypatch, claude_store
):
    """The control for the rule above, and the reason it is provenance-based.

    `codex resume` ends in a bare word too. This package wrote that template, so
    it knows the word is the subcommand — which is exactly the knowledge a
    configured template does not come with. Without this, "unvouched" would take
    every Codex session in the install with it.
    """
    record = _session(store, "A", bundled_drivers()["codex"], REF)

    target = _frame(store, monkeypatch).select_launch(record)

    assert (target.kind, target.reference) == (LAUNCH_RESUME, REF)


def test_a_working_directory_ending_in_an_id_is_not_a_second_conversation(
    store, monkeypatch, claude_store
):
    """`-C /srv/job=<uuid>` is a directory, not a selector.

    The id scan split every token on `=` to catch `--flag=<id>`, so the tail of
    a path became a conversation the command names — and a legitimate resume was
    refused. Only a token that starts with `-` carries an option value.
    """
    workspace = store.home.parent / f"srv-job={OTHER}"
    workspace.mkdir(parents=True)
    moved = StateStore(store.home, workspace)
    record = _session(moved, "A", bundled_drivers()["codex"], REF)
    assert any(OTHER in str(part) for part in record["driver"]["launch_argv"])

    target = _frame(moved, monkeypatch).select_launch(record)

    assert (target.kind, target.reference) == (LAUNCH_RESUME, REF)


# --- every conversation a command NAMES, and the protocol that carries them ---

#: A third conversation, for the controls: an id that appears in a PROMPT or a
#: session name is not a conversation this launch can reach.
PROMPTED = "cccccccc-3333-4333-8333-cccccccccccc"


def _queued_pane_env(frame, record, store, monkeypatch, *, delay: float = 4.0) -> dict:
    """The environment tmux is really given for a pane queued behind the gate.

    Captured from the build rather than composed by the test: the writer and the
    reader agreeing is the thing under test, and a test that writes the variables
    itself cannot observe a disagreement.
    """
    calls: list[list[str]] = []
    monkeypatch.setattr(
        Frame,
        "tmux",
        lambda self, argv, **kw: (
            calls.append(list(argv)),
            subprocess.CompletedProcess(argv, 0, "", ""),
        )[1],
    )
    monkeypatch.setattr(Frame, "_plan_command", lambda self, rec: "true")
    monkeypatch.setattr(Frame, "_tag", lambda self, t, rec: None)
    monkeypatch.setattr(Frame, "_apply_columns", lambda self, t: None)
    monkeypatch.setattr(Frame, "_is_sleeping", lambda self, rec: False)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(Frame, "_launch_path", lambda self: "/usr/bin")
    frame._finish_build(record, "@7", str(store.workspace_key), launch_delay=delay)
    agent = [c for c in calls if any("launch_gate" in str(part) for part in c)]
    assert agent, "the agent pane was not queued behind the gate"
    env: dict = {}
    for flag, value in zip(agent[0], agent[0][1:]):
        if flag == "-e" and "=" in str(value):
            key, _, val = str(value).partition("=")
            env[key] = val
    return env


def _holding(pid: int, reference: str, **extra) -> dict:
    row = {
        "pid": pid,
        "ppid": 1,
        "command": f"claude --resume {reference}",
        "orphaned": False,
        "background": False,
    }
    row.update(extra)
    return row


def test_the_guard_asks_who_is_on_the_id_a_command_bakes_in(
    store, monkeypatch, claude_store
):
    """`claude --resume B <A>` resumes B. Both guards only ever asked about A.

    So the one conversation this command really lands on was the one nobody
    checked, and an ordinary open put a second driver on it — the blank pane the
    guards exist to prevent, reached through the guards themselves.
    """
    _transcript(claude_store, REF)
    registry = _baked_in_registry(OTHER)
    record = _session(store, "A", registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))

    target = frame.select_launch(record)
    assert target.collides_with() == (REF, OTHER), (
        "what the command carries first, then every other id it names"
    )

    _session(store, "B", bundled_drivers()["claude"], OTHER)   # only B is owned
    with pytest.raises(HeldConversationError) as refused:
        frame.prepare_agent_launch(record)
    assert OTHER[:8] in str(refused.value) and "B" in str(refused.value)


def test_a_process_on_the_id_a_command_bakes_in_refuses_the_launch(
    store, monkeypatch, claude_store
):
    """The same hole in the other guard: a live driver on B, and nothing asked."""
    _transcript(claude_store, REF)
    registry = _baked_in_registry(OTHER)
    record = _session(store, "A", registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(
        ConversationHolders,
        "holders",
        classmethod(
            lambda cls, ref, **kw: [_holding(7272, ref)] if ref == OTHER else []
        ),
    )

    with pytest.raises(HeldConversationError) as refused:
        frame.prepare_agent_launch(record)
    assert "7272" in str(refused.value) and OTHER[:8] in str(refused.value)


def test_an_instruction_that_quotes_a_conversation_id_is_not_a_collision(
    store, monkeypatch, claude_store
):
    """The over-refusal control, and the reason the scan reads the STORED argv.

    A one-shot prompt is appended to the command the frame runs, so a prompt that
    happens to quote a conversation id — asking an agent about a session someone
    else is in is an ordinary thing to do — would turn the user's own text into
    refusal evidence. The command cannot reach a conversation because its prompt
    mentions one.
    """
    _transcript(claude_store, REF)
    registry = _baked_in_registry(OTHER)
    record = _session(store, "A", registry.get("claude"), REF)
    # The id ALONE, as its own token: a prompt is appended as one positional
    # argument, and `conversation_ids_in` reads a token that IS an id. An id
    # quoted inside a sentence is not extracted by either the stored-argv scan or
    # the rendered-argv scan, so a prose prompt cannot tell them apart — and
    # being handed a conversation id as the whole instruction is the ordinary
    # case ("look at <id>"), not the exotic one.
    record["launch_prompt"] = PROMPTED
    store.write("sessions", record["id"], record)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    _session(store, "B", bundled_drivers()["claude"], PROMPTED)   # genuinely owned

    target = frame.select_launch(store.read("sessions", record["id"]))

    assert PROMPTED in " ".join(target.argv), "the prompt still rides on the command"
    assert PROMPTED not in target.collides_with(), "and is not a conversation it joins"
    frame.prepare_agent_launch(store.read("sessions", record["id"]))   # not refused


def test_a_session_whose_name_is_a_conversation_id_still_starts_fresh(
    store, monkeypatch
):
    """The second control: a display NAME is a label, not a destination.

    `claude --name <id>` with nothing to resume provably starts a new
    conversation, so refusing it because another session is on a conversation
    with that id would be a guess. The record that HAS a reference beside such a
    name is the deliberate exception above, and it is still refused.
    """
    registry = DriverRegistry({"claude": _NamedFresh()})
    record = _session(store, OTHER, registry.get("claude"), None)
    frame = _frame(store, monkeypatch, registry)
    assert OTHER in " ".join(record["driver"]["launch_argv"]), "the id IS in the argv"
    _session(store, "B", bundled_drivers()["claude"], OTHER)   # and it is owned

    target = frame.select_launch(record)

    assert (target.kind, target.collides_with()) == (LAUNCH_FRESH, ())
    frame.refuse_owned_conversation(record, target)      # must not raise


def test_the_queued_pane_is_told_the_whole_launch_without_changing_the_old_answer(
    store, monkeypatch, claude_store
):
    """Two variables, because two gates read them.

    An older gate reads `HIVE_IDE_LAUNCH_REFERENCE` and nothing else, so it has
    to keep meaning exactly what it meant: the conversation the launch is about,
    empty for an attach. Everything new goes in a payload that gate never looks
    at — which is what makes the protocol additive rather than a second
    mixed-version defect.
    """
    import json

    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)

    env = _queued_pane_env(frame, record, store, monkeypatch)
    assert env["HIVE_IDE_LAUNCH_REFERENCE"] == REF
    assert json.loads(env["HIVE_IDE_LAUNCH_JSON"]) == {
        "v": 1, "kind": LAUNCH_RESUME, "driver": "claude", "names": [REF],
        "session": record["id"],
    }

    # A command that names two: the OLD variable still carries only the one the
    # old gate would have asked about, and never the newly discovered id.
    _transcript(claude_store, PROMPTED)
    registry = _baked_in_registry(OTHER)
    baked = _session(store, "C", registry.get("claude"), PROMPTED)
    env = _queued_pane_env(
        _frame(store, monkeypatch, registry), baked, store, monkeypatch
    )
    assert env["HIVE_IDE_LAUNCH_REFERENCE"] == PROMPTED
    assert json.loads(env["HIVE_IDE_LAUNCH_JSON"])["names"] == [PROMPTED, OTHER]

    # An attach: empty for the old gate, and its FULL reference — which its own
    # argv abbreviates — for the new one.
    monkeypatch.setattr(
        ConversationHolders,
        "background_hosts",
        classmethod(lambda cls, ref, **kw: [{"pid": 4242, "background": True}]),
    )
    env = _queued_pane_env(frame, record, store, monkeypatch)
    assert env["HIVE_IDE_LAUNCH_REFERENCE"] == ""
    payload = json.loads(env["HIVE_IDE_LAUNCH_JSON"])
    assert (payload["kind"], payload["names"]) == (LAUNCH_ATTACH, [REF])


def test_a_queued_attach_is_legal_against_its_host_and_refused_by_anything_else(
    store, monkeypatch, claude_store
):
    """The attach the release-time check used to skip entirely.

    An attach was told to ask the gate nothing, because it joins its own
    background host on purpose and asking would have refused it against that very
    host. But an independent `claude --resume <id>` appearing during the stagger
    is the collision this guard is for, and it was released straight past it. The
    KIND travels with the launch now, so the exemption is applied rather than the
    whole question dropped.
    """
    from hive_ide import launch_gate

    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(
        ConversationHolders,
        "background_hosts",
        classmethod(lambda cls, ref, **kw: [{"pid": 4242, "background": True}]),
    )
    env = _queued_pane_env(frame, record, store, monkeypatch)
    assert env["HIVE_IDE_LAUNCH_REFERENCE"] == "", "the premise: the old gate asks nothing"
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    rows = [_holding(4242, REF, background=True), _holding(4243, REF)]
    monkeypatch.setattr(
        ConversationHolders,
        "holders",
        classmethod(lambda cls, ref, **kw: list(rows) if ref == REF else []),
    )
    monkeypatch.setattr(
        ConversationHolders, "background_tree", classmethod(lambda cls, ref, **kw: {4242, 4243})
    )

    assert launch_gate.held_conversation_reason() is None, (
        "the host it is queued to join is not a collision for an attach"
    )

    rows.append(_holding(9191, REF, orphaned=True))
    reason = launch_gate.held_conversation_reason()
    assert reason and "9191" in reason, reason
    assert "4242" not in reason, "and the exemption still covers the host and its child"


def test_the_gate_asks_the_store_about_the_pair_the_launch_froze(
    store, monkeypatch, claude_store
):
    """A sleeping session has no process, so only the STORE can report it.

    The gate asked the process table and nothing else, so a session that claimed
    the conversation during the wait — with no driver running yet — did not stop
    the release. Both halves of the ownership key are frozen, because a
    `switch-driver` during the wait would otherwise have the gate ask about a
    `(driver, reference)` pair this launch never had.
    """
    from hive_ide import launch_gate

    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(ConversationHolders, "holders", classmethod(lambda cls, ref, **kw: []))
    env = _queued_pane_env(frame, record, store, monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    # The session moved to another driver AND another conversation during the wait.
    moved = store.read("sessions", record["id"])
    moved["driver"] = bundled_drivers()["codex"].resolve(
        name="A", working_dir=str(store.workspace_key), conversation_reference=OTHER
    )
    moved["agents"] = {"resume_ids": {"codex": OTHER}}
    store.write("sessions", record["id"], moved)
    sleeping = _session(store, "B", bundled_drivers()["claude"], REF)

    reason = launch_gate.held_conversation_reason()
    assert reason and "B" in reason and REF[:8] in reason, reason

    # The reciprocal: with only the RELOADED pair owned, the frozen command is
    # released. Otherwise this passes by refusing whatever it finds.
    store.delete("sessions", sleeping["id"])
    _session(store, "C", bundled_drivers()["codex"], OTHER)
    assert launch_gate.held_conversation_reason() is None


def test_an_unreadable_store_does_not_take_the_process_check_with_it(
    store, monkeypatch, claude_store
):
    """Two guards, two failures. The gate fails open — on each check separately.

    Wrapping both in one handler would let an ownership scan that cannot read the
    state home skip the PROCESS check, which is both the older guard and the
    evidence more likely to be there.
    """
    from hive_ide import launch_gate

    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(ConversationHolders, "holders", classmethod(lambda cls, ref, **kw: []))
    env = _queued_pane_env(frame, record, store, monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    def unreadable(self, **kwargs):
        raise OSError("the state home went away")

    monkeypatch.setattr(StateStore, "find_conversation_owner", unreadable)
    monkeypatch.setattr(
        ConversationHolders,
        "holders",
        classmethod(lambda cls, ref, **kw: [_holding(5151, ref)] if ref == REF else []),
    )

    reason = launch_gate.held_conversation_reason()
    assert reason and "5151" in reason, reason


def test_a_frame_that_speaks_only_the_scalar_protocol_keeps_its_holder_check(
    store, monkeypatch, claude_store
):
    """Old writer, new reader — the pairing a pinned package source produces.

    One reference and no payload: the holder check runs exactly as it always has.
    Ownership deliberately does NOT, and that is a stated limit rather than an
    oversight: the owner lookup is keyed on `(driver, reference)` and only the
    reference is frozen here, so asking would mean taking the driver from a record
    that may have moved on — the exact staleness this protocol exists to end.
    """
    from hive_ide import launch_gate

    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", str(store.workspace_key))
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_LAUNCH_REFERENCE", REF)
    monkeypatch.delenv("HIVE_IDE_LAUNCH_JSON", raising=False)
    holding = [_holding(6161, REF)]
    monkeypatch.setattr(
        ConversationHolders,
        "holders",
        classmethod(lambda cls, ref, **kw: list(holding) if ref == REF else []),
    )
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))

    reason = launch_gate.held_conversation_reason()
    assert reason and "6161" in reason, reason

    holding.clear()
    _session(store, "B", bundled_drivers()["claude"], REF)   # owned, no process
    assert launch_gate.held_conversation_reason() is None, (
        "the scalar pairing cannot ask about ownership, and does not pretend to"
    )


def test_a_payload_this_gate_cannot_read_falls_back_to_the_one_it_can(
    store, monkeypatch, claude_store
):
    """Malformed, from a version this gate does not know, or missing a half.

    Each resolves to the scalar reading, exactly as if the frame had never set
    it. The gate stands between the user and their agent: an unreadable payload
    is a reason to check less, never a reason to lose a launch — and never a
    reason to skip the check the other variable still supports.
    """
    from hive_ide import launch_gate

    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", str(store.workspace_key))
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_LAUNCH_REFERENCE", REF)
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(
        ConversationHolders,
        "holders",
        classmethod(lambda cls, ref, **kw: [_holding(7171, ref)] if ref == REF else []),
    )

    # Each payload differs from a VALID one in exactly one way, so each case is
    # rejected for the reason it is about. Varying two things at once is how a
    # test like this stops observing: every case then fails the first check it
    # reaches, and the later ones are never exercised at all.
    import json

    whole = {
        "v": 1,
        "kind": LAUNCH_RESUME,
        "driver": "claude",
        "names": [REF],
        "session": record["id"],
    }
    for note, payload in (
        ("not json at all", "{not json"),
        ("not an object", "[]"),
        ("a version this gate does not know", json.dumps({**whole, "v": 2})),
        ("no kind to apply", json.dumps({**whole, "kind": ""})),
        ("nothing in it to ask about", json.dumps({**whole, "names": []})),
        ("a name that is not a string", json.dumps({**whole, "names": [None]})),
        ("frozen for another pane", json.dumps({**whole, "session": "not-this-pane"})),
        ("disagreeing with the scalar", json.dumps({**whole, "names": [OTHER]})),
    ):
        monkeypatch.setenv("HIVE_IDE_LAUNCH_JSON", payload)
        reason = launch_gate.held_conversation_reason()
        assert reason and "7171" in reason, (note, reason)
        assert REF[:8] in reason, (note, reason)

    # The control: the SAME payload, whole, is read — otherwise every case above
    # passes because nothing is ever read.
    monkeypatch.setenv("HIVE_IDE_LAUNCH_JSON", json.dumps(whole))
    monkeypatch.setenv("HIVE_IDE_LAUNCH_REFERENCE", "")
    reason = launch_gate.held_conversation_reason()
    assert reason and "7171" in reason, (
        "with an empty scalar, only the payload can produce this refusal"
    )


def test_a_reference_that_is_not_uuid_shaped_round_trips_to_the_gate(
    store, monkeypatch
):
    """Why the payload is JSON and not a separated list.

    A conversation reference is whatever the driver calls one — Codex resumes by
    session name — so it is neither guaranteed UUID-shaped nor guaranteed free of
    spaces. A space-separated list would hand the gate two references that do not
    exist and lose the one that does.
    """
    import json

    from hive_ide import launch_gate

    named = "project chat"
    registry = DriverRegistry()
    registry.add_declarative(
        "codex",
        {
            "command": ["codex"],
            "resume_argv": ["codex", "resume"],
            "resume_strategy": "conversation_id",
            "capabilities": ["launch", "resume"],
        },
    )
    record = _session(store, "A", registry.get("codex"), named)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(ConversationHolders, "holders", classmethod(lambda cls, ref, **kw: []))

    env = _queued_pane_env(frame, record, store, monkeypatch)
    assert json.loads(env["HIVE_IDE_LAUNCH_JSON"])["names"] == [named]
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # Asked of the STORE, not of the process table: `ConversationHolders._selects`
    # needs the reference to be one whitespace-delimited token of a `ps` command,
    # which a reference containing a space can never be — so faking `holders`
    # here would assert a refusal the real matcher cannot make. Ownership
    # compares the whole string and handles it exactly.
    rival = _session(store, "B", registry.get("codex"), named)
    # The claim written directly: `create_session` only claims a conversation it
    # has the authority to speak for, and a driver configured in this test has
    # no verifiable one. What is under test here is the protocol carrying a
    # reference a separated list would split, not how a claim comes to exist.
    rival["agents"] = {"resume_ids": {"codex": named}}
    store.write("sessions", rival["id"], rival)

    reason = launch_gate.held_conversation_reason()
    assert reason and "B" in reason, reason
    assert named in reason or named[:8] in reason, reason


# --- what the technical review of this change set found ---


def test_a_command_that_resumes_while_declaring_nothing_is_still_asked_about(
    store, monkeypatch
):
    """`command = ["claude", "--resume", B]` with `resume_strategy` left at none.

    The stored reference is A and the rendered argv does not carry it, so
    nothing corroborates a resume and the renderer answers FRESH — correctly,
    because this command does not resume A. It resumes B, and scoping the id
    scan to an unestablished destination left B with no candidate at all: the
    guards asked about nothing and the launch went ahead on someone else's
    conversation.
    """
    registry = DriverRegistry()
    registry.add_declarative(
        "claude",
        {"command": ["claude", "--resume", OTHER], "capabilities": ["launch"]},
    )
    record = _session(store, "A", registry.get("claude"), REF)
    frame = _frame(store, monkeypatch, registry)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))

    target = frame.select_launch(record)
    assert target.kind == LAUNCH_FRESH, "it genuinely does not resume the stored one"
    assert target.collides_with() == (OTHER,), "but it does name the one it resumes"

    _session(store, "B", bundled_drivers()["claude"], OTHER)
    with pytest.raises(HeldConversationError):
        frame.refuse_owned_conversation(record, target)


def test_a_session_named_after_another_conversation_still_resumes_its_own(
    store, monkeypatch, claude_store
):
    """`claude --resume A --name <B>` resumes A. B is this session's own label.

    The display name puts a second conversation id in the argv, which is why the
    renderer answers UNKNOWN for it — and scanning that argv for candidates then
    refused an ordinary resume because somebody else was on the conversation
    this session is merely NAMED after. The name is generated here, so excluding
    it needs no knowledge of anybody's CLI.
    """
    _transcript(claude_store, REF)
    record = _session(store, OTHER, bundled_drivers()["claude"], REF)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    assert record["driver"]["launch_argv"][-2:] == ["--name", OTHER], "the premise"
    _session(store, "B", bundled_drivers()["claude"], OTHER)   # and B is owned

    target = frame.select_launch(record)

    assert target.collides_with() == (REF,), "what it joins, never what it is called"
    frame.prepare_agent_launch(record)          # must not raise


def test_a_payload_inherited_from_another_launch_does_not_answer_for_this_one(
    store, monkeypatch, claude_store
):
    """The gate `exec`s the driver with its own environment still set.

    So a tmux server started from an agent pane hands this payload to panes it
    spawns later, and a pane built by an older frame — which sets only the
    scalar — would prefer that inherited payload over the answer its own frame
    gave it, asking about a conversation this launch never named. Two things
    make a payload this pane's own: the session it was frozen for, and agreement
    with the scalar beside it.
    """
    import json

    from hive_ide import launch_gate

    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    monkeypatch.setattr(Frame, "role_panes", lambda self, sid: {})
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", str(store.workspace_key))
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(
        ConversationHolders,
        "holders",
        classmethod(lambda cls, ref, **kw: [_holding(3131, ref)] if ref == OTHER else []),
    )

    # An older frame queued this pane for OTHER. The payload left in the
    # environment names REF — the same session, a different launch.
    monkeypatch.setenv("HIVE_IDE_LAUNCH_REFERENCE", OTHER)
    monkeypatch.setenv(
        "HIVE_IDE_LAUNCH_JSON",
        json.dumps({
            "v": 1, "kind": LAUNCH_RESUME, "driver": "claude",
            "names": [REF], "session": record["id"],
        }),
    )

    reason = launch_gate.held_conversation_reason()
    assert reason and "3131" in reason, reason

    # And a payload frozen for a DIFFERENT session answers for nothing at all.
    monkeypatch.setenv("HIVE_IDE_LAUNCH_REFERENCE", "")
    monkeypatch.setenv(
        "HIVE_IDE_LAUNCH_JSON",
        json.dumps({
            "v": 1, "kind": LAUNCH_RESUME, "driver": "claude",
            "names": [OTHER], "session": "a-pane-this-is-not",
        }),
    )
    assert launch_gate.held_conversation_reason() is None, (
        "its own frame said this launch joins nothing, and that is the answer"
    )


def test_a_record_with_no_driver_keeps_the_check_that_needs_no_driver(
    store, monkeypatch, claude_store
):
    """Ownership is keyed on a driver. The process table is not.

    Rejecting a payload whose driver is empty threw the frozen names away with
    it — and the scalar for such a record is empty too, because there is no
    destination to put in it — so a launch with a live driver already on the
    conversation its command names was released.
    """
    _transcript(claude_store, REF)
    record = _session(store, "A", bundled_drivers()["claude"], REF)
    broken = store.read("sessions", record["id"])
    broken["driver"] = {
        "launch_argv": ["claude", "--resume", OTHER],
        "capabilities": ["launch"],
    }
    store.write("sessions", record["id"], broken)
    frame = _frame(store, monkeypatch)
    monkeypatch.setattr(ConversationHolders, "snapshot", classmethod(lambda cls: []))
    monkeypatch.setattr(ConversationHolders, "holders", classmethod(lambda cls, ref, **kw: []))

    env = _queued_pane_env(frame, store.read("sessions", record["id"]), store, monkeypatch)
    assert env["HIVE_IDE_LAUNCH_REFERENCE"] == "", (
        "the premise: there is no destination for the older variable to carry"
    )
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    from hive_ide import launch_gate

    monkeypatch.setattr(
        ConversationHolders,
        "holders",
        classmethod(lambda cls, ref, **kw: [_holding(2121, ref)] if ref == OTHER else []),
    )

    reason = launch_gate.held_conversation_reason()
    assert reason and "2121" in reason, reason
