"""Plain argparse command surface."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from importlib.resources import files
from pathlib import Path
from typing import Any

from . import PROTOCOL_VERSION, SCHEMA_VERSION, __version__
from .adoption import AdoptableConversation, ConversationAdopter
from .agents import AgentResumeState
from .holders import ConversationHolders
from .launch_gate import PROCESS_MARKER as LAUNCH_GATE_MARKER
from .config import durable_socket_tmpdir, configured_registry, load_config, normalized_snapshot
from .conversation import ConversationGuard
from .drivers import (
    LAUNCH_FRESH,
    LAUNCH_RESUME,
    ConversationState,
    rendered_destination,
)
from .errors import CommandOutcome, HiveIdeError, UsageError
from . import terminal
from .environments import EnvironmentManager
from .frame import Frame
from .handoff import HandoffPackage
from .hooks import HookInstaller
from .monitor import monitor_state
from .pane_lease import LeaseError, LeaseStore, PaneLeases
from .paths import config_path, state_home, workspace_key
from .repair import SessionRepair
from .relayout import IdeRelayout
from .source import inspect_interpreter, resolve_source
from .socket_gc import OrphanSweeper, SocketReaper
from .store import StateStore, utc_now
from .clients import IdeClients
from .workspace_map import WorkspaceMap


WORKSPACE_MUTATIONS = frozenset(
    {
        "activate",
        "archive",
        "adopt",
        "plan",
        "attach-conversation",
        "clear-error",
        "create",
        "driver-rename",
        "force-rebuild",
        "label",
        "open",
        "plan-set",
        "purge",
        "repair",
        "relayout",
        "rename",
        "resume",
        "snapshot",
        "source-set",
        "sleep",
        "status-event",
        "switch-driver",
        "wake",
        "working-dir-set",
    }
)

QUIET_SUCCESS_COMMANDS = frozenset(
    {
        "chat",
        "driver-rename",
        "plan",
        "plan-popup",
        "scratchpad",
    }
)


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True)


def _context(args: argparse.Namespace) -> tuple[StateStore, dict[str, Any]]:
    key = workspace_key(
        args.workspace_key or os.environ.get("HIVE_IDE_WORKSPACE_KEY")
    )
    store = StateStore(state_home(args.state_home), key)
    config = load_config(config_path(args.config))
    return store, config


def _config_file(args: argparse.Namespace) -> Path:
    """The config path THIS command resolved, for the frames it builds.

    `--config` is visible only to the command that was given it, and a frame
    reconciling a launch resolves the config for itself. Handing it over
    explicitly keeps one command on one set of drivers; publishing it through
    the environment would have done the same for child processes, but it also
    outlives the call and pins every later resolution in the process.
    """
    return config_path(getattr(args, "config", None))


def _refresh_workspace_sources(store: StateStore) -> None:
    store.refresh_stable_sources(collections=("sessions", "archive"))


def _socket_tmpdir(store: StateStore, socket: str) -> str | None:
    """The socket directory this frame should use, carried across rewrites.

    The snapshot is rewritten on every `open`, so the previous value has to be
    read back and handed to the chooser — otherwise a frame's address would be
    re-decided while its server is running.
    """
    previous = (store.read_path(store.config_snapshot_path()) or {}).get("tmux") or {}
    return durable_socket_tmpdir(
        state_home=store.home,
        socket=socket,
        previous=previous.get("socket_tmpdir") or None,
        listening=SocketReaper.is_listening,
    )


def cmd_create(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    if args.adopt and args.prompt is not None:
        raise UsageError(
            "--prompt starts a NEW conversation; it cannot be given to an adopted one."
        )
    if args.adopt:
        adopted = _adopt_conversations(
            store,
            config,
            driver_id=args.driver or "claude",
            working_dir=args.working_dir,
            plan=args.plan,
            source=args.source,
            name=args.name,
            reference=args.reference,
            limit=1,
            dry_run=False,
        )
        if not adopted["created"]:
            raise UsageError(
                f"No new {args.driver or 'claude'} sessions were found to adopt "
                "for this workspace."
            )
        return adopted["created"][0]
    return _create_session(
        store,
        config,
        name=args.name,
        driver_id=args.driver,
        working_dir=args.working_dir,
        plan=args.plan,
        source=args.source,
        launch_prompt=args.prompt,
    )


def _default_session_name(working_dir: str) -> str:
    path = Path(working_dir).expanduser().resolve()
    return path.name or "workspace"


def _default_driver_id(config: dict[str, Any]) -> str:
    configured = config.get("default_driver")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    return "term"


def _create_session(
    store: StateStore,
    config: dict[str, Any],
    *,
    name: str | None,
    driver_id: str | None,
    working_dir: str | None,
    plan: str | None,
    source: str | None,
    launch_prompt: str | None = None,
) -> dict[str, Any]:
    registry = configured_registry(config)
    selected_driver = driver_id or _default_driver_id(config)
    if launch_prompt is not None:
        problem = Frame.launch_prompt_problem(launch_prompt, selected_driver)
        if problem:
            raise UsageError(f"--prompt is not usable: {problem}.")
    driver = registry.get(selected_driver)
    availability = driver.detect()
    if not availability.available and selected_driver != "term":
        raise UsageError(
            f"Driver {selected_driver!r} is unavailable: {availability.detail}."
        )
    working_dir = workspace_key(working_dir or store.workspace_key)
    session_name = " ".join((name or _default_session_name(working_dir)).split())
    resolved = driver.resolve(
        name=session_name, working_dir=working_dir, conversation_reference=None
    )
    return store.create_session(
        name=session_name,
        working_dir=working_dir,
        source=resolve_source(
            source or config.get("default_source") or "stable",
            config,
            default_interpreter=sys.executable,
        ),
        driver=resolved,
        plan={"path": plan, "active_task": None},
        launch_prompt=launch_prompt,
    )


def _unique_session_name(store: StateStore, label: str) -> str:
    clean = " ".join(label.split()) or "SESSION"
    if store.find_by_name(clean) is None:
        return clean
    suffix = 2
    while store.find_by_name(f"{clean} {suffix}") is not None:
        suffix += 1
    return f"{clean} {suffix}"


def _create_adopted_session(
    store: StateStore,
    config: dict[str, Any],
    conversation: AdoptableConversation,
    *,
    plan: str | None,
    source: str | None,
    name: str | None,
) -> dict[str, Any]:
    registry = configured_registry(config)
    driver = registry.get(conversation.driver_id)
    session_name = _unique_session_name(
        store, " ".join((name or conversation.label).split())
    )
    resolved = driver.resolve(
        name=session_name,
        working_dir=conversation.working_dir,
        conversation_reference=conversation.reference,
    )
    # THIS rendering, the one about to be stored, has to be the one that lands on
    # the conversation being adopted. Checked here rather than from the driver's
    # declaration: a wrapper whose resume command already names a conversation of
    # its own, or one that cannot resume at all, would otherwise mint a session
    # claiming a conversation it can never open — and that claim then refuses
    # every other session the conversation as well.
    kind, destination = rendered_destination(resolved)
    if (kind, destination) != (LAUNCH_RESUME, conversation.reference):
        raise UsageError(
            f"Driver {conversation.driver_id!r} cannot resume conversation "
            f"{conversation.reference!r}: the command it renders would "
            + (
                "start a new conversation instead"
                if kind == LAUNCH_FRESH
                else "land somewhere this installation cannot establish"
            )
            + ". Nothing was created."
        )
    record = store.create_session(
        name=session_name,
        working_dir=conversation.working_dir,
        source=resolve_source(
            source or config.get("default_source") or "stable",
            config,
            default_interpreter=sys.executable,
        ),
        driver=resolved,
        plan={"path": plan, "active_task": None},
        host={
            "adopted": {
                "driver": conversation.driver_id,
                "source": conversation.source_path,
                "updated_at": conversation.updated_at,
            }
        },
    )
    return record


def _adopt_conversations(
    store: StateStore,
    config: dict[str, Any],
    *,
    driver_id: str,
    working_dir: str | None,
    plan: str | None,
    source: str | None,
    name: str | None = None,
    reference: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    selected_working_dir = workspace_key(working_dir or store.workspace_key)
    if not dry_run and reference is None and limit is None:
        raise UsageError(
            "Adopting sessions requires --reference=<conversation-id> or "
            "--limit=<count>. Use --dry-run to list adoptable conversations first."
        )
    adopter = ConversationAdopter(store, config)
    existing = adopter.existing_references(driver_id=driver_id)
    available = [
        conversation
        for conversation in adopter.available(
            driver_id=driver_id, working_dir=selected_working_dir
        )
        if conversation.reference not in existing
    ]
    if reference is not None:
        available = [
            conversation
            for conversation in available
            if conversation.reference == reference
        ]
    if limit is not None:
        available = available[:limit]
    created = []
    for conversation in available:
        if dry_run:
            created.append(
                {
                    "driver": conversation.driver_id,
                    "reference": conversation.reference,
                    "name": " ".join((name or conversation.label).split()),
                    "label": conversation.label,
                    "working_dir": conversation.working_dir,
                    "updated_at": conversation.updated_at,
                    "title": conversation.title,
                    "preview": conversation.preview,
                }
            )
        else:
            created.append(
                _create_adopted_session(
                    store,
                    config,
                    conversation,
                    plan=plan,
                    source=source,
                    name=name,
                )
            )
    return {
        "driver": driver_id,
        "working_dir": str(Path(selected_working_dir).expanduser().resolve()),
        "created": created,
        "skipped_existing": len(existing),
        "dry_run": dry_run,
    }


def cmd_adopt(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    return _adopt_conversations(
        store,
        config,
        driver_id=args.driver,
        working_dir=args.working_dir,
        plan=args.plan,
        source=args.source,
        name=None,
        reference=args.reference,
        limit=args.limit,
        dry_run=args.dry_run,
    )


def cmd_list(args: argparse.Namespace) -> list[dict[str, Any]]:
    store, _ = _context(args)
    _refresh_workspace_sources(store)
    return store.list("archive" if args.archived else "sessions")


def cmd_show(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    _refresh_workspace_sources(store)
    record = store.find_session(args.session_id, archived=args.archived)
    if record is None:
        raise UsageError(f"No session with id {args.session_id}.")
    return record


def cmd_archive(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    active = store.find_session(args.session_id)
    archived = store.find_session(args.session_id, archived=True)
    if active is None and archived is None:
        raise UsageError(f"No session with id {args.session_id}.")
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    window_existed = args.session_id in frame.windows()
    closed_window = False
    if window_existed:
        closed_window = frame.close(args.session_id)
        if not closed_window:
            raise HiveIdeError(
                f"Could not close live tmux window for session {args.session_id}; "
                "archive refused so the agent is not hidden while still consuming memory."
            )
    record = store.archive_session(args.session_id) if active is not None else archived
    return {
        **record,
        "archive": {
            "window_existed": window_existed,
            "closed_window": closed_window,
            "memory_released": closed_window,
        },
    }


def _refuse_restore_onto_a_claimed_conversation(
    store: StateStore, session_id: str
) -> None:
    """Restoring must not create an ambiguity nothing can resolve.

    An archived wrapper keeps its claims, which is deliberate — archiving is not
    releasing, and the conversation is still that session's when it comes back.
    But while it was away another session may legitimately have attached the
    conversation, and then the restore writes a second populated claim on it.

    Nothing downstream can settle that. Both records are serialized by one lock,
    so neither is evidence of order, and the repair sweep then deletes whichever
    session it is run on. So it is refused at the one moment where the user still
    has both halves in view, with the conversation and the holder named.

    A read-only check on a command that has not written anything yet, so the
    whole-state-home scan is the right one: a live owner in any workspace is a
    conflict, exactly as it is for an attach.
    """
    record = store.read("archive", session_id)
    if record is None:
        return
    agents = (record.get("agents") or {}).get("resume_ids")
    claims = {
        driver_id: reference
        for driver_id, reference in (agents or {}).items()
        if isinstance(driver_id, str) and isinstance(reference, str)
    }
    # A record with no `agents` block at all owns the conversation its LAUNCH
    # names — the one exception `_owns_conversation` keeps, so an archive from
    # before per-driver references has a claim this must check too. Reading
    # `resume_ids` alone made zero lookups for exactly those records, which is
    # the shape most likely to have been archived long enough for someone else
    # to take its conversation.
    own_driver = (record.get("driver") or {}).get("id")
    if not claims and isinstance(own_driver, str) and own_driver:
        legacy = AgentResumeState.session_reference(record, own_driver)
        if legacy:
            claims[own_driver] = legacy
    for driver_id, reference in claims.items():
        owner = store.find_conversation_owner(
            driver_id=driver_id,
            reference=reference,
            exclude_session_id=session_id,
        )
        if owner is not None:
            raise UsageError(
                f"Session {record.get('name')!r} still claims {driver_id} "
                f"conversation {reference!r}, which session "
                f"{owner.get('name')!r} is now on. Restoring would leave two "
                "sessions claiming it and nothing able to say which is right. "
                f"Detach it from {owner.get('name')!r} first, or leave this "
                "session archived."
            )


def cmd_resume(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    _refresh_workspace_sources(store)
    _refuse_restore_onto_a_claimed_conversation(store, args.session_id)
    record = store.resume_session(args.session_id)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    frame.ensure(record)
    frame.bind_keys()
    frame.select_session(record["id"])
    return record


def cmd_sleep(args: argparse.Namespace) -> dict[str, Any]:
    session_id = args.session_id or os.environ.get("HIVE_IDE_SESSION_ID")
    if not session_id:
        raise UsageError("No current session id is available.")
    store, _ = _context(args)
    record = _session(store, session_id, None)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    result = frame.sleep_agent(record)
    now = utc_now()
    record = store.find_session(record["id"]) or record
    record["sleep"] = {
        "state": "sleeping",
        "slept_at": now,
    }
    record["last_active"] = now
    store.write("sessions", record["id"], record)
    _write_sleeping_status(store, record, now)
    return {**record, "sleep": {**record["sleep"], **result}}


def _write_sleeping_status(store: StateStore, record: dict[str, Any], now: str) -> None:
    """The status row the sidebar renders as the sleeping mark."""
    store.write(
        "status",
        record["id"],
        {
            "session_id": record["id"],
            "driver": (record.get("driver") or {}).get("id"),
            # What the sleeping agent is ON. A status row is a report about the
            # session, so it answers the session's question, not the argv's.
            "conversation_reference": AgentResumeState.session_reference(record),
            "state": "sleeping",
            "observed_at": now,
        },
    )


def _wake_outcome(reason: str, exit_code: int, detail: str | None = None) -> CommandOutcome:
    payload: dict[str, Any] = {"ok": False, "woke": False, "reason": reason}
    if detail:
        payload["detail"] = detail
    return CommandOutcome(payload, exit_code)


def cmd_wake(args: argparse.Namespace) -> dict[str, Any]:
    try:
        return _wake(args)
    except CommandOutcome:
        raise
    except (HiveIdeError, OSError) as exc:
        # Every failure is a parsed result, never a bare stderr line.
        raise _wake_outcome("failed", 1, str(exc)) from exc


def _wake(args: argparse.Namespace) -> dict[str, Any]:
    """Wake a SLEEPING session: resume its conversation with a one-shot prompt.

    Sleeping is the session's own `sleep.state == "sleeping"` (set by `sleep`,
    cleared by `chat`), the state the sidebar marks with the sleeping glyph. The
    prompt is stored as the session's launch prompt and passed as the driver's
    last argv by the ordinary launch path — never typed — then consumed. Refusals
    exit 2 and change nothing; a failed launch exits 1 and restores the sleep.
    """
    store, _ = _context(args)
    try:
        record = store.find_session(args.session_id)
    except HiveIdeError:
        record = None
    if record is None:
        raise _wake_outcome("unknown_session", 2)
    if not Frame._is_sleeping(record):
        raise _wake_outcome("not_sleeping", 2)
    driver = record.get("driver") or {}
    driver_id = driver.get("id")
    if driver_id not in Frame.PROMPT_DRIVERS:
        raise _wake_outcome("driver_unsupported", 2)
    problem = Frame.launch_prompt_problem(args.prompt, driver_id)
    if problem:
        raise _wake_outcome("bad_prompt", 2, problem)
    frame = Frame(
        store,
        socket=_socket(store, args.tmux_socket),
        config_file=_config_file(args),
    )
    # Reconcile FIRST, then read what the session CLAIMS. The launch path
    # reconciles anyway, and since a gone reference can now fall back to an
    # older one rather than only being dropped, the reference checked here and
    # the one launched could otherwise differ — and a fallback that resolves to
    # an `attach` would silently drop this prompt while `wake` reported success.
    #
    # The reconcile is run on its own rather than through `prepare_agent_launch`,
    # which also refuses an owned or held conversation. Those refusals belong
    # after the claim is known: with a stale argv naming a conversation someone
    # else is now on, the launch path raised first and `wake` reported `failed`
    # for a session that simply has no conversation to be woken on.
    try:
        ConversationGuard(store, registry=frame.driver_registry()).check(
            record, working_dir=frame.safe_working_dir(record), apply=True
        )
    except (HiveIdeError, OSError):
        # The launch path reconciles again; a reconcile that could not run is
        # not a refusal, and the checks below still have to happen.
        pass
    record = store.find_session(record["id"]) or record
    driver = record.get("driver") or {}
    driver_id = driver.get("id") or driver_id
    # What the session is ON, never what its command still says. A leftover
    # reference in an EMPTY modern slot is a conversation this session released,
    # and promising it delivered the prompt into a chat the session had given up
    # — taking the conversation back from whichever session had since attached
    # it, on the strength of an argv. `session_reference` keeps the one case
    # where the launch does speak: a record with no `agents` block at all.
    promised = AgentResumeState.session_reference(record, driver_id)
    if not promised:
        # Nothing claimed: a launch here would start a NEW conversation.
        raise _wake_outcome("no_conversation", 1)
    handoff = record.get("handoff")
    if isinstance(handoff, dict) and handoff.get("target_driver_prompt"):
        # A pending handoff prompt wins the launch argv, so ours would be dropped.
        raise _wake_outcome("handoff_pending", 1)
    if Frame._attach_argv(driver):
        # A backgrounded conversation is attached, and an attach carries no prompt.
        raise _wake_outcome("conversation_backgrounded", 1)

    # The conversation this wake PROMISES. The launch path reconciles the record
    # once more, so a transcript deleted in between would have it start a fresh
    # conversation and deliver this prompt there while the command reported
    # success. Carried down to the launch rather than re-checked here, because
    # only the launch can refuse after the last reconcile; a mismatch comes back
    # as a failed launch, which puts the session back to sleep with its prompt
    # unspent.
    slept = record.get("sleep")
    queued = record.get("launch_prompt")
    record["launch_prompt"] = args.prompt
    store.write("sessions", record["id"], record)
    # Out of the sleeping state BEFORE the launch: a sleeping record builds the
    # sleeping shell and launches no driver, so the prompt would never arrive.
    frame.clear_sleep(record)
    record = store.find_session(record["id"]) or record
    try:
        frame.wake_agent(record, expect_reference=promised)
    except (HiveIdeError, OSError) as exc:
        current = store.find_session(record["id"])
        if current is not None:
            # Put back whatever was there, which is usually nothing. The owner
            # and holder checks moved behind the claim read, so a refusal can
            # now happen AFTER this wake staged its prompt over one that was
            # already waiting — and popping unconditionally spent an
            # undelivered instruction on a launch that never ran.
            if isinstance(queued, str) and queued:
                current["launch_prompt"] = queued
            else:
                current.pop("launch_prompt", None)
            current["sleep"] = slept
            store.write("sessions", current["id"], current)
            _write_sleeping_status(store, current, utc_now())
        raise _wake_outcome("launch_failed", 1, str(exc)) from exc
    return {"ok": True, "woke": True, "session": record["id"]}


def cmd_rename(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    if existing := store.find_by_name(" ".join(args.name.split())):
        if existing["id"] != args.session_id:
            raise UsageError(f"Session {args.name!r} already exists in this workspace.")
    record = store.find_session(args.session_id)
    if record is None:
        raise UsageError(f"No session with id {args.session_id}.")
    record["name"] = " ".join(args.name.split())
    record["last_active"] = utc_now()
    SessionRepair(
        store,
        Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args)),
        registry=configured_registry(config),
    ).refresh_driver(record, [], apply=False)
    store.write("sessions", args.session_id, record)
    Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args)).rename(
        args.session_id, record["name"]
    )
    return record


def cmd_current(args: argparse.Namespace) -> dict[str, Any]:
    session_id = args.session_id or os.environ.get("HIVE_IDE_SESSION_ID")
    if not session_id:
        raise UsageError("No current session id is available.")
    store, _ = _context(args)
    _refresh_workspace_sources(store)
    record = store.find_session(session_id)
    if record is None:
        raise UsageError(f"No session with id {session_id}.")
    return record


def _current_record(args: argparse.Namespace) -> tuple[StateStore, dict[str, Any]]:
    session_id = args.session_id or os.environ.get("HIVE_IDE_SESSION_ID")
    if not session_id:
        raise UsageError("No current session id is available.")
    store, _ = _context(args)
    _refresh_workspace_sources(store)
    return store, _session(store, session_id, None)


def cmd_pane_lease(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    record = _session(store, args.session_id, None)
    argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    return PaneLeases(Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))).acquire(
        record,
        role=args.role,
        title=args.title,
        argv=argv,
        cwd=args.cwd,
        owner_label=args.owner_label,
    )


def cmd_pane_release(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    return PaneLeases(Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))).release(
        args.lease, args.token
    )


def cmd_pane_status(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    leases = LeaseStore(store)
    with store.mutation_lock():
        return {
            "leases": [
                {**leases.summary(item), "alive": leases.alive(item)}
                for item in leases.list(args.session_id)
            ]
        }


def cmd_pane_focus(args: argparse.Namespace) -> dict[str, Any]:
    store, record = _current_record(args)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    lease = LeaseStore(store).live(record["id"])
    pane = (frame.role_panes(record["id"]) or {}).get(lease["role"]) if lease else None
    if pane:
        # `bool(pane)` answered "there is a pane to focus", not "the pane was
        # focused", and the two part company exactly when the pane closed
        # between the listing and here. Same helper as `current_chat`.
        focused = frame.focus_pane(pane)
    else:
        frame.tmux(["display-message", "No leased pane in this session."])
        focused = False
    return {"session_id": record["id"], "focused": focused, "pane_id": pane}


def cmd_current_plan(args: argparse.Namespace) -> dict[str, Any]:
    store, record = _current_record(args)
    _, config = _context(args)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    force = getattr(args, "force", False)
    editor = not getattr(args, "no_editor", False)
    if args.focus and LeaseStore(store).live(record["id"]) and not force:
        return frame.current_plan(record, focus=True, editor=editor)
    PaneLeases(frame).check(record["id"], force=force)
    repair = SessionRepair(
        store, frame, registry=configured_registry(config)
    ).repair(record)
    if not repair["ok"]:
        raise UsageError(
            "; ".join(repair["errors"]) or "The current session needs repair."
        )
    record = store.find_session(record["id"]) or record
    return frame.current_plan(record, focus=args.focus, force=force, editor=editor)


def cmd_scratchpad(args: argparse.Namespace) -> dict[str, Any]:
    store, record = _current_record(args)
    if not (record.get("plan") or {}).get("path"):
        return {"ok": False, "reason": "no_plan", "session_id": record["id"]}
    return Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args)).scratchpad(record)


def cmd_plan_popup(args: argparse.Namespace) -> dict[str, Any]:
    store, record = _current_record(args)
    if not (record.get("plan") or {}).get("path"):
        return {"ok": False, "reason": "no_plan", "session_id": record["id"]}
    return Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args)).plan_popup(
        record, mode=args.mode
    )


def cmd_current_chat(args: argparse.Namespace) -> dict[str, Any]:
    store, record = _current_record(args)
    _, config = _context(args)
    if args.focus_only:
        # Everything below serves a LAUNCH: it refuses when the driver’s
        # executable is missing from THIS caller’s PATH, and it canonicalizes
        # the stored launch argv under the mutation lock. Focusing a pane needs
        # no executable and writes nothing, so a focus-only request does neither.
        #
        # Found by Codex reviewing the first version, which passed the flag down
        # but left these ahead of it: from the options modal’s popup, "focus the
        # agent pane" failed whenever the driver was not on the popup’s PATH, and
        # a request that only wanted to read the record rewrote it.
        return Frame(
            store,
            socket=_socket(store, args.tmux_socket),
            config_file=_config_file(args),
        ).current_chat(record, launch=False)
    driver_record = record.get("driver") or {}
    driver_id = driver_record.get("id")
    if not driver_id:
        raise UsageError("The session has no driver to resume.")
    driver = configured_registry(config).get(driver_id)
    availability = driver.detect()
    if not availability.available and driver_id != "term":
        raise UsageError(f"Driver {driver_id!r} is unavailable: {availability.detail}.")
    # The LAUNCH's own reference, never the session's.
    #
    # This is a launch renderer, not a reader of session state: it canonicalizes
    # a stale `launch_argv` through the driver definition, which is how a flag
    # that is not the driver's gets dropped and a private one restored. With the
    # same reference in and out, that is all it does.
    #
    # Rendering the SESSION's reference here instead injected one nothing had
    # validated. A Codex session that resumes BY NAME has no reference at all,
    # so it skips this entirely — but reading `resume_ids` gave it a uuid, this
    # wrote the uuid over the name, the guard then rejected the uuid, and a bare
    # `codex` with no session is what started. Moving a launch to the
    # conversation the session is on is `ConversationGuard`'s decision, taken in
    # `prepare_agent_launch` at launch time, where it can first establish that
    # the launch is one this package can reproduce.
    reference = AgentResumeState.reference_from_driver(driver_record)
    # Unconditionally, not only when there is a reference to re-render. Driver
    # detection above can take a while, and a session archived during it was
    # still handed to the launch — which rebuilds what the user just put away.
    # A session with no conversation gets archived exactly like one with.
    with store.mutation_lock():
        # Re-read INSIDE the lock. The record was read before it, and writing
        # that snapshot back put the session on whatever it named at read time —
        # undoing a hook event that landed in between.
        fresh = store.read("sessions", record["id"])
        if not fresh:
            raise UsageError("The session is no longer available.")
        # The fresh record is what launches, whether or not it still matches.
        # Detecting that it had changed and then handing the STALE one to the
        # launch was the worse half of the race it was meant to close: a
        # conversation attached, or a driver switched, while `chat` waited, and
        # `chat` went on to start the command from before.
        record = fresh
        fresh_driver = fresh.get("driver") or {}
        if (
            reference
            and fresh_driver.get("id") == driver_id
            and AgentResumeState.reference_from_driver(fresh_driver) == reference
        ):
            canonical = driver.resolve(
                name=fresh.get("name") or record["name"],
                working_dir=fresh.get("working_dir") or record["working_dir"],
                conversation_reference=reference,
            )
            # Only if it is the same EXECUTABLE. Re-rendering another program's
            # command is not canonicalizing, it is substitution — a wrapper
            # reaching `chat` without its config had `/custom/claude` replaced by
            # the bundled `claude`, and the next reconcile then found a launch we
            # do render and let the bundled probe delete the live conversation
            # behind it.
            #
            # The executable only, not the whole shape `refresh_driver` compares:
            # dropping a flag this driver does not render is the documented job
            # of this path, and a drifted flag is the same string as a wrapper's
            # house flag. A wrapper sharing an executable with the driver it
            # wraps therefore still loses its flags here — a pre-existing,
            # deliberate bound. What is closed is the substitution of a different
            # program, which no canonicalization can want.
            if (
                list(fresh_driver.get("launch_argv") or [])[:1]
                == list(canonical.get("launch_argv") or [])[:1]
            ):
                fresh["driver"] = canonical
                store.write("sessions", record["id"], fresh)
    return Frame(
        store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args)
    ).current_chat(record, launch=True)


def cmd_driver_rename(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    record = _session(store, args.session_id, None)
    return Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args)).driver_rename(
        record, name=args.name, force=args.force
    )


def cmd_label(args: argparse.Namespace) -> dict[str, Any]:
    if args.clear == (args.value is not None):
        raise UsageError("Pass exactly one of --value or --clear.")
    store, _ = _context(args)
    record = store.set_label(args.session_id, args.key, None if args.clear else args.value)
    # The chat pane's border carries the relay name, and relay registration sets
    # that label long after the window was built — so without retitling here the
    # name only appears on the next rebuild, which reads as the feature not working.
    # Best-effort: a label is recorded whether or not a frame is up to repaint.
    retitled = False
    try:
        # `label` has no --tmux-socket of its own, so resolve the default rather
        # than reading an attribute this subcommand never defines.
        socket = _socket(store, getattr(args, "tmux_socket", None))
        retitled = Frame(
            store, socket=socket, config_file=_config_file(args)
        ).retitle_panes(record)
    except (HiveIdeError, UsageError, OSError):
        retitled = False
    return {
        "session_id": record["id"],
        "labels": StateStore.labels(record),
        "retitled": retitled,
    }


def cmd_plan_set(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    record = _session(store, args.session_id, None)
    plan = dict(record.get("plan") or {})
    previous_path = plan.get("path")
    if args.clear:
        plan = {"path": None, "active_task": None}
    else:
        if args.path is not None:
            Frame.resolve_plan_path(args.path, record)
            plan["path"] = args.path
        if args.active_task is not None:
            plan["active_task"] = args.active_task
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    force = bool(getattr(args, "force", False))
    deferred = None
    if plan.get("path") != previous_path:
        # A live lease refuses an ordinary plan change, and that is deliberate:
        # the borrower's pane is restored from this record, so letting someone
        # else clear or move the link would restore their pane onto a plan they
        # did not ask for. `--defer-pane` is the narrow exception for a caller
        # that is FOLLOWING the plan rather than choosing it — a volume roll
        # renames the file underneath the session, and refusing there leaves the
        # record pointing at a path that no longer exists, which is strictly
        # worse for the borrower than a deferred repaint. The record write is
        # safe because `PaneLeases.restore` re-reads the session on release and
        # respawns the pane from it, so the pane lands on the new path by itself.
        try:
            PaneLeases(frame).check(record["id"], force=force)
        except LeaseError as exc:
            if not (
                getattr(args, "defer_pane", False)
                and exc.payload.get("error") == "pane_leased"
            ):
                raise
            deferred = exc.payload
    record["plan"] = {
        "path": plan.get("path"),
        "active_task": plan.get("active_task"),
    }
    record["last_active"] = utc_now()
    store.write("sessions", record["id"], record)
    if deferred is not None:
        return dict(record, pane_refresh_deferred=deferred)
    if record["plan"]["path"] != previous_path:
        # The refusal is part of the answer. `refresh_plan_pane` returns False
        # when there is no plan pane to refresh, when the caller's own location
        # could not be settled, or when the respawn itself failed - and dropping
        # it reported a link whose pane still shows the old plan as a plain
        # success. `relink` is the caller that made this visible: it sets the
        # link, gets a clean record back, and tells the user the pane is on the
        # new plan while the pane says "No plan linked".
        refreshed = Frame(
            store,
            socket=_socket(store, args.tmux_socket),
            config_file=_config_file(args),
        ).refresh_plan_pane(record)
        if not refreshed:
            return dict(record, pane_refresh_refused=True)
    return record


def cmd_attach_conversation(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    record = _session(store, args.session_id, None)
    driver_id = args.driver or (record.get("driver") or {}).get("id")
    if not driver_id:
        raise UsageError("The session has no driver to attach.")
    owner = store.find_conversation_owner(
        driver_id=driver_id,
        reference=args.reference,
        exclude_session_id=record["id"],
    )
    if owner is not None:
        raise UsageError(
            f"Driver {driver_id!r} conversation {args.reference!r} is already "
            f"attached to session {owner.get('name')!r} ({owner.get('id')})."
        )
    registry = configured_registry(config)
    driver = registry.get(driver_id)
    status = ConversationGuard(store, registry=registry).status(
        driver_id, args.reference, record["working_dir"]
    )
    if status.state == ConversationState.GONE:
        raise UsageError(
            f"Driver {driver_id!r} cannot find conversation {args.reference!r}."
        )
    if status.state == ConversationState.ARCHIVED:
        raise UsageError(
            f"Driver {driver_id!r} conversation {args.reference!r} is archived; "
            f"{status.detail}."
        )
    resolved = driver.resolve(
        name=record["name"],
        working_dir=record["working_dir"],
        conversation_reference=args.reference,
    )
    kind, destination = rendered_destination(resolved)
    if (kind, destination) != (LAUNCH_RESUME, args.reference):
        # The user naming a conversation is authority to attach it; it is not
        # evidence that the launch can get there. A `resume_strategy: none`
        # driver, or a wrapper whose resume command already names a conversation
        # of its own, used to take the claim and a command that starts a fresh
        # chat — a claim this session can never honour, which then refuses the
        # conversation to every session that could.
        raise UsageError(
            f"Driver {driver_id!r} cannot resume conversation "
            f"{args.reference!r}: the command it renders would "
            + (
                "start a new conversation instead"
                if kind == LAUNCH_FRESH
                else "land somewhere this installation cannot establish"
            )
            + "."
        )
    if args.driver is None and not ConversationGuard(
        store, registry=registry
    ).launch_shape_is_ours(record, driver_id):
        # No `--driver`, so the driver came off the record — and the record's own
        # launch is a command this installation does not generate. Replacing it
        # with the bundled rendering would switch the session's driver as a side
        # effect of attaching a conversation, which the user did not ask for.
        raise UsageError(
            f"This session's {driver_id!r} launch is a command this installation "
            "does not generate (a configured wrapper, or a record from another "
            f"version); attaching would replace it. Pass --driver={driver_id} to "
            "ask for that deliberately."
        )
    agents = AgentResumeState(record)
    agents.remember(driver_id, args.reference)
    agents.mark_active(driver_id)
    record["driver"] = resolved
    record["last_active"] = utc_now()
    store.write("sessions", record["id"], record)
    return record


def cmd_working_dir_set(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    record = _session(store, args.session_id, None)
    directory = Path(args.working_dir).expanduser().resolve()
    if not directory.is_dir():
        raise UsageError(f"Working directory does not exist: {directory}")
    record["working_dir"] = str(directory)
    record["last_active"] = utc_now()
    store.write("sessions", record["id"], record)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    repair = SessionRepair(
        store, frame, registry=configured_registry(config)
    ).repair(record)
    frame.bind_keys()
    return {
        "session_id": record["id"],
        "working_dir": record["working_dir"],
        "repair": repair,
    }


def cmd_force_rebuild(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    record = _session(store, args.session_id, None)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    window_id = frame.windows().get(record["id"])
    if window_id and frame.caller_location(window_id) is not False:
        raise UsageError(
            f"force-rebuild would kill the window this command runs in ({window_id}); "
            "run it from another pane or a plain terminal outside the session window."
        )
    PaneLeases(frame).check(record["id"], force=getattr(args, "force", False))
    repair = SessionRepair(
        store, frame, registry=configured_registry(config)
    ).repair(record)
    if not repair["ok"]:
        return {
            "session_id": record["id"],
            "rebuilt": False,
            "deferred": False,
            "repair": repair,
        }
    record = _session(store, args.session_id, None)
    result = frame.rebuild(record)
    if result.get("rebuilt"):
        # A forced rebuild from the record satisfies any deferred rebuild owed.
        SessionRepair.clear_deferred_rebuild(store, record)
    frame.bind_keys()
    return {
        "session_id": record["id"],
        "rebuilt": bool(result.get("rebuilt")),
        "deferred": bool(result.get("deferred")),
        "window": result.get("window"),
        "repair": repair,
    }


def cmd_relayout(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    if not frame.exists():
        raise UsageError("The workspace frame is not running.")
    code = IdeRelayout.main(
        [
            "hive_ide.relayout",
            "--state-home",
            str(store.home),
            "--workspace-key",
            store.workspace_key,
            "--tmux-socket",
            frame.socket,
            "--mode",
            args.mode,
        ]
    )
    return {"relayout": code == 0, "mode": args.mode}


def cmd_purge(args: argparse.Namespace) -> dict[str, Any]:
    if not args.confirm:
        raise UsageError("Permanent removal requires --confirm.")
    store, _ = _context(args)
    Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args)).close(args.session_id)
    return {
        "session_id": args.session_id,
        "purged": store.purge_session(args.session_id),
    }


def cmd_status_event(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    if store.find_session(args.session_id) is None:
        raise UsageError(f"No session with id {args.session_id}.")
    document = {
        "schema_version": SCHEMA_VERSION,
        "session_id": args.session_id,
        "workspace_key": store.workspace_key,
        "state": args.state,
        "driver": args.driver,
        "conversation_reference": args.conversation_reference,
        "observed_at": utc_now(),
    }
    if args.subagents_running is not None:
        document["subagents"] = {"running": max(0, args.subagents_running)}
        document["subagents_running"] = max(0, args.subagents_running)
    # Carry the hook's turn sequence: dropping it would reset idle proof, and
    # `idle_proven` is recomputed from it with THIS document's state and driver,
    # so a carried sequence can never prove idle for a working or other-driver status.
    try:
        previous = store.read("status", args.session_id)
    except HiveIdeError:
        previous = None
    if isinstance((previous or {}).get("turns"), dict):
        document["turns"] = previous["turns"]
    store.write("status", args.session_id, document)
    record = store.find_session(args.session_id)
    if record is not None:
        agents = AgentResumeState(record)
        owner = (
            store.find_conversation_owner(
                driver_id=args.driver,
                reference=args.conversation_reference,
                exclude_session_id=args.session_id,
            )
            if args.driver and args.conversation_reference
            else None
        )
        if owner is None:
            # The same rule as the in-process hook: an id that has held no turn
            # may fill an empty slot but never displace a different reference.
            # This entry point is the one an external hook config calls, so a
            # gate on only the other one would be no gate at all.
            proven = ConversationGuard(
                store, registry=configured_registry(config)
            ).had_a_turn(
                args.driver,
                args.conversation_reference,
                working_dir=str(record.get("working_dir") or ""),
                state=args.state,
            )
            taken = agents.remember(
                args.driver, args.conversation_reference, proven=proven
            )
        else:
            proven = False
            taken = False
        if (record.get("driver") or {}).get("id") == args.driver:
            agents.mark_active(args.driver)
        # The launch is NOT re-rendered here; see the note in `hive_ide/hook.py`.
        # An event observes a conversation, and `resume_ids` is where an
        # observation belongs. Rendering the command from an event rebuilds it
        # out of whatever config THIS process resolved, which cost a
        # `--config`-selected wrapper, a name-based `codex` launch and, through
        # `wake`, a prompt delivered to the previous conversation. The launch is
        # rendered at launch time, where the session's own drivers are known.
        record["last_active"] = document["observed_at"]
        store.write("sessions", args.session_id, record)
    return document


def cmd_clear_error(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    removed = (
        store.delete("errors", args.session_id)
        if args.session_id
        else _unlink(store.frame_error_path())
    )
    return {"cleared": removed}


def cmd_repair(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    repair = SessionRepair(store, frame, registry=configured_registry(config))
    if args.all:
        result = repair.repair_all(
            apply=not args.dry_run,
            **({"force": True} if getattr(args, "force", False) else {}),
        )
    else:
        session_id = args.session_id
        name = args.name
        if not session_id and not name:
            session_id = os.environ.get("HIVE_IDE_SESSION_ID")
        record = _session(store, session_id, name)
        result = repair.repair(
            record,
            apply=not args.dry_run,
            **({"force": True} if getattr(args, "force", False) else {}),
        )
    return result


def _unlink(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def cmd_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    registry = configured_registry(config)
    snapshot = normalized_snapshot(
        state_home=store.home,
        workspace_key=store.workspace_key,
        workspace_hash=store.workspace_hash,
        socket=args.tmux_socket,
        registry=registry,
        config=config,
        socket_tmpdir=_socket_tmpdir(store, args.tmux_socket),
    )
    store.write_path(store.config_snapshot_path(), snapshot)
    return snapshot


def _session(store: StateStore, session_id: str | None, name: str | None) -> dict[str, Any]:
    record = store.find_session(session_id) if session_id else store.find_by_name(name or "")
    if record is None:
        label = session_id or name
        raise UsageError(f"No session matching {label!r}.")
    return record


def _socket(store: StateStore, explicit: str | None) -> str | None:
    if explicit:
        return explicit
    snapshot = store.read_path(store.config_snapshot_path())
    tmux = snapshot.get("tmux") if snapshot else None
    return tmux.get("socket") if isinstance(tmux, dict) else None


def _driver_switch_working_dir(store: StateStore, record: dict[str, Any]) -> str:
    workspace = Path(store.workspace_key).expanduser()
    if workspace.is_dir():
        return str(workspace.resolve())
    working_dir = Path(str(record.get("working_dir") or "")).expanduser()
    if working_dir.is_dir():
        return str(working_dir.resolve())
    return store.workspace_key


def _available_switch_reference(
    store: StateStore,
    record: dict[str, Any],
    agents: AgentResumeState,
    driver_id: str,
    guard: ConversationGuard,
) -> str | None:
    reference = agents.reference_for(driver_id)
    if not reference:
        return None
    owner = store.find_conversation_owner(
        driver_id=driver_id,
        reference=reference,
        exclude_session_id=record["id"],
        scope=StateStore.SCOPE_LOCAL,
    )
    if owner is None:
        elsewhere = store.find_conversation_owner(
            driver_id=driver_id,
            reference=reference,
            exclude_session_id=record["id"],
            scope=StateStore.SCOPE_FOREIGN,
        )
        if elsewhere is not None:
            # The same cross-workspace ambiguity the repair sweep reports, and
            # the same reasoning — except that here `forget` ran before anything
            # else, so a claim the sweep had deliberately preserved disappeared
            # on the next switch.
            #
            # Refused only when the switch would actually TAKE the disputed
            # conversation. A target that renders a fresh command cannot collide
            # with anyone, so refusing it blocked a provably safe switch over a
            # conflict it was not part of; it proceeds, and the claim it is not
            # using is left alone rather than dropped.
            if guard.launch_would_resume(record, driver_id, reference):
                raise UsageError(
                    f"Driver {driver_id!r} conversation {reference!r} is also "
                    f"claimed by session {elsewhere.get('name')!r} in workspace "
                    f"{elsewhere.get('workspace_key')!r}. Nothing was switched; "
                    "archive or switch whichever session should not hold it."
                )
            return None
        return reference
    agents.forget(driver_id)
    return None


def cmd_switch_driver(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    record = _session(store, args.session_id, None)
    registry = configured_registry(config)
    driver = registry.get(args.driver)
    availability = driver.detect()
    if not availability.available and args.driver != "term":
        raise UsageError(f"Driver {args.driver!r} is unavailable: {availability.detail}.")
    previous_driver = (record.get("driver") or {}).get("id")
    agents = AgentResumeState(record)
    reference = _available_switch_reference(
        store, record, agents, args.driver,
        ConversationGuard(store, registry=registry),
    )
    previous_reference = (
        agents.reference_for(previous_driver)
        if isinstance(previous_driver, str)
        else None
    )
    record["working_dir"] = _driver_switch_working_dir(store, record)
    record["driver"] = driver.resolve(
        name=record["name"],
        working_dir=record["working_dir"],
        conversation_reference=reference,
    )
    agents = AgentResumeState(record)
    agents.mark_active(args.driver)
    agents.remember(args.driver, reference)
    record["last_active"] = utc_now()
    if args.handoff:
        record["handoff"] = HandoffPackage(
            record,
            created_at=record["last_active"],
            previous_driver=previous_driver,
            target_driver=args.driver,
            previous_reference=previous_reference,
            target_reference=reference,
        ).build()
    else:
        record.pop("handoff", None)
    store.write("sessions", record["id"], record)
    rebuild = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args)).rebuild(record)
    if rebuild.get("deferred"):
        # The record is switched; the window still runs the previous driver. Leave
        # a marker naming the requested driver: a repair run from outside the
        # window rebuilds on the strength of that marker while the record still
        # names this driver (the one marker-driven rebuild; see SessionRepair).
        SessionRepair.mark_deferred_rebuild(
            store,
            record,
            reason="driver-switch",
            op_id=StateStore.new_session_id()[:12],
            requested_driver=args.driver,
        )
        command = f"hive-ide repair --session-id {record['id']}"
        if args.tmux_socket:
            command += f" --tmux-socket {args.tmux_socket}"
        return {
            **record,
            "rebuild": {
                **rebuild,
                "next_step": (
                    f"run `{command}` from outside the session window (another "
                    "pane or a plain terminal) to relaunch the new driver"
                ),
            },
        }
    if rebuild.get("rebuilt"):
        # The window was just rebuilt from the record: any rebuild still owed by
        # an earlier deferral (a previous inside switch included) is satisfied,
        # and a stale driver-switch marker would otherwise rebuild it again.
        SessionRepair.clear_deferred_rebuild(store, record)
    return {**record, "rebuild": rebuild}


def cmd_source_set(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    record = _session(store, args.session_id, None)
    record["source"] = resolve_source(
        args.source, config, default_interpreter=sys.executable
    )
    store.write("sessions", record["id"], record)
    frame = Frame(store, socket=_socket(store, args.tmux_socket), config_file=_config_file(args))
    if record["id"] in frame.windows():
        repair = SessionRepair(
            store, frame, registry=configured_registry(config)
        ).repair(record)
        frame.bind_keys()
    else:
        repair = {
            "session_id": record["id"],
            "name": record.get("name"),
            "ok": True,
            "applied": False,
            "actions": ["source: updated; live window not open"],
            "warnings": [],
            "errors": [],
            "working_dir": record.get("working_dir"),
        }
    return {"session_id": record["id"], "source": record["source"], "repair": repair}


def cmd_skill_install(args: argparse.Namespace) -> dict[str, Any]:
    if args.target:
        target = Path(args.target).expanduser().resolve()
    else:
        codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        target = codex_home / "skills" / "hive-ide" / "SKILL.md"
    content = files("hive_ide").joinpath("skill_definition/SKILL.md").read_text(
        encoding="utf-8"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {"installed": str(target)}


def cmd_environment_setup(args: argparse.Namespace) -> dict[str, Any]:
    return EnvironmentManager(args.environment_home).setup(
        stable_spec=args.stable_spec,
        dev_checkout=args.dev_checkout,
    )


def _hook_installer(args: argparse.Namespace) -> HookInstaller:
    return HookInstaller(
        home=args.home,
        stable_python=args.stable_python,
        selected_state_home=args.state_home,
    )


def cmd_hook_setup(args: argparse.Namespace) -> dict[str, Any]:
    return _hook_installer(args).setup(apply=args.apply)


def cmd_open(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    _refresh_workspace_sources(store)
    registry = configured_registry(config)
    if not store.list("sessions"):
        _create_session(
            store,
            config,
            name=args.name,
            driver_id=args.driver,
            working_dir=args.working_dir,
            plan=args.plan,
            source=args.source,
        )
    socket = args.tmux_socket or _socket(store, None) or f"hive-ide-{store.workspace_hash[:8]}"
    snapshot = normalized_snapshot(
        state_home=store.home,
        workspace_key=store.workspace_key,
        workspace_hash=store.workspace_hash,
        socket=socket,
        registry=registry,
        config=config,
        socket_tmpdir=_socket_tmpdir(store, socket),
    )
    store.write_path(store.config_snapshot_path(), snapshot)
    frame = Frame(store, socket=socket, config_file=_config_file(args))
    # Before repair, which builds any window that is missing: a launch order
    # decided after that is decided over a frame that is already fully built, so
    # it stages nothing and the whole frame starts at once. One frame, so the
    # plan reaches the repair builds as well as `open`'s own.
    frame.plan_launch_stagger()
    SessionRepair(store, frame, registry=registry).repair_all()
    _reap_dead_sockets(frame, keep={socket})
    return frame.open(no_attach=args.no_attach)


def _reap_dead_sockets(frame: Frame, *, keep: set[str]) -> None:
    """Best-effort tidy of this package's abandoned tmux sockets.

    `open` is the right moment: it is interactive and infrequent, and the user is
    already waiting on tmux. It is never worth failing an open for, so every
    failure is swallowed — a socket left behind costs nothing but clutter.

    The directory comes from THIS frame's own socket path, not from a global
    default. Sweeping where our socket actually lives is the correct scope, and
    it also stops the sweep escaping its context: a test that opens a frame on an
    isolated `TMUX_TMPDIR` must not reach the developer's real tmux directory.
    """
    try:
        directory = Path(frame.socket_path()).parent
        reaper = SocketReaper(directory)
        reaper.sweep(keep=keep, apply=True)
        # Dead socket FILES are clutter; the processes behind them are not. A
        # server whose socket has gone keeps running with every pane it owned,
        # and each sidebar keep-alive under it forks twice a second forever to
        # ask a server it cannot reach whether its window is visible. Found on
        # one machine in 2026-11: a server up 65 hours with 30 such shells.
        #
        # NOTHING is killed here. `open` sweeps dead socket FILES and stops; that
        # is the junk cleanup this path is for. Leftover PROCESSES are reported by
        # `verify` and removed by `hive-ide reap --apply`, because a process may
        # own live panes and someone may still be attached to them — a decision
        # that belongs to a person, not to a side effect of opening a frame.
    except Exception:
        pass


def cmd_monitor(args: argparse.Namespace) -> dict[str, Any]:
    store, _ = _context(args)
    return monitor_state(
        home=store.home,
        workspace_key=store.workspace_key,
        all_workspaces=not args.workspace,
    )


def _recorded_open_errors(
    store: StateStore, sessions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The `errors` store, as plain rows: what the last `open` could not open.

    Written by `Frame._record_open_error` and cleared when that session builds or
    its driver relaunches, so a row here means the failure still stands.

    Restricted to live sessions on purpose. These rows make `verify` report `ok:
    false`, and nothing deletes the row of a session that was archived while it
    was failing — so without this filter one archived session would hold the
    whole workspace unhealthy with nothing left to fix.
    """
    live = {session["id"] for session in sessions}
    rows: list[dict[str, Any]] = []
    for document in store.list("errors"):
        if (document.get("session_id") or "") not in live:
            continue
        rows.append(
            {
                "session_id": document.get("session_id") or "",
                "component": document.get("component") or "",
                "summary": document.get("summary") or "Could not open session",
                "detail": document.get("detail") or "",
                "recovery": document.get("recovery") or "",
                "observed_at": document.get("observed_at") or "",
            }
        )
    rows.sort(key=lambda row: row["observed_at"], reverse=True)
    return rows


