#!/usr/bin/env python3
"""Agent hook receiver for sidebar status and activity.

Installed into the agent CLIs' own hook config by `ide setup` and invoked by them
on turn boundaries:

    python3 -m hive_ide.hook --state-home <state-home> --state <state> --driver <agent>

Payload: claude sends its hook JSON on **stdin**; codex's `notify` passes it as a
single **argv** JSON string. Both carry `cwd` and a session/thread id.

The join is by **immutable session id**, not cwd or display name. The frame exports
`HIVE_IDE_WORKSPACE_KEY` / `HIVE_IDE_SESSION_ID` into the agent pane, and hooks
inherit the agent's environment.

Inheriting is the weakness: an environment can be carried by a process that is not
the pane it came from. Codex runs every TUI's commands and hooks as children of one
shared `app-server --managed-daemon`, which keeps the environment of whichever pane
first started it, so every Codex session's events can arrive wearing that one pane's
identity. The **conversation reference** does not have that problem — it is carried
per event and minted by the agent — so it outranks the environment: an event for a
conversation some session already owns is routed to that owner, in whatever
workspace it lives, and a new conversation whose recorded origin lies outside the
named session's workspace is refused rather than claimed.

Two writes per turn: the sidebar's status file (the dot), and the matching ide
session's `last_active` + `agents.resume_ids[<agent>]`. The id arrives here
first-hand, so `open` can resume the exact conversation instead of guessing the
newest one for the cwd; `last_active` is stamped here because a turn IS the
activity the sidebar's relative time and its activity sort both claim to show.
An agent running outside an ide session matches nothing and writes only the
status file.

Stdlib only, fail-open, and fast: a hook must never slow down or break the agent,
so every error is swallowed and we always exit 0.
"""
from __future__ import annotations

import json
import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from .agents import AgentResumeState
from .pane_lease import process_is_ancestor
from .config import configured_registry, load_config
from .conversation import ConversationGuard
from .paths import config_path
from .python_cmd import PythonCommand
from .store import StateStore, utc_now
from .turns import TurnSequence