def _conversation_holders(
    frame: Frame, sessions: list[dict[str, Any]], rows: list[tuple[int, int, str]]
) -> list[dict[str, Any]]:
    """Live processes holding a session's conversation from outside its agent pane.

    This is the check whose absence produced the freeze this guard exists for: an
    orphaned driver at ppid 1 held a conversation for over 16 hours, nothing
    noticed, and it only surfaced when reopening the frame started a second driver
    on it and the pane never painted. `verify` would have named it.

    The process table is read once by the caller and passed in: `verify` runs several
    process checks and a scan per check both doubles the cost and lets the checks
    disagree about what they saw.
    """
    # Deliberately NOT gated on the frame existing. A holder is a process, not a
    # pane, so it outlives the frame — and "frame down, conversation still held" is
    # precisely the state that refuses every `open`. Gating here reported a healthy
    # machine in the one case where this finding was the answer.
    if not rows:
        return []          # could not observe; report nothing rather than guess
    out: list[dict[str, Any]] = []
    for session in sessions:
        # BOTH conversations, because either one can block the next `open`.
        #
        # The session's own (`resume_ids`) is what a holder is sitting on after
        # a `/clear`, and asking only the argv reported that orphan as absent.
        # But the argv is not redundant: when the guard CANNOT reproduce a
        # launch — a configured wrapper — it leaves the command alone, so the
        # next launch really does resume the old conversation, and an orphan
        # there raises `HeldConversationError` while verify said nothing. A
        # diagnostic that names neither of the two things that refuse a launch
        # is worse than one that occasionally names both.
        launched = AgentResumeState.reference_from_driver(session.get("driver") or {})
        references = []
        for candidate in (AgentResumeState.session_reference(session), launched):
            if candidate and candidate not in references:
                references.append(candidate)
        if not references:
            continue
        agent_pane = (frame.role_panes(session["id"]) or {}).get("agent")
        pane_pid = frame.pane_pid(agent_pane) if agent_pane else None
        if agent_pane and pane_pid is None:
            # Without the pane's pid the session's OWN driver cannot be told from an
            # outside one, and reporting its own agent as a foreign holder would make
            # this finding noise on every healthy session.
            continue
        for reference in references:
            backgrounded = ConversationHolders.background_tree(reference, rows=rows)
            for holder in ConversationHolders.holders(
                reference, exclude_tree=pane_pid, rows=rows
            ):
                if holder["pid"] in backgrounded:
                    # A backgrounded session holds its own conversation by design, and
                    # opening it attaches rather than launching a second driver. Calling
                    # that a finding would mark a frame unhealthy for using a supported
                    # feature — and the remedy this finding prints is "stop that
                    # process", which here means killing live work.
                    continue
                out.append(
                    {
                        "session": session.get("name") or session["id"],
                        "reference": reference,
                        "pid": holder["pid"],
                        "ppid": holder["ppid"],
                        "orphaned": holder["orphaned"],
                    }
                )
    return out


def _launch_gate_waiting(pane_pid: int, rows: list[tuple[int, int, str]]) -> bool:
    """True when this pane holds a launch gate that has not released yet.

    A staggered launch is a pane running Python with no driver beneath it, which
    is the same shape as an agent that died — and a verify that calls a
    deliberate wait a fault is a verify that gets ignored. The gate `exec`s the
    driver when it releases, so the marker disappears at the moment there is an
    agent to find; a pane still carrying it has not had its turn.
    """
    tree = ConversationHolders.descendants(pane_pid, rows)
    return any(
        pid in tree and LAUNCH_GATE_MARKER in command for pid, _ppid, command in rows
    )


def _agentless_sessions(
    frame: Frame, sessions: list[dict[str, Any]], rows: list[tuple[int, int, str]]
) -> list[dict[str, Any]]:
    """Sessions whose agent pane holds no driver process.

    A pane with no agent in it looks exactly like a working one — the frame is up,
    the layout is right, the last frame the agent painted is still on screen. That
    is the shape of every "session is frozen" report that turned out to be a dead
    agent rather than a busy one.

    This belongs in `verify` and NOT in `open`: asserting an agent is present
    straight after launching it races the launch, and an immediate check would
    report healthy panes as broken. `verify` runs with nothing in flight.

    Excluded, because for these an absent driver is correct rather than a fault: a
    `term` session has no driver at all, and a sleeping session has deliberately
    stopped its own.
    """
    out: list[dict[str, Any]] = []
    for session in sessions:
        driver = session.get("driver") or {}
        if driver.get("id") not in ConversationHolders.KNOWN_DRIVERS:
            # A `term` session has no driver, and a declarative or plugin driver is
            # one this module cannot see — reporting "no agent" for a driver it has
            # no way of recognising flags healthy sessions, which is how a finding
            # gets ignored. Antigravity is recognised but never carries its
            # conversation in argv, so only its presence can be judged, not its
            # conversation.
            continue
        if (session.get("sleep") or {}).get("state") == "sleeping":
            continue
        agent_pane = (frame.role_panes(session["id"]) or {}).get("agent")
        if not agent_pane:
            continue
        pane_pid = frame.pane_pid(agent_pane)
        if pane_pid is None:
            continue           # could not observe this pane; do not call it broken
        if _launch_gate_waiting(pane_pid, rows):
            continue           # a deliberate wait, not a dead agent
        if not ConversationHolders.drivers_in_tree(pane_pid, rows):
            out.append(
                {
                    "session": session.get("name") or session["id"],
                    "driver": driver.get("id"),
                    "pane_id": agent_pane,
                }
            )
    return out