class IdeHook:
    """Parse an agent hook payload and stamp the ide session's state."""

    STATES = ("working", "waiting", "idle")
    ACTIVITIES = ("compacting", "clear")
    # Exported into the agent pane by `_build_window` (tmux `-e`). Hooks inherit the
    # agent's environment, so these arrive for free — no payload field needed.
    ENV_WORKSPACE = "HIVE_IDE_WORKSPACE_KEY"
    ENV_SESSION_ID = "HIVE_IDE_SESSION_ID"
    ENV_STATE_HOME = "HIVE_IDE_STATE_HOME"
    ENV_TMUX_SOCKET = "HIVE_IDE_TMUX_SOCKET"
    ENV_CONFIG = "HIVE_IDE_CONFIG"

    @staticmethod
    def _payload(args: list[str]) -> dict:
        """codex `notify` passes JSON as argv; claude sends it on stdin."""
        for raw in args:
            if raw.strip().startswith("{"):
                try:
                    return json.loads(raw)
                except ValueError:
                    pass
        if not sys.stdin.isatty():
            try:
                return json.loads(sys.stdin.read() or "{}")
            except (OSError, ValueError):
                return {}
        return {}

    @staticmethod
    def _tmux_server_matches_marker(socket: str) -> bool:
        """Is this process attached to the tmux server named by the IDE marker?

        `$TMUX` is `<socket-path>,<pid>,<session>`. A pane id like `%5` is only
        unique WITHIN one tmux server, and every IDE workspace runs its own server
        (`hive-ide-next-<hash>`). So a `TMUX_PANE` inherited from a different
        server's pane names a real-but-unrelated window here, and resolving it
        would attribute the event to another workspace's session. Treat a pane id
        as addressable only when the server it came from is the marker's server.
        """
        tmux = os.environ.get("TMUX")
        if not tmux:
            return False
        socket_path = tmux.split(",", 1)[0]
        return bool(socket_path) and os.path.basename(socket_path) == socket

    @staticmethod
    def _inherited_verdict(pane_pid: str) -> bool | None:
        """Is this process wearing a `TMUX_PANE` it did not get by running in it?

        `HIVE_IDE_*` and `TMUX_PANE` are exported into an agent pane and inherited
        by everything started there — including a process that OUTLIVES the turn
        that started it and then serves other panes. `claude daemon run --origin
        transient`, spawned once from one agent pane, hosts conversations for
        others; every hook fired under it arrives wearing the spawning pane's
        identity, and because that identity includes `TMUX_PANE` on the marker's
        own server, the window-option lookup CONFIRMS the wrong session instead of
        correcting it. Both defences agree, and both are wrong.

        The pane itself is the discriminator: a hook really running in that pane is
        a descendant of the pane's process. One that is not has the pane id only
        because something handed it down.

        True inherited, False genuinely ours, None cannot tell — no pane id, a tmux
        that will not answer, or a process tree that could not be walked. None is
        never "inherited": it is the case for relayed hops and tests, where the
        previous behaviour has to stand.
        """
        try:
            observed = int(pane_pid.strip())
        except (AttributeError, ValueError):
            return None
        ours = process_is_ancestor(observed, os.getpid())
        return None if ours is None else not ours

    @staticmethod
    def _ide_context_from_environment(
        *, relayed: bool = False
    ) -> tuple[str | None, str | None, bool | None]:
        """Resolve the IDE workspace/session for a hook event.

        New agent panes inherit explicit `HIVE_IDE_*` variables from the frame, but
        tmux also has a session-level environment that can stay pinned to the first
        window created in that server. When the IDE tmux socket marker is present
        AND the pane id is addressable on that server, the tagged tmux window is the
        authority. Otherwise, explicit environment values are trusted so tests,
        relayed writes, and one-off invocations running under an unrelated outer
        tmux pane are not misdirected. This keeps `/clear` and restarted-in-place
        chats attached to the visible IDE session without rebuilding the pane.

        A relayed event never rediscovers: `_relay` already resolved identity on the
        originating hop and passes it explicitly. The relayed hop runs under
        `tmux run-shell` on the IDE server, where the server's own environment can
        carry an unrelated `TMUX_PANE`; rediscovering there lets that stale pane
        override the identity the relay was told to write.
        """
        workspace = os.environ.get(IdeHook.ENV_WORKSPACE)
        session_id = os.environ.get(IdeHook.ENV_SESSION_ID)
        if relayed:
            return workspace, session_id, None
        pane = os.environ.get("TMUX_PANE")
        socket = os.environ.get(IdeHook.ENV_TMUX_SOCKET)
        if workspace and session_id and not socket:
            return workspace, session_id, None
        inherited: bool | None = None
        if pane and (not socket or IdeHook._tmux_server_matches_marker(socket)):
            try:
                result = subprocess.run(
                    [
                        "tmux",
                        *(["-L", socket] if socket else []),
                        "display-message",
                        "-p",
                        "-t",
                        pane,
                        "#{@hive_ide_workspace_key}\t#{@hive_ide_session_id}"
                    "\t#{pane_pid}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                )
            except (OSError, subprocess.SubprocessError):
                result = None
            if result is not None and result.returncode == 0:
                fields = result.stdout.strip().split("\t")
                observed_workspace = fields[0] if fields else ""
                observed_session_id = fields[1] if len(fields) > 1 else ""
                # Asked in the SAME round-trip as the window options, so telling a
                # pane we are really in from one whose id we only inherited costs
                # no extra tmux call on a hook that must not slow the agent down.
                # The server-match check above covers it too: a pane id from
                # another server names a real-but-unrelated pane here, whose pid
                # is nobody's ancestor and would read as inherited.
                if len(fields) > 2:
                    inherited = IdeHook._inherited_verdict(fields[2])
                if observed_workspace and observed_session_id:
                    return observed_workspace, observed_session_id, inherited
                workspace = workspace or observed_workspace or None
                session_id = session_id or observed_session_id or None
        return workspace, session_id, inherited

    @staticmethod
    def main(argv: list[str] | None = None) -> int:
        args = argv if argv is not None else sys.argv[1:]
        if "--state-home" in args:
            return IdeHook._protocol_main(args)
        return 0  # fail-open for obsolete invocations

    @staticmethod
    def _protocol_main(args: list[str]) -> int:
        """Protocol-v1 receiver. Hooks are machine-global and always fail open."""
        try:
            parser = argparse.ArgumentParser(add_help=False)
            parser.add_argument("--state-home", required=True)
            action = parser.add_mutually_exclusive_group(required=True)
            action.add_argument("--state", choices=IdeHook.STATES)
            action.add_argument("--activity", choices=IdeHook.ACTIVITIES)
            action.add_argument("--subagent", choices=("start", "stop"))
            parser.add_argument("--driver", required=True)
            parser.add_argument("--relayed", action="store_true")
            # Set by `_relay` on the originating hop. The receiving hop cannot
            # work the answer out for itself: it runs on the IDE tmux server, not
            # in the pane, so its own ancestry says nothing about the event's.
            parser.add_argument("--identity-inherited", action="store_true")
            parser.add_argument("payload", nargs="?")
            parsed = parser.parse_args(args)
            workspace, session_id, inherited = (
                IdeHook._ide_context_from_environment(relayed=parsed.relayed)
            )
            if parsed.relayed:
                # The originating hop took the verdict where ancestry could still
                # be read and passed it down; this hop runs under `tmux run-shell`
                # on the IDE server, where the only pane it can see is the
                # server's own.
                inherited = parsed.identity_inherited or None
            if not workspace or not session_id:
                return 0
            payload = {}
            if not parsed.activity:
                payload_args = [parsed.payload] if parsed.payload else []
                payload = IdeHook._payload(payload_args)
            if not parsed.relayed and os.environ.get(IdeHook.ENV_TMUX_SOCKET):
                if IdeHook._relay(
                    parsed, workspace, session_id, payload, inherited=inherited
                ):
                    return 0
            store = StateStore(parsed.state_home, workspace)
            with store.mutation_lock():
                record = store.find_session(session_id)
                if record is None:
                    return 0
                if parsed.activity:
                    if parsed.activity == "clear":
                        store.delete("activity", session_id)
                    else:
                        store.write(
                            "activity",
                            session_id,
                            {
                                "schema_version": 1,
                                "session_id": session_id,
                                "workspace_key": store.workspace_key,
                                "kind": parsed.activity,
                                "state": "running",
                                "label": "Compacting context",
                                "observed_at": utc_now(),
                            },
                    )
                    return 0
                if parsed.subagent:
                    IdeHook._write_subagent_status(
                        store,
                        session_id,
                        parsed.driver,
                        parsed.subagent,
                        payload,
                    )
                    return 0

            registry = configured_registry(load_config(config_path()), plugins=True)
            driver = registry.get(parsed.driver)
            event = driver.translate_status(payload, parsed.state)
            if event is None:
                return 0
            reference = event.get("conversation_reference")
            status = {
                "schema_version": 1,
                "session_id": session_id,
                "workspace_key": store.workspace_key,
                "state": event["state"],
                "driver": parsed.driver,
                "conversation_reference": reference,
                "observed_at": utc_now(),
            }
            subagents_running = IdeHook._subagents_running(payload)
            if subagents_running is not None:
                status["subagents"] = {"running": subagents_running}
                status["subagents_running"] = subagents_running
            store, session_id, refused = IdeHook._retarget_by_conversation(
                store,
                parsed,
                session_id,
                reference,
                driver,
                inherited=inherited,
            )
            if refused:
                return 0
            status["session_id"] = session_id
            status["workspace_key"] = store.workspace_key
            with store.mutation_lock():
                record = store.find_session(session_id)
                if record is None:
                    return 0
                try:
                    previous = store.read("status", session_id)
                except Exception:
                    previous = None
                status["turns"] = TurnSequence.advance(
                    previous,
                    driver=parsed.driver,
                    event=TurnSequence.event_name(payload, parsed.state),
                    payload=payload,
                    observed_at=status["observed_at"],
                )
                store.write("status", session_id, status)
                record["last_active"] = status["observed_at"]
                current_driver = record.get("driver") or {}
                agents = AgentResumeState(record)
                current_driver_matches = current_driver.get("id") == parsed.driver
                owner = (
                    store.find_conversation_owner(
                        driver_id=parsed.driver,
                        reference=reference,
                        exclude_session_id=session_id,
                    )
                    if reference
                    else None
                )
                reference_available = owner is None
                proven = reference_available and ConversationGuard(
                    store, registry=registry
                ).had_a_turn(
                    parsed.driver,
                    reference,
                    working_dir=str(record.get("working_dir") or ""),
                    payload=payload,
                    state=parsed.state,
                )
                taken = reference_available and agents.remember(
                    parsed.driver, reference, proven=proven
                )
                if taken and current_driver_matches:
                    agents.mark_active(parsed.driver)
                # The launch is NOT re-rendered here. `resolve()` is the only
                # renderer, so rendering from an event rebuilds the command out
                # of whatever config THIS process resolved — which is how a
                # wrapper selected with `--config` got replaced by the bundled
                # driver, how a `codex` launch that resumes by name got reset,
                # and how a prompt ended up delivered to the previous
                # conversation. Six review rounds found six faces of it.
                #
                # The reference is what an event observes, and `resume_ids` is
                # where an observation belongs. The launch is rendered at launch
                # time, by `prepare_agent_launch`, which is the only moment the
                # session's own drivers are known.
                store.write("sessions", session_id, record)
        except BaseException:
            pass
        return 0


    @staticmethod
    def _retarget_by_conversation(
        store: StateStore,
        parsed: argparse.Namespace,
        session_id: str,
        reference: str | None,
        driver: Any,
        inherited: bool | None = None,
    ) -> tuple[StateStore, str, bool]:
        """Trust the conversation over the environment it arrived in.

        A hook's `HIVE_IDE_*` identity can be INHERITED rather than observed. Codex
        runs every TUI's commands and hooks as children of one shared
        `codex app-server --managed-daemon`, which keeps the environment of
        whichever pane first started it — so every Codex session's events arrive
        wearing that one pane's identity, in that one pane's workspace.

        A conversation reference does not have that problem: it is carried per
        event and minted by the agent itself. So:

        - If some session already owns this conversation, that session IS the
          target, in whatever workspace it lives. An inherited identity cannot
          steal an established conversation or divert its activity.
        - If nobody owns it, the conversation is new, and only its recorded origin
          can place it. When the agent records one and it falls outside both the
          candidate session's workspace and its working_dir, refuse: a skipped
          event is recoverable,
          a conversation claimed by the wrong session is not.
        - When the origin is unknown, leave the event alone. Unknown is not a
          verdict, and the drivers that record nothing never had this problem.

        Returns the store and session to write through, plus whether to refuse.
        """
        if not reference:
            return store, session_id, False
        owner = store.find_conversation_owner(
            driver_id=parsed.driver, reference=reference, exclude_session_id=None
        )
        if owner is not None:
            if owner.get("id") == session_id:
                return store, session_id, False
            owner_workspace = owner.get("workspace_key")
            if not isinstance(owner_workspace, str) or not owner_workspace:
                return store, session_id, False
            if owner_workspace != store.workspace_key:
                store = StateStore(parsed.state_home, owner_workspace)
            return store, str(owner["id"]), False
        if inherited:
            # Nobody owns this conversation, and the only thing naming a session
            # for it is an identity this process was HANDED rather than observed.
            # Claiming on that is how one pane's session collects another's
            # chats. An owned conversation was already routed above, so what is
            # refused here is a claim, never an established session's activity.
            return store, session_id, True
        probe = getattr(driver, "conversation_origin", None)
        origin = probe(reference) if callable(probe) else None
        if not origin:
            return store, session_id, False
        record = store.find_session(session_id)
        if record is None:
            return store, session_id, False
        # A session's working_dir need not lie under its workspace (a workspace
        # can host a session rooted elsewhere), and codex records that working_dir
        # as the origin. So the conversation is this session's if it started
        # under either root.
        origin_path = Path(origin).resolve()
        for root in (store.workspace_key, record.get("working_dir")):
            if not isinstance(root, str) or not root:
                continue
            try:
                origin_path.relative_to(Path(root).resolve())
            except ValueError:
                continue
            return store, session_id, False
        return store, session_id, True

    @staticmethod
    def _write_subagent_status(
        store: StateStore,
        session_id: str,
        driver: str,
        action: str,
        payload: dict,
    ) -> None:
        status = store.read("status", session_id) or {}
        subagents = status.get("subagents") if isinstance(status.get("subagents"), dict) else {}
        ids = subagents.get("ids") or []
        active = {value for value in ids if isinstance(value, str) and value}
        anonymous = subagents.get("anonymous_running")
        anonymous_running = anonymous if isinstance(anonymous, int) and anonymous > 0 else 0
        agent_id = payload.get("agent_id")
        if action == "start":
            if isinstance(agent_id, str) and agent_id:
                active.add(agent_id)
            else:
                anonymous_running += 1
        else:
            if isinstance(agent_id, str) and agent_id:
                active.discard(agent_id)
            else:
                anonymous_running = max(0, anonymous_running - 1)
        running = len(active) + anonymous_running
        observed_at = utc_now()
        subagent_status: dict[str, object] = {
            "running": running,
            "ids": sorted(active),
        }
        if anonymous_running:
            subagent_status["anonymous_running"] = anonymous_running
        document = {
            **status,
            "schema_version": 1,
            "session_id": session_id,
            "workspace_key": store.workspace_key,
            "state": status.get("state") or ("working" if running else "waiting"),
            "driver": driver,
            "observed_at": observed_at,
            "subagents": subagent_status,
            "subagents_running": running,
        }
        store.write("status", session_id, document)
        record = store.find_session(session_id)
        if record is not None:
            record["last_active"] = observed_at
            store.write("sessions", session_id, record)

    @staticmethod
    def _subagents_running(payload: dict) -> int | None:
        """Best-effort generic extraction for host/agent hook payloads.

        The package stays host-neutral: it does not know how a given agent names its
        internal workers. Hooks that can observe them may send either
        `subagents_running` or `subagents.running`, and the sidebar consumes the
        normalized status field.
        """
        candidates: list[object] = [payload.get("subagents_running")]
        subagents = payload.get("subagents")
        if isinstance(subagents, dict):
            candidates.append(subagents.get("running"))
        for value in candidates:
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return max(0, value)
            if isinstance(value, str) and value.isdigit():
                return max(0, int(value))
        return None

    @staticmethod
    def _relay(
        parsed: argparse.Namespace,
        workspace: str,
        session_id: str,
        payload: dict,
        *,
        inherited: bool | None = None,
    ) -> bool:
        """Ask the IDE tmux server to perform the write outside the agent sandbox."""
        socket = os.environ.get(IdeHook.ENV_TMUX_SOCKET)
        if not socket:
            return False
        action = (
            ["--subagent", parsed.subagent]
            if parsed.subagent
            else (
                ["--activity", parsed.activity]
                if parsed.activity
                else ["--state", parsed.state]
            )
        )
        env = [
            f"{IdeHook.ENV_WORKSPACE}={workspace}",
            f"{IdeHook.ENV_SESSION_ID}={session_id}",
            f"{IdeHook.ENV_STATE_HOME}={parsed.state_home}",
        ]
        if config := os.environ.get(IdeHook.ENV_CONFIG):
            env.append(f"{IdeHook.ENV_CONFIG}={config}")
        command = shlex.join(
            [
                "env",
                *env,
                *PythonCommand.module_argv(
                    "hook",
                    [
                        "--state-home",
                        parsed.state_home,
                        *action,
                        "--driver",
                        parsed.driver,
                        "--relayed",
                        *(["--identity-inherited"] if inherited else []),
                        json.dumps(payload, separators=(",", ":")),
                    ],
                    python=sys.executable,
                ),
            ]
        )
        try:
            result = subprocess.run(
                ["tmux", "-L", socket, "run-shell", "-b", command],
                capture_output=True,
                text=True,
            )
        except BaseException:
            return False
        return result.returncode == 0


if __name__ == "__main__":
    raise SystemExit(IdeHook.main())