def _codex_isolation_findings(sessions: list[dict[str, Any]]) -> list[str]:
    """Check the exact saved executable, without starting a chat or daemon."""
    executables = {
        argv[0] for session in sessions
        if (driver := session.get("driver") or {}).get("id") == "codex"
        and (argv := driver.get("launch_argv") or [])
        and Path(argv[0]).name == "codex"
    }
    findings = []
    for executable in sorted(executables):
        try:
            probe = subprocess.run(
                [executable, "--no-daemon", "--help"], capture_output=True,
                text=True, check=False, timeout=5,
            )
            if probe.returncode == 0:
                continue
            reason = f"probe exited {probe.returncode}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            reason = type(exc).__name__
        findings.append(
            f"{executable}: could not confirm --no-daemon support ({reason}). "
            "Install a Codex CLI that accepts this flag (validated with 0.163.0), "
            "then rerun verify before reopening Codex sessions. "
            "Hive IDE never falls back to the shared daemon."
        )
    return findings


def cmd_reap(args: argparse.Namespace) -> dict[str, Any]:
    """Kill the leftover processes a dead frame left behind. Dry run by default.

    Deliberately NOT automatic, for either population. Opening a frame cleans up
    dead socket FILES and nothing else; killing a process is a separate decision
    with a person behind it, because a process may own live panes and someone may
    still be looking at them.
    """
    apply = bool(args.apply)
    sweeper = OrphanSweeper()
    shells = sweeper.sweep(apply=apply)
    servers = sweeper.reap_servers(
        unreachable=sweeper.confirmed_unreachable(sweeper.server_names()),
        apply=apply,
    )
    return {
        "shells": shells["shells"],
        "servers": servers["servers"],
        "sockets": sorted(set(shells["sockets"]) | set(servers["sockets"])),
        "applied": apply,
        "killed": shells["killed"] + servers["killed"],
        # Signalled and then deliberately left alone, because it answered again or
        # was no longer the process we chose. Still running, and said so.
        "spared": shells["spared"] + servers["spared"],
        "note": (
            "An attached client launched through $TMUX carries no socket in its "
            "argv, so it cannot be seen here. Confirm nobody is attached before "
            "--apply."
        ),
    }


def cmd_activate(args: argparse.Namespace) -> dict[str, Any]:
    """Put this package's hooks on frames that are ALREADY running.

    A tmux server keeps the hooks it started with, so installing a newer
    hive-ide updates the CLI and leaves every live frame on the hooks of the
    version that opened it. Until this existed, the only way to activate an
    upgrade in a running frame was `open` -- which is a poor thing to ask of
    someone working in it, so in practice nobody did, and a release could ship a
    fix the panes could not use (2026-11-10).

    NOT a dry run, unlike `reap`. That one kills processes, which may own panes
    somebody is still reading, so it waits to be told twice. This writes hooks,
    bindings and options and nothing else: no window is built, no pane
    respawned, nothing signalled. Then it elects, because a frame that was stuck
    on an old election is probably stuck right now, and the whole point is to
    leave it usable rather than merely correct.
    """
    home = state_home(args.state_home)
    keys: list[str] = []
    if args.all:
        keys = [
            item["workspace_key"]
            for item in WorkspaceMap(home).build()["workspaces"]
            if isinstance(item.get("workspace_key"), str)
        ]
    else:
        # Same fallback as `_context`: inside a frame pane the workspace is in
        # the environment, not the cwd, so reading only the cwd re-hooked some
        # other workspace and left the one asked for untouched (Codex review,
        # 2026-11-11).
        keys = [
            str(workspace_key(
                args.workspace_key or os.environ.get("HIVE_IDE_WORKSPACE_KEY")
            ))
        ]

    frames: list[dict[str, Any]] = []
    for key in keys:
        store = StateStore(home, key)
        frame = Frame(store)
        if not frame.exists():
            # Not an error and not a repair: there is no server to re-hook. A
            # host with one frame open would otherwise report every other
            # workspace it has ever used as a failure.
            frames.append({"workspace": key, "running": False})
            continue
        hooks = frame.reinstall_hooks()
        controller = IdeClients.elect(home, key, frame.socket, relayout_on_change=True)
        frames.append(
            {
                "workspace": key,
                "running": True,
                "socket": frame.socket,
                "hooks_missing_before": hooks["missing_before"],
                "hooks_missing_after": hooks["missing_after"],
                "version_before": hooks["version_before"],
                "version_after": hooks["version_after"],
                "was_stale": hooks["was_stale"],
                "still_stale": hooks["still_stale"],
                "controller": controller,
            }
        )
    running = [f for f in frames if f["running"]]
    repaired = [f for f in running if f["was_stale"] and not f["still_stale"]]
    # Judged on the SAME signal the repair was judged stale by, not on hook names
    # alone. `bind_keys` does not check the return code of its tmux writes, so a
    # write that failed leaves the frame stale while every hook name is present —
    # and a repair command that reports success without repairing anything is
    # worse than one that does nothing (Codex review, 2026-11-11).
    unfixed = [f for f in running if f["still_stale"]]
    return {
        "frames": frames,
        "running": len(running),
        "repaired": len(repaired),
        "ok": not unfixed,
        "unrepaired": [f["workspace"] for f in unfixed],
        "note": (
            "Hooks, bindings and options only — no window was built and no pane "
            "respawned."
        ),
    }


# Only these findings fail `ok`. The inventory keys are deliberately absent -
# `unmanaged_findings` (another workspace may legitimately share the socket),
# `dead_sockets`, and the orphan keys (waste, not breakage) - and each says so
# where it is computed. The list lives here rather than inside the expression so
# that a new check has to decide, in one visible place, whether it can fail a
# ship; a key named here that no check produces raises instead of silently
# passing.
_VERIFY_OK_FINDINGS = (
    "source_errors",
    "hook_findings",
    "client_findings",
    "holder_findings",
    "agent_findings",
    "half_built_findings",
    "error_findings",
    "incomplete",
    "codex_isolation_findings",
    "terminal_findings",
    "frame_hook_findings",
    "frame_env_findings",
)


def _verify_sources(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    """Each session's recorded package version against what its interpreter answers."""
    source_errors = []
    for session in sessions:
        try:
            handshake = inspect_interpreter(session["source"]["interpreter"])
            if handshake["package_version"] != session["source"]["version"]:
                source_errors.append(
                    f"{session['name']}: expected {session['source']['version']}, "
                    f"found {handshake['package_version']}"
                )
        except HiveIdeError as exc:
            source_errors.append(f"{session['name']}: {exc}")
    return {"source_errors": source_errors}


def _verify_frame_environment(frame: Frame) -> dict[str, Any]:
    """Whether the running server carries another tmux server's identity."""
    # The condition this reports disabled every pane repair on a Mac frame for
    # six weeks while `verify` answered ok=true, because nothing asked. An
    # unreadable environment is `incomplete`, never a pass: a server that cannot
    # say what it carries has not said it carries nothing.
    environment = frame.foreign_frame_environment()
    if environment is None:
        return {
            "frame_env_findings": [],
            "incomplete": ["frame environment (could not read the server's own)"],
        }
    return {
        "frame_env_findings": environment["findings"],
        "incomplete": environment["unreadable"],
    }


def _verify_frame_hooks(frame: Frame) -> dict[str, Any]:
    """Whether the RUNNING server carries this version's hooks, bindings and options."""
    # A running server carries the hooks it STARTED with, so an upgraded package
    # and a stale frame look identical from everywhere else — which is exactly
    # how a released fix reached nobody on 2026-11-10. Empty when no frame is
    # running: that is "nothing to say", not "healthy".
    bindings = frame.stale_bindings()
    stale_hooks = bindings["missing_hooks"]
    # Each signal is reported as itself. Attributing every failure to the hook
    # version printed "running the behaviour of 1.0.114, not 1.0.114" when only
    # the server's key bindings were outdated — which reads as a bug in the
    # message rather than the finding it is (Codex review, 2026-11-13).
    frame_hook_reasons: list[str] = []
    if stale_hooks:
        frame_hook_reasons.append(
            f"it is missing {len(stale_hooks)} hook(s) this version installs "
            f"({', '.join(stale_hooks)})"
        )
    if bindings["bound_version"] and bindings["bound_version"] != __version__:
        frame_hook_reasons.append(
            f"this session's hooks were written by {bindings['bound_version']}"
        )
    if (
        bindings["key_binding_version"]
        and bindings["key_binding_version"] != __version__
    ):
        frame_hook_reasons.append(
            "this server's key bindings were written by "
            f"{bindings['key_binding_version']}"
            # On a shared socket those bindings may belong to another workspace
            # entirely, so say what was observed rather than blaming this frame.
        )
    frame_hook_findings = (
        [
            f"this frame is not running {__version__}'s behaviour: "
            + "; ".join(frame_hook_reasons or ["the reason could not be named"])
            + ". An upgrade does not reach a server that is already up. Run "
            "`hive-ide activate` to install it without rebuilding anything."
        ]
        if bindings["stale"]
        else []
    )
    return {
        "frame_hooks_missing": stale_hooks,
        "frame_bound_version": bindings["bound_version"],
        "frame_key_binding_version": bindings["key_binding_version"],
        "frame_hook_findings": frame_hook_findings,
    }


def _verify_clients(frame: Frame) -> dict[str, Any]:
    """How many screens are attached, and whether exactly one of them sizes the frame."""
    # Several clients is normal: MIRRORING keeps every screen attached, one
    # controlling the frame's geometry and the rest watching it (see
    # `Frame.elect_controller`). What IS wrong is no controller or several —
    # then the window is frozen at a departed screen's size, or two screens of
    # different sizes are reflowing every pane between them, which is the
    # condition people reported as the frame freezing.
    clients = frame.attached_clients()
    controllers = [c for c in clients if c["controller"]]
    client_findings = (
        [
            f"{len(clients)} client(s) attached "
            f"({', '.join(c['size'] for c in clients)}) but "
            f"{len(controllers)} of them size the frame; exactly one should. "
            "Re-run `hive-ide open` from the screen you want in control."
        ]
        if clients and len(controllers) != 1
        else []
    )
    return {"clients": clients, "client_findings": client_findings}


def _verify_unmanaged(frame: Frame) -> dict[str, Any]:
    """Foreign tmux sessions sharing this frame's socket. Inventory, never a verdict."""
    unmanaged = frame.unmanaged_sessions() if frame.exists() else []
    now = time.time()
    unmanaged_findings = [
        f"tmux session {s['name']!r} shares this frame's socket but is not managed by "
        f"hive-ide ({s['windows']} window(s), "
        f"{'attached' if s['attached'] else 'unattached'}"
        + (
            f", {int((now - s['created_epoch']) // 86400)}d old"
            if s["created_epoch"]
            else ""
        )
        + "). It may be another workspace configured onto the same socket, or a "
        "leftover that is keeping this tmux server alive; if it is the latter, close "
        f"it with `tmux -L {frame.socket} kill-session -t {s['name']}`."
        for s in unmanaged
    ]
    return {
        # Informational, and deliberately NOT part of `ok`: a frame does not own its
        # socket by contract, so another workspace configured onto the same one is
        # legitimate and must not fail this machine's verify.
        "unmanaged_findings": unmanaged_findings,
        "unmanaged_sessions": unmanaged,
    }


def _verify_conversation_processes(
    frame: Frame, sessions: list[dict[str, Any]]
) -> dict[str, Any]:
    """Who else holds a session's conversation, and which agent panes hold no driver.

    Both answers come from ONE reading of the process table, taken here rather
    than passed in. Two reasons, and the second is why it is not a parameter:
    reading it twice would let the two checks disagree about what was running,
    and reading it early would judge a table taken before the checks that run
    first - a subprocess per session for the source handshake, a `tput` fork for
    the terminal, the frame probes - had finished. A driver that exits during
    that window is reported as holding a conversation it has already let go
    (Codex review of the split, 2026-12-04).
    """
    # Two conditions that were completely invisible when they caused a visible
    # freeze on 2026-10-13, and that nothing else reports.
    # The holder check runs with no frame (see `_conversation_holders`), so the
    # process table is read unconditionally. `agentless` still needs a live
    # server to observe.
    process_rows = ConversationHolders.snapshot()
    held = _conversation_holders(frame, sessions, process_rows)
    agentless = _agentless_sessions(frame, sessions, process_rows) if process_rows else []
    # A check that could not run is not a check that passed. Without this, an
    # unreadable process table silently skips two findings and `verify` reports a
    # confidently healthy frame it never actually inspected.
    incomplete = (
        ["could not read the process table, so the conversation-holder and "
         "missing-agent checks did not run"]
        if not process_rows
        else []
    )
    agent_findings = [
        f"{a['session']}: the agent pane holds no {a['driver']} process. The driver "
        "has exited or was never started; the pane is alive and still showing "
        "whatever it last painted, which is why an idle session and a dead one look "
        "identical from the sidebar. Run `hive-ide chat` to start it again."
        for a in agentless
    ]
    holder_findings = [
        f"{h['session']}: conversation {h['reference'][:8]} is held by pid {h['pid']}"
        + (" (orphaned — ppid 1, nothing will reap it)" if h["orphaned"] else "")
        + ", outside its own agent pane. A second driver on one conversation "
        "leaves the pane permanently blank; if reopening this session is "
        "refused, this is the process to stop."
        for h in held
    ]
    return {
        "incomplete": incomplete,
        "holder_findings": holder_findings,
        "conversation_holders": held,
        "agent_findings": agent_findings,
        "agentless_sessions": agentless,
    }


def _verify_half_built(frame: Frame) -> dict[str, Any]:
    """Windows left holding one untagged pane: a build that began and never finished."""
    # None means the scan could not run, which must reach `incomplete` rather than
    # read as an empty finding list (see `half_built_windows`).
    scanned_windows = frame.half_built_windows() if frame.exists() else []
    half_built = scanned_windows or []
    incomplete = (
        [
            "could not list the frame's panes, so the half-built-window check did "
            "not run"
        ]
        if scanned_windows is None
        else []
    )
    half_built_findings = [
        f"window {w['window']} ({w['name']!r}) holds one untagged pane: a build that "
        "began and never finished. Nothing maps a session to an untagged window, so "
        "it cannot be opened from the sidebar, and its sidebar loop keeps probing "
        f"tmux once a second. Close it with `tmux -L {frame.socket} kill-window -t "
        f"{w['window']}`."
        for w in half_built
    ]
    return {
        "incomplete": incomplete,
        "half_built_findings": half_built_findings,
        "half_built_windows": half_built,
    }


def _verify_dead_sockets(frame: Frame) -> dict[str, Any]:
    """Leftover socket files beside this frame's. Inventory only."""
    # Inventory, not a verdict: a dead socket FILE is clutter, never a fault. It is
    # reported because the only thing that collects it runs on `open` and skips
    # anything under an hour old, so a question as ordinary as "is the suite
    # cleaning up after itself?" had no answer short of listing the directory by
    # hand — and by then 462 had accumulated and were hiding a stale session.
    try:
        dead_sockets = SocketReaper(Path(frame.socket_path()).parent).inventory()
    except Exception:
        dead_sockets = None          # could not look; not the same as none
    return {"dead_sockets": dead_sockets}


def _verify_terminal() -> dict[str, Any]:
    """Whether tmux can drive this host's TERM at all."""
    # The terminal itself. Through the 2026-10-30 outage `verify` answered
    # `ok: true` while every single `open` failed on tmux refusing $TERM: it
    # inspected the frame thoroughly and never the one thing that was broken.
    # By here `main` has already substituted a usable TERM if one existed, so
    # this fires only when the host genuinely has none — which is unfixable from
    # inside the package and exactly what the user needs told.
    current_term = os.environ.get("TERM")
    # `can_probe` first: without it this cannot distinguish "unusable terminal"
    # from "no way to tell", and a host with no `tput` would be told its
    # terminal is broken on every run, forever. Unknown routes to the inert
    # outcome — no finding — and says so in the payload instead. Nothing is
    # lost by staying quiet: if the terminal really is unusable there, `open`
    # still fails and names it.
    # Ask what IS available rather than asserting nothing is: reaching here with
    # a usable fallback present means something got in without passing through
    # `main` (a direct Python API caller), and telling that reader "no fallback
    # is installed" would be simply false.
    terminal_alternative = terminal.resolve() if terminal.can_probe() else None
    terminal_findings = (
        []
        if not terminal.can_probe() or terminal.is_usable(current_term)
        else [
            f"TERM={current_term or '<unset>'} is not a terminal tmux can drive here "
            "(no terminfo entry, or no cursor addressing), so every `open` will fail "
            'with "missing or unsuitable terminal". '
            + (
                f"This host does have {terminal_alternative}, which the hive-ide CLI "
                "substitutes on entry — so something reached here without going "
                f"through it. Set TERM={terminal_alternative}."
                if terminal_alternative
                else "No fallback is installed either "
                f"({', '.join(terminal.FALLBACKS)}): install a terminfo entry, or "
                "set TERM to one this host has."
            )
        ]
    )
    return {
        "terminal": current_term or "",
        "terminal_probe": "available" if terminal.can_probe() else "unavailable",
        "terminal_findings": terminal_findings,
    }


def _verify_installed_hooks(
    stable_python: str | None, selected_state_home: str | None
) -> dict[str, Any]:
    """The hooks installed on DISK for this workspace, as opposed to a running frame's."""
    return {
        "hook_findings": HookInstaller(
            stable_python=stable_python,
            selected_state_home=selected_state_home,
        ).verify()
    }


def _verify_open_errors(
    store: StateStore, sessions: list[dict[str, Any]]
) -> dict[str, Any]:
    """The last recorded reason each session could not be opened."""
    # `open` records why each session could not be opened, and its own fatal
    # message used to send the reader here to "inspect the recorded session
    # errors" — which nothing in this CLI could read back. The store is the
    # durable record of the last failure, so verify is where it belongs.
    open_errors = _recorded_open_errors(store, sessions)
    error_findings = [
        f"{error['summary']}: {error['detail']} ({error['recovery']})"
        for error in open_errors
    ]
    return {"error_findings": error_findings, "open_errors": open_errors}


def _verify_orphans() -> dict[str, Any]:
    """tmux servers and keep-alive shells nothing owns any more. Reported, never killed."""
    # Orphaned servers: REPORTED here, never killed here. A server owns live panes
    # and a client that attached before its socket file was deleted is still
    # watching one, so the kill is `reap --apply` and a person decides. Only names
    # a probe POSITIVELY confirmed dead are candidates; unknown protects.
    try:
        sweeper = OrphanSweeper()
        orphan_servers = sweeper.orphan_servers(
            unreachable=sweeper.confirmed_unreachable(sweeper.server_names())
        )
        orphan_shells = sweeper.sweep(apply=False)["shells"]
    except Exception:
        orphan_servers, orphan_shells = [], []
    orphan_findings = [
        f"tmux server {entry['pid']} on socket {entry['socket']} has been up "
        f"{entry['age_seconds'] // 3600}h and answers nothing — it still owns its "
        f"panes and forks for every sidebar under it. Reap it with "
        f"`hive-ide reap --apply` once you are sure nobody is attached to it."
        for entry in orphan_servers
    ]
    if orphan_shells:
        orphan_findings.append(
            f"{len(orphan_shells)} sidebar keep-alive shell(s) whose server is gone "
            "are still forking twice a second. Clear them with `hive-ide reap --apply`."
        )
    return {
        # Inventory-only, and deliberately NOT part of `ok`: an orphan is waste,
        # not breakage, and failing `ok` would turn every ship's verify red on a
        # machine that happens to have one.
        "orphan_findings": orphan_findings,
        "orphan_servers": orphan_servers,
        "orphan_shells": orphan_shells,
    }


def cmd_verify(args: argparse.Namespace) -> dict[str, Any]:
    store, config = _context(args)
    _refresh_workspace_sources(store)
    registry = configured_registry(config)
    sessions = store.list("sessions")
    frame = Frame(store)
    blocks = [
        # First, as before the split: a malformed session record fails here rather
        # than after every probe has run.
        {"codex_isolation_findings": _codex_isolation_findings(sessions)},
        _verify_sources(sessions),
        {"config_findings": frame.verify_user_config()},
        _verify_terminal(),
        _verify_installed_hooks(args.stable_python, args.state_home),
        _verify_frame_hooks(frame),
        _verify_frame_environment(frame),
        _verify_clients(frame),
        _verify_unmanaged(frame),
        _verify_conversation_processes(frame, sessions),
        _verify_half_built(frame),
        _verify_open_errors(store, sessions),
        _verify_dead_sockets(frame),
        _verify_orphans(),
    ]
    # A flat merge, with one exception: `incomplete` is the only key more than one
    # check writes, because any of them can report that it could not run, so those
    # lists are concatenated rather than the last one winning.
    checks: dict[str, Any] = {"incomplete": []}
    for block in blocks:
        checks["incomplete"] = checks["incomplete"] + block.get("incomplete", [])
        checks.update({k: v for k, v in block.items() if k != "incomplete"})
    tmux = shutil.which("tmux")
    return {
        "ok": tmux is not None
        and not any(checks[key] for key in _VERIFY_OK_FINDINGS),
        "protocol_version": PROTOCOL_VERSION,
        "schema_version": SCHEMA_VERSION,
        "package_version": __version__,
        "tmux": tmux,
        "state_home": str(store.home),
        "workspace_key": store.workspace_key,
        "sessions": len(sessions),
        **checks,
        "drivers": {
            driver_id: registry.get(driver_id).detect().__dict__
            for driver_id in registry.ids()
        },
    }


def cmd_workspace_map(args: argparse.Namespace) -> dict[str, Any] | str:
    mapper = WorkspaceMap(state_home(args.state_home))
    if args.format == "json":
        return mapper.build(
            root=args.root,
            workspace=args.workspace,
            archived=args.archived,
        )
    return mapper.render(
        root=args.root,
        workspace=args.workspace,
        archived=args.archived,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hive-ide",
        description=(
            "Repository-scoped tmux IDE for Codex, Claude, Antigravity, and "
            "terminal sessions."
        ),
        epilog=(
            "Examples:\n"
            "  hive-ide open\n"
            "  hive-ide create --driver=claude --name='API work'\n"
            "  hive-ide adopt --driver=codex\n"
            "  hive-ide chat\n"
            "  hive-ide plan --focus\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--state-home",
        help="Override the XDG state directory that stores IDE session records.",
    )
    parser.add_argument(
        "--config",
        help="Read package settings from this JSON config file.",
    )
    parser.add_argument(
        "--workspace-key",
        help="Workspace identity. Defaults to the current directory.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress the final JSON result for TUI side-effect commands.",
    )
    sub = parser.add_subparsers(
        dest="command",
        required=True,
        metavar="COMMAND",
        title="commands",
    )

    command_help = {
        "pane-lease": "Borrow a PLAN pane until a command exits.",
        "pane-release": "Release a pane lease with its owner token.",
        "pane-status": "List pane leases and supervisor liveness.",
        "pane-focus": "Focus this session's leased pane, if any.",
        "capabilities": "Print protocol, version, and supported features.",
        "create": "Create a session, optionally adopting a known conversation.",
        "adopt": "List or import existing Claude/Codex conversations for this directory.",
        "list": "List active sessions for the workspace.",
        "show": "Show one session record.",
        "archive": "Archive an active session and close its window.",
        "resume": "Restore an archived session and repair its window.",
        "rename": "Rename a session without changing its immutable ID.",
        "current": "Show the current session selected by ID or environment.",
        "plan": "Open the current session's plan pane.",
        "plan-popup": "Open a popup editor on the current plan or its task area.",
        "scratchpad": "Open the current plan's human-owned Scratchpad popup.",
        "chat": "Focus or resume the current session's agent pane.",
        "sleep": "Stop the current session's agent while keeping it in the active list.",
        "wake": "Resume a sleeping session's conversation with a one-shot prompt.",
        "plan-set": "Attach, change, or clear a session plan.",
        "attach-conversation": "Attach a driver conversation ID to an existing session.",
        "driver-rename": "Send the IDE display name into a supported live driver pane.",
        "label": "Set or clear one short label on a session.",
        "working-dir-set": "Move a session to an existing working directory.",
        "force-rebuild": "Force replace one tmux window from its session record.",
        "relayout": "Reapply or adopt the tmux frame geometry.",
        "purge": "Permanently remove a session and all package state for it.",
        "status-event": "Record agent activity for hooks.",
        "clear-error": "Clear a recorded session error.",
        "repair": "Validate sessions and safely heal broken records/windows.",
        "snapshot": "Inspect live tmux frame state.",
        "switch-driver": "Switch a session between configured drivers.",
        "source-set": "Pin one session to stable, dev, or an explicit source.",
        "open": "Open the tmux IDE, bootstrapping a TERM session if needed.",
        "skill-install": "Install the packaged agent skill definition.",
        "environment-setup": "Install stable/dev Python environments.",
        "hook-setup": "Install shell/agent hooks used by the IDE.",
        "verify": "Verify package, drivers, hooks, source, and frame health.",
        "reap": "Kill leftover frame processes nothing can reach (dry run unless --apply).",
        "activate": "Install this version's hooks on frames already running (after an upgrade).",
        "version": "Print package, protocol, schema, and interpreter versions.",
        "map": "Show local IDE workspaces and their sessions.",
        "monitor": "Show live Hive IDE agent/sidebar memory by session.",
    }
    sub.metavar = "{" + ",".join(command_help) + "}"

    def command(name: str, **kwargs):
        summary = command_help[name]
        return sub.add_parser(
            name,
            help=summary,
            description=summary,
            formatter_class=argparse.ArgumentDefaultsHelpFormatter,
            **kwargs,
        )

    create = command("create")
    create.add_argument("--name")
    create.add_argument("--driver")
    create.add_argument("--working-dir")
    create.add_argument("--plan")
    create.add_argument("--source")
    create.add_argument("--adopt", action="store_true")
    create.add_argument("--reference")
    create.add_argument("--prompt")
    create.set_defaults(handler=cmd_create)

    adopt = command("adopt")
    adopt.add_argument("--driver", default="claude")
    adopt.add_argument("--working-dir")
    adopt.add_argument("--plan")
    adopt.add_argument("--source")
    adopt.add_argument("--reference")
    adopt.add_argument("--limit", type=int)
    adopt.add_argument("--dry-run", action="store_true")
    adopt.set_defaults(handler=cmd_adopt)

    listing = command("list", aliases=["ls"])
    listing.add_argument("--archived", action="store_true")
    listing.set_defaults(handler=cmd_list)

    show = command("show")
    show.add_argument("--session-id", required=True)
    show.add_argument("--archived", action="store_true")
    show.set_defaults(handler=cmd_show)

    archive = command("archive")
    archive.add_argument("--session-id", required=True)
    archive.add_argument("--tmux-socket")
    archive.set_defaults(handler=cmd_archive)

    resume = command("resume")
    resume.add_argument("--session-id", required=True)
    resume.add_argument("--tmux-socket")
    resume.set_defaults(handler=cmd_resume)

    rename = command("rename")
    rename.add_argument("--session-id", required=True)
    rename.add_argument("--name", required=True)
    rename.add_argument("--tmux-socket")
    rename.set_defaults(handler=cmd_rename)

    current = command("current")
    current.add_argument("--session-id")
    current.set_defaults(handler=cmd_current)

    current_plan = command("plan")
    current_plan.add_argument("--session-id")
    current_plan.add_argument("--tmux-socket")
    current_plan.add_argument("--focus", action="store_true")
    current_plan.add_argument(
        "--force", action="store_true",
        help=(
            "Revoke a live pane lease before replacing its content, and rebuild"
            " an already-open viewer instead of steering it."
        ),
    )
    current_plan.add_argument(
        "--no-editor", action="store_true",
        help=(
            "Never fall back to a blocking editor in this terminal. For a caller"
            " that cannot be blocked: without a plan pane the command reports"
            " `editor_refused` instead of opening one."
        ),
    )
    current_plan.set_defaults(handler=cmd_current_plan)

    plan_popup = command("plan-popup")
    plan_popup.add_argument("--session-id")
    plan_popup.add_argument("--tmux-socket")
    plan_popup.add_argument("--mode", choices=("plan", "tasks"), required=True)
    plan_popup.set_defaults(handler=cmd_plan_popup)

    scratchpad = command("scratchpad")
    scratchpad.add_argument("--session-id")
    scratchpad.add_argument("--tmux-socket")
    scratchpad.set_defaults(handler=cmd_scratchpad)

    current_chat = command("chat")
    current_chat.add_argument("--session-id")
    current_chat.add_argument("--tmux-socket")
    current_chat.add_argument(
        "--focus-only",
        action="store_true",
        help=(
            "Never start a driver in THIS terminal. The session's own agent"
            " pane is still relaunched when its driver has exited - that is"
            " what waking a sleeping session is, and it happens over tmux. For"
            " a caller whose terminal is not its own: the options modal's popup."
        ),
    )
    current_chat.set_defaults(handler=cmd_current_chat)

    sleep = command("sleep")
    sleep.add_argument("--session-id")
    sleep.add_argument("--tmux-socket")
    sleep.set_defaults(handler=cmd_sleep)

    wake = command("wake")
    wake.add_argument("--session", "--session-id", dest="session_id", required=True)
    wake.add_argument("--prompt", required=True)
    wake.add_argument("--tmux-socket")
    wake.set_defaults(handler=cmd_wake)

    driver_rename = command("driver-rename")
    driver_rename.add_argument("--session-id", required=True)
    driver_rename.add_argument("--name")
    driver_rename.add_argument("--tmux-socket")
    driver_rename.add_argument(
        "--force", action="store_true",
        help="Send to Codex even when it is not provably idle (may interrupt its turn).",
    )
    driver_rename.set_defaults(handler=cmd_driver_rename)

    label = command("label")
    label.add_argument("--session-id", "--session", dest="session_id", required=True)
    label.add_argument("--key", required=True)
    label.add_argument("--value")
    label.add_argument("--clear", action="store_true")
    label.set_defaults(handler=cmd_label)


    plan = command("plan-set")
    plan.add_argument("--session-id", required=True)
    plan.add_argument("--path")
    plan.add_argument("--active-task")
    plan.add_argument("--clear", action="store_true")
    plan.add_argument("--tmux-socket")
    plan.add_argument(
        "--force", action="store_true",
        help="Revoke a live pane lease before replacing its content.",
    )
    plan.add_argument(
        "--defer-pane", action="store_true",
        help="Link the plan even while the pane is leased, leaving the repaint "
             "to lease release. For a caller following a rename, not choosing a plan.",
    )
    plan.set_defaults(handler=cmd_plan_set)

    attach = command("attach-conversation")
    attach.add_argument("--session-id", required=True)
    attach.add_argument("--reference", required=True)
    attach.add_argument("--driver")
    attach.set_defaults(handler=cmd_attach_conversation)

    directory = command("working-dir-set")
    directory.add_argument("--session-id", required=True)
    directory.add_argument("--working-dir", required=True)
    directory.add_argument("--tmux-socket")
    directory.set_defaults(handler=cmd_working_dir_set)

    force_rebuild = command("force-rebuild")
    force_rebuild.add_argument("--session-id", required=True)
    force_rebuild.add_argument("--tmux-socket")
    force_rebuild.add_argument(
        "--force", action="store_true",
        help="Revoke a live pane lease before replacing its content.",
    )
    force_rebuild.set_defaults(handler=cmd_force_rebuild)

    relayout = command("relayout")
    relayout.add_argument("--tmux-socket")
    relayout.add_argument("--mode", choices=("snap", "adopt"), default="snap")
    relayout.set_defaults(handler=cmd_relayout)

    purge = command("purge")
    purge.add_argument("--session-id", required=True)
    purge.add_argument("--confirm", action="store_true")
    purge.add_argument("--tmux-socket")
    purge.set_defaults(handler=cmd_purge)

    status = command("status-event")
    status.add_argument("--session-id", required=True)
    status.add_argument("--state", choices=("working", "waiting", "idle"), required=True)
    status.add_argument("--driver", required=True)
    status.add_argument("--conversation-reference")
    status.add_argument("--subagents-running", type=int)
    status.set_defaults(handler=cmd_status_event)

    clear = command("clear-error")
    clear.add_argument("--session-id")
    clear.set_defaults(handler=cmd_clear_error)

    repair = command("repair")
    target = repair.add_mutually_exclusive_group()
    target.add_argument("--session-id")
    target.add_argument("--name")
    target.add_argument("--all", action="store_true")
    repair.add_argument("--dry-run", action="store_true")
    repair.add_argument("--tmux-socket")
    repair.add_argument(
        "--force", action="store_true",
        help="Revoke a live pane lease before replacing its content.",
    )
    repair.set_defaults(handler=cmd_repair)

    snapshot = command("snapshot")
    snapshot.add_argument("--tmux-socket", default="hive-ide")
    snapshot.set_defaults(handler=cmd_snapshot)

    switch = command("switch-driver")
    switch.add_argument("--session-id", required=True)
    switch.add_argument("--driver", required=True)
    switch.add_argument("--tmux-socket")
    switch.add_argument("--handoff", action="store_true")
    switch.set_defaults(handler=cmd_switch_driver)

    source = command("source-set")
    source.add_argument("--session-id", required=True)
    source.add_argument("--source", required=True)
    source.add_argument("--tmux-socket")
    source.set_defaults(handler=cmd_source_set)

    open_command = command("open")
    open_command.add_argument("--no-attach", action="store_true")
    open_command.add_argument("--tmux-socket")
    open_command.add_argument("--name")
    open_command.add_argument("--driver")
    open_command.add_argument("--working-dir")
    open_command.add_argument("--plan")
    open_command.add_argument("--source")
    open_command.set_defaults(handler=cmd_open)

    skill = command("skill-install")
    skill.add_argument("--target")
    skill.set_defaults(handler=cmd_skill_install)

    environments = command("environment-setup")
    environments.add_argument("--environment-home")
    environments.add_argument("--stable-spec", default="hive-ide")
    environments.add_argument("--dev-checkout")
    environments.set_defaults(handler=cmd_environment_setup)

    hooks = command("hook-setup")
    hooks.add_argument("--apply", action="store_true")
    hooks.add_argument("--home")
    hooks.add_argument("--stable-python")
    hooks.set_defaults(handler=cmd_hook_setup)

    reap = command("reap")
    reap.add_argument("--apply", action="store_true",
                      help="actually signal the orphans; omit to preview them")
    reap.set_defaults(handler=cmd_reap)

    activate = command("activate")
    activate.add_argument(
        "--all",
        action="store_true",
        help="every workspace on this machine, not just this one — what a release runs",
    )
    activate.set_defaults(handler=cmd_activate)

    verify = command("verify")
    verify.add_argument("--stable-python")
    verify.set_defaults(handler=cmd_verify)

    workspace = command("map")
    workspace.add_argument(
        "--root",
        help="Only show workspaces below this local directory.",
    )
    workspace.add_argument(
        "--workspace",
        help="Only show one exact workspace path.",
    )
    workspace.add_argument(
        "--archived",
        action="store_true",
        help="Include archived sessions below each workspace.",
    )
    workspace.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format.",
    )
    workspace.set_defaults(handler=cmd_workspace_map)

    monitor = command("monitor", aliases=["top"])
    monitor.add_argument(
        "--workspace",
        action="store_true",
        help="Limit to the current workspace instead of all local Hive IDE processes.",
    )
    monitor.set_defaults(handler=cmd_monitor)

    lease = command("pane-lease")
    lease.add_argument("--session-id", required=True)
    lease.add_argument("--role", choices=("plan",), required=True)
    lease.add_argument("--title", required=True)
    lease.add_argument("--cwd")
    lease.add_argument("--owner-label")
    lease.add_argument("--tmux-socket")
    lease.add_argument("argv", nargs=argparse.REMAINDER)
    lease.set_defaults(handler=cmd_pane_lease)

    release = command("pane-release")
    release.add_argument("--lease", required=True)
    release.add_argument("--token", required=True)
    release.add_argument("--tmux-socket")
    release.set_defaults(handler=cmd_pane_release)

    status = command("pane-status")
    status.add_argument("--session-id")
    status.set_defaults(handler=cmd_pane_status)

    focus_lease = command("pane-focus")
    focus_lease.add_argument("--session-id")
    focus_lease.add_argument("--tmux-socket")
    focus_lease.set_defaults(handler=cmd_pane_focus)

    capabilities = command("capabilities")
    capabilities.set_defaults(handler=lambda _args: {
        "protocol_version": PROTOCOL_VERSION, "version": __version__,
        "features": [
            "pane-lease",
            "plan-set-defer-pane",
            "labels",
            "launch-prompt",
            "turn-sequencing",
            "driver-rename-guard",
            "wake-prompt",
        ],
    })

    version = command("version")
    version.set_defaults(
        handler=lambda _args: {
            "package_version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "schema_version": SCHEMA_VERSION,
            "interpreter": sys.executable,
        }
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    # Settle $TERM before anything here can reach tmux. tmux refuses to run at
    # all under a terminal it cannot drive, so one hostile value takes down a
    # whole frame rather than degrading one session; macOS hands exactly such a
    # value to every ssh login (see `terminal`). Doing it ONCE here covers every
    # tmux this process spawns, the `execvp` attach included, instead of each of
    # the twenty-odd call sites remembering to.
    terminal.normalize_environment()
    parser = build_parser()
    try:
        raw_argv = list(argv) if argv is not None else sys.argv[1:]
        boundary = raw_argv.index("--") if "--" in raw_argv else len(raw_argv)
        options, remainder = raw_argv[:boundary], raw_argv[boundary:]
        if "--quiet" in options[1:]:
            raw_argv = [
                "--quiet",
                *[item for item in options if item != "--quiet"],
                *remainder,
            ]
        args = parser.parse_args(raw_argv)
        if args.command in WORKSPACE_MUTATIONS:
            store, _ = _context(args)
            with store.mutation_lock():
                result = args.handler(args)
        else:
            result = args.handler(args)
        if not args.quiet and args.command not in QUIET_SUCCESS_COMMANDS:
            print(result if isinstance(result, str) else _json(result))
        elif not args.quiet and isinstance(result, dict) and result.get("say"):
            print(result["say"])
        return 0
    except CommandOutcome as exc:
        print(_json(exc.payload))
        return exc.exit_code
    except LeaseError as exc:
        print(_json(exc.payload))
        return 2
    except HiveIdeError as exc:
        print(f"hive-ide: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
