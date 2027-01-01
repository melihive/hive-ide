"""tmux frame construction and repair."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import PROTOCOL_VERSION, SCHEMA_VERSION, __version__
from .config import DEFAULT_KEYS, _editor_argv as resolve_editor_argv
from .config import configured_registry, load_config
from .agents import AgentResumeState
from .conversation import ConversationGuard
from .drivers import (
    LAUNCH_FRESH,
    LAUNCH_RESUME,
    LAUNCH_UNKNOWN,
    DriverRegistry,
    conversation_ids_in,
    rendered_destination,
)
from .errors import (
    CommandOutcome,
    HeldConversationError,
    HiveIdeError,
    UsageError,
)
from .holders import ConversationHolders
from .layout import IdeLayout
from .paths import config_path
from .pane_lease import LeaseStore, PaneLeases, serialized
from .python_cmd import PythonCommand
from .socket_gc import SocketReaper
from .source import inspect_interpreter
from .store import StateStore, utc_now


#: An attach is its own destination: it joins a conversation already running in
#: the background, and carries no argv of its own to put a prompt in.
LAUNCH_ATTACH = "attach"


@dataclass(frozen=True)
class LaunchTarget:
    """The command a launch will run, and where that command will land.

    Transient by construction — built at the execution boundary and passed down,
    never written to a record. A persisted copy would be read back after the
    process table had moved on, which is the staleness this type exists to end.
    """

    kind: Literal["resume", "attach", "fresh", "unknown"]
    driver_id: str | None
    #: The conversation the command joins. Set only for `resume` and `attach`,
    #: and always the FULL reference — `attach` passes a short form of it on the
    #: command line, but ownership and holders are asked about the conversation.
    reference: str | None
    #: The reference the stored command CARRIES, set only where the destination
    #: is unknown. A command this installation cannot interpret may still
    #: plainly contain a conversation id — a record rendered by an older version
    #: of the same driver definition does — and a command that carries the id can
    #: reach it. Not a destination, and never a claim.
    carried: str | None
    argv: tuple[str, ...]
    #: Every conversation id the STORED command names, set only where the
    #: destination could not be established. A command this installation cannot
    #: interpret may name a conversation beside the one it carries — a
    #: `resume_argv` with an id baked in renders `claude --resume B <A>`, which
    #: resumes B and reads A as a prompt — and a guard that asks only about the
    #: one the record carries never asks who is on B.
    #:
    #: Read from the stored argv, never from the rendered command, and only for
    #: an unestablished destination. Both bounds are there to keep user data out
    #: of refusal evidence: the frame appends the one-shot prompt to the rendered
    #: argv, so a prompt that is itself a conversation id would otherwise refuse
    #: a launch that merely QUOTES one, and a session display name equal to an id
    #: would refuse an ordinary fresh `claude --name <id>` that provably starts a
    #: new conversation.
    named: tuple[str, ...] = ()

    def carries_a_prompt(self) -> bool:
        """Can a one-shot prompt ride on this command? Not on an attach."""
        return self.kind != LAUNCH_ATTACH

    def collides_with(self) -> tuple[str, ...]:
        """Every conversation a collision guard must ask about, the one this
        launch is ABOUT first.

        The established destination where there is one. Where there is none
        because the command cannot be interpreted, what it carries — refusing on
        that is what this package has always done, and for the common case of a
        record rendered by an older version of the driver definition it is right.
        A command known to be FRESH carries nothing for a guard to act on, which
        is the refusal this removes: an ordinary new `claude` was refused because
        some other process held a reference the launch would not have resumed.

        Then every OTHER conversation the command names, sorted so a refusal is
        the same one twice. Plural because one command can name two: the primary
        is the conversation the launch is about and the one a refusal should
        mention first, and the rest are reachable all the same.
        """
        primary = self.reference or self.carried
        ordered = [primary] if primary else []
        ordered.extend(sorted(set(self.named) - {primary}))
        return tuple(ordered)


class Frame:
    PANE_ROLES = ("sidebar", "agent", "plan")
    SIDEBAR_W = IdeLayout.SIDEBAR_W
    PLAN_W = IdeLayout.PLAN_W
    AGENT_PREF = IdeLayout.AGENT_PREF
    SIDEBAR_ZOOM_MAX = IdeLayout.mobile_threshold()
    DEPENDED_OPTIONS = ("mouse", "prefix", "focus-events")
    USER_CONFS = (".tmux.conf", ".config/tmux/tmux.conf")
    PLUS_LINE_EDITORS = {
        "micro",
        "vim",
        "nvim",
        "vi",
        "view",
        "gvim",
        "nano",
        "emacs",
        "emacsclient",
    }
    # The plan pane is a viewer, so its editor is launched read-only AND with its
    # own mouse handling off. An editor that grabs the mouse (micro asks for
    # any-event tracking, mode 1003) owns every motion over the pane, so a drag
    # becomes its selection instead of tmux's and the pane stops being copyable
    # or scrollable the way every other pane is. Leaving the mouse to tmux keeps
    # click-to-focus, drag-to-copy, and the wheel binding below.
    PLAN_PANE_VIEWER_FLAGS = {
        "micro": ["-readonly", "true", "-mouse", "false"],
        "vim": ["-R", "-c", "set mouse="],
        "nvim": ["-R", "-c", "set mouse="],
        "vi": ["-R", "-c", "set mouse="],
        "gvim": ["-R", "-c", "set mouse="],
    }
    INTERACTIVE_ENV_UNSET = ("NO_COLOR",)
    #: Dropped from the SERVER's global environment, not from a pane's command —
    #: deliberately NOT `INTERACTIVE_ENV_UNSET`, which `_interactive_command`
    #: prefixes to every pane as `unset ...` and where these two would break the
    #: panes that are entitled to them.
    #:
    #: A frame launched from inside another tmux inherits that server's `TMUX`
    #: and `TMUX_PANE` into its own global environment, and tmux hands the global
    #: environment to every job it spawns. Measured on tmux 3.8
    #: (`temp/scripts/probe-popup-env.sh`): tmux sets `TMUX` itself for a job, so
    #: a stale one never reaches a popup — but it sets NO `TMUX_PANE`, so a
    #: `display-popup` and a `run-shell` take the inherited one and every caller
    #: identity check on that frame reads it as the pane it is in. When that
    #: stale id happens to name a real pane of THIS server, `pane_is_caller`
    #: answers True about a pane the caller has nothing to do with, and every
    #: guard that protects the caller's own pane refuses to touch it. Reported
    #: from a Mac on 2026-12-09, where the frame was launched inside a long-lived
    #: nursery session: the options modal's "plan pane" drew the plan into the
    #: popup instead, because the inherited `%5` was that window's plan pane.
    #: `TMUX` is dropped with it for the record rather than the defect: tmux
    #: overrides it, but leaving a foreign server named in this one's environment
    #: invites the same reasoning error from the next reader.
    FRAME_ENV_UNSET = ("NO_COLOR", "TMUX", "TMUX_PANE")
    #: What `wake` must see in a pane's start command before it signals that pane.
    #: A keep-alive WITHOUT the trap below dies on SIGUSR1 — the default action —
    #: and takes its pane with it; if that was the last pane, the session goes too
    #: (reproduced on tmux 3.8: panes 1 -> 0, session GONE). Installing new hooks
    #: does NOT replace a command already running in a pane, so after an upgrade
    #: every live frame is still running the old untrapped loop. This marker is the
    #: only thing standing between `wake` and killing it.
    SIDEBAR_WAKE_MARKER = "HIVE_IDE_SIDEBAR_WAKEABLE=1"
    #: The hidden-window backstop, not the activation path. The hook wakes the loop
    #: in 4–5 ms, so this only has to cover a MISSED hook and can be long. At one
    #: second it cost four processes per hidden window per second: 276 process
    #: creations a second across 43 windows, measured idle, so that 42 of them could
    #: learn they were still hidden.
    SIDEBAR_NAP_SECONDS = 30
    #: The retry after the renderer exits while its window is STILL current, which
    #: is a designed path rather than a crash: `sidebar` deliberately exits when the
    #: installed package version changes so the wrapper restarts it on fresh code.
    #: Napping the full backstop there would leave a VISIBLE sidebar stale through
    #: every upgrade, which is the regression the reverted 15 s backoff shipped.
    SIDEBAR_RETRY_SECONDS = 1
    SHELL_COMMANDS = {"sh", "bash", "fish", "zsh"}

    def __init__(
        self,
        store: StateStore,
        *,
        socket: str | None = None,
        config_file: str | Path | None = None,
    ):
        self.store = store
        #: The config this frame reconciles launches with. A command invoked with
        #: `--config` selects one that no other process can discover, and a
        #: reconcile resolving the default instead would re-render a launch from
        #: the bundled drivers — replacing a wrapper the user explicitly chose.
        #: None means "resolve it the way every other process does".
        self.config_file = config_file
        self.settings = store.read_path(store.config_snapshot_path()) or {}
        saved_tmux = self.settings.get("tmux") or {}
        self.socket = (
            socket
            or saved_tmux.get("socket")
            or f"hive-ide-{store.workspace_hash[:8]}"
        )
        #: The `TMUX_TMPDIR` this frame's server lives under, when its snapshot
        #: pinned one. Read from STATE, never from the ambient environment: a
        #: process that does not know the directory looks in `/tmp`, fails to
        #: connect, and a failed probe must never read as "no frame exists".
        #: Absent (every frame built before this) means tmux's own default, so an
        #: already-running server keeps the address it was started on.
        self.socket_tmpdir = saved_tmux.get("socket_tmpdir") or None
        self.target = f"hive-ide-{store.workspace_hash[:8]}"
        self.python = sys.executable
        # None means no open has planned its launch order yet, which is NOT the
        # same as a plan with nothing in it: an unplanned frame plans on demand,
        # a planned-and-empty one has decided there is nothing to stagger.
        self._launch_plan: dict[str, float] | None = None

    def _ide_conf(self) -> Path | None:
        """Copy the user's tmux config while disabling continuum for this server."""
        source = next(
            (
                path
                for relative in self.USER_CONFS
                if (path := Path.home() / relative).is_file()
            ),
            None,
        )
        if source is None:
            return None
        output = self.store.workspace_dir / "ide.conf"
        try:
            original = source.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise UsageError(f"Could not read tmux config {source}: {exc}") from exc
        lines = [
            f"# Generated by hive-ide from {source}; do not edit.",
            "# tmux-continuum restore and autosave are disabled for this server only.",
            "",
        ]
        save_disabled = False
        for line in original:
            if re.match(r"^\s*set\b.*@continuum-restore", line):
                lines.extend(
                    [f"# [hive-ide] was: {line.strip()}", "set -g @continuum-restore 'off'"]
                )
            elif re.match(r"^\s*set\b.*@continuum-save-interval", line):
                lines.append(f"# [hive-ide] was: {line.strip()}")
            else:
                if re.match(r"^\s*run\b.*tpm", line) and not save_disabled:
                    lines.append(
                        "set -g @continuum-save-interval '0' # hive-ide never autosaves"
                    )
                    save_disabled = True
                lines.append(line)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return output

    def tmux(
        self,
        args: list[str],
        *,
        clean_start: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run tmux on this frame's socket.

        `timeout` bounds probes made while holding the workspace lock; a timed-out
        call comes back as a failed result (returncode 124), never an exception,
        so callers' existing failure handling covers a wedged server.
        """
        generated = self._ide_conf() if clean_start else None
        config = ["-f", str(generated)] if generated else []
        argv = ["tmux", "-L", self.socket, *config, *args]
        # tmux resolves `-L <name>` under `TMUX_TMPDIR`, so a pinned frame has to
        # pass it on EVERY call. Without it the same `-L` name means a different
        # socket path, and the symptom is not an error but a second, empty server.
        env = None
        if self.socket_tmpdir:
            self._ensure_socket_tmpdir()
            env = {**os.environ, "TMUX_TMPDIR": self.socket_tmpdir}
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, env=env
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                argv, 124, stdout="", stderr=f"tmux timed out after {timeout}s"
            )

    def tmux_on(
        self,
        socket: str,
        args: list[str],
        *,
        tmpdir: str | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run tmux against ANOTHER socket in this frame's socket directory.

        Repair has to question a server that is not the live frame's — a retired
        one still holding a session's conversation — and the first safe question
        to ask it is whether anyone is attached.

        `tmpdir` is that server's OWN socket directory, and passing it is not
        optional: a `-L` name resolves under `TMUX_TMPDIR`, so asking in the live
        frame's directory answers about a different server of the same name, or
        about an empty one this very call just brought into being. A retired
        frame predating the pinned socket directory lives in `/tmp` while the
        live one does not, which is exactly the case this has to reach
        (cross-model review, 2026-11-17). Without `tmpdir` the frame's own
        directory is used, which is right only for the frame's own socket.
        """
        env = None
        root = tmpdir if tmpdir is not None else self.socket_tmpdir
        if root:
            if tmpdir is None:
                self._ensure_socket_tmpdir()
            env = {**os.environ, "TMUX_TMPDIR": root}
        argv = ["tmux", "-L", socket, *args]
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, env=env
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                argv, 124, stdout="", stderr=f"tmux timed out after {timeout}s"
            )

    def _ensure_socket_tmpdir(self) -> None:
        """Create the pinned socket directory, private, once per frame.

        tmux creates the `tmux-<uid>` directory INSIDE `TMUX_TMPDIR` but not
        `TMUX_TMPDIR` itself, so a pinned frame whose directory does not exist
        cannot start a server at all. Found by the test that asserts the socket
        lands where the frame says: nothing in the package was creating it.

        0700 because a socket anyone can reach is a tmux server anyone can drive.
        A failure is left to tmux to report rather than silently falling back to
        the default directory — a fallback would put the server at an address the
        rest of this frame is not looking at, which is the one outcome worth
        avoiding more than a clear error.
        """
        if getattr(self, "_socket_tmpdir_ready", False) or not self.socket_tmpdir:
            return
        try:
            Path(self.socket_tmpdir).mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError:
            pass
        self._socket_tmpdir_ready = True

    def require_tmux(self) -> None:
        if shutil.which("tmux") is None:
            raise UsageError("tmux is required but was not found on PATH.")
        handshake = subprocess.run(
            PythonCommand.cli_argv(["version"], python=self.python),
            capture_output=True,
            text=True,
        )
        if handshake.returncode != 0:
            raise UsageError(
                "The selected Python interpreter cannot import hive_ide. Install the "
                "package into that environment."
            )

    def exists(self) -> bool:
        return self.tmux(["has-session", "-t", self.target]).returncode == 0

    def tmux_sessions(self) -> list[dict[str, Any]]:
        """Every tmux session on this frame's socket, newest first."""
        result = self.tmux(
            [
                "list-sessions",
                "-F",
                "#{session_name}\t#{session_created}\t#{session_attached}\t"
                "#{session_windows}",
            ]
        )
        if result.returncode != 0:
            return []
        rows: list[dict[str, Any]] = []
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 4:
                continue
            name, created, attached, windows = (f.strip() for f in fields)
            rows.append(
                {
                    "name": name,
                    "created_epoch": int(created) if created.isdigit() else None,
                    "attached": attached == "1",
                    "windows": int(windows) if windows.isdigit() else None,
                }
            )
        rows.sort(key=lambda r: r["created_epoch"] or 0, reverse=True)
        return rows

    def half_built_windows(self) -> list[dict[str, Any]] | None:
        """Windows on this frame that a build began and never finished.

        A frame window has three panes, each tagged with its role. ONE pane with no
        role tag is a build that created the window and then aborted before tagging
        it — and because nothing maps a session to an untagged window, such a window
        can never be selected from the sidebar. So it is invisible except as
        clutter, while its sidebar keep-alive re-probes tmux once a second forever.
        Fourteen accumulated for a single session on 2026-10-22, when a launch
        refusal raised mid-build; `build` now tears its own window down, so these
        are either residue from before that fix or a new abort worth knowing about.

        Scoped to this frame's OWN session rather than the whole socket: an
        unmanaged session sharing the socket legitimately has untagged one-pane
        windows, and reporting those would make this finding noise.

        Returns [] for "scanned, none found" and **None** for "could not scan" —
        three states, not two. Collapsing the scan failure into an empty list let
        `verify` report a confidently healthy frame on a check that never ran, which
        is the whole reason `incomplete` exists.
        """
        if not self.exists():
            return []
        result = self.tmux(
            [
                "list-panes",
                "-s",
                "-t",
                self.target,
                "-F",
                "#{window_id}\t#{window_name}\t#{@hive_ide_pane}",
            ]
        )
        if result.returncode != 0:
            return None             # could not look; not the same as nothing there
        panes: dict[str, list[tuple[str, str]]] = {}
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 3:
                continue
            window, name, role = (f.strip() for f in fields)
            panes.setdefault(window, []).append((name, role))
        out = [
            {"window": window, "name": rows[0][0]}
            for window, rows in panes.items()
            if len(rows) == 1 and not rows[0][1]
        ]
        return sorted(out, key=lambda row: row["window"])

    def unmanaged_sessions(self) -> list[dict[str, Any]]:
        """Sessions on this socket that are not this frame.

        A frame owns exactly one tmux session, so anything else sharing its socket
        is something nobody is tracking. One host was found carrying two `_preheat`
        sessions eight days after they were created — unattached, one shell window,
        no ide hooks. A warm-up session is not meant to outlive its warm-up, and it
        is what keeps an otherwise-idle server alive long enough to accumulate the
        duplicate clients that reflow windows and, on the `select` backend macOS
        forces tmux onto, can spin a core.

        Reported rather than reaped on purpose: nothing in this package creates a
        `_preheat` session — it appears on no branch, in no tag, and in no installed
        copy — so there is no producer to guard against and no safe general rule for
        killing someone else's tmux session. Naming it is the durable part.
        """
        return [s for s in self.tmux_sessions() if s["name"] != self.target]

    def windows(self) -> dict[str, str]:
        # No `exists()` probe first. `list-windows` already answers it: tmux
        # exits non-zero both when the server is absent ("error connecting to
        # <socket>") and when the session is missing ("can't find session"), and
        # zero only when it is there — so the probe cost a second subprocess per
        # call to learn what the call itself reports. `windows()` runs 239 times
        # in one warm `open`, which made this the single most repeated redundant
        # process in a launch.
        #
        # Behaviour is unchanged: a failed listing already returned {} below, so
        # absence and failure collapse exactly as they did before. That
        # collapsing is itself a known weakness — a transient failure reads as
        # "no window", and a caller that builds on absence would build a
        # duplicate — but it predates this change and is ACCEPTED DEBT, owned
        # by nobody on purpose. The observation-model rebuild that would have
        # answered it at every call site at once was dropped on 2026-11-14: the
        # warm-open programme it belonged to finished, and a repair-framework
        # rewrite could not earn its migration and race-testing cost for the
        # ~1.2s of spawn overhead left. If an incident ever demonstrates this,
        # the fix is a narrow correctness change at the affected call site, not
        # a revived performance programme. Recorded under "Accepted debt" in the
        # hive-ide package plan.
        # The shipped contract: `{}` for both answers. Every caller but
        # `role_panes` still reads it, so it still collapses them here; the one
        # caller that must tell them apart asks `_windows_observed` directly.
        observed = self._windows_observed()
        return {} if observed is None else observed

    def _windows_observed(self) -> dict[str, str] | None:
        """`windows()`, with the failure kept separate from the empty answer.

        `None` means `list-windows` could not be read at all - no server, or a
        session tmux would not resolve. `{}` means tmux answered and this frame
        has no tagged window. Only `role_panes` reads this, and only when its
        own fast listing has already failed: everything else keeps the collapsed
        answer it was written against.
        """
        result = self.tmux(
            [
                "list-windows",
                "-t",
                self.target,
                "-F",
                "#{@hive_ide_session_id}\t#{window_id}",
            ]
        )
        if result.returncode != 0:
            return None
        rows: dict[str, str] = {}
        for line in result.stdout.splitlines():
            session_id, _, window_id = line.partition("\t")
            if session_id:
                rows[session_id] = window_id
        return rows

    def role_panes(self, session_id: str) -> dict[str, str] | None:
        """Role -> pane id for the session's window.

        `{}` means the window is absent or carries no tagged panes. `None` means the
        panes could not be observed; callers must treat that as unknown and never
        destroy anything on the strength of it.

        ONE tmux call on the happy path, not two. This used to list every window
        in the frame just to turn a session id into a window id, then list that
        window's panes -- 141 times in a warm `open`, so 282 of its subprocesses
        were this method alone. `list-panes -s` lists the whole session's panes at
        once, and a pane resolves its own window's `@hive_ide_session_id` through
        tmux's option hierarchy, so the single listing answers both questions.

        The target is `={target}:`, NOT a bare session name. `-s` makes tmux list
        the session of whatever `-t` resolves to, but it still resolves `-t` as a
        WINDOW target first -- so a bare name matches a window of that name in
        whatever session tmux considers current, and lists THAT session's panes.
        Reproduced on tmux 3.8: with a decoy session holding a window named like
        this frame's session, the bare form returned the decoy's panes. A
        successful listing of the wrong session reads as "no roles here", which
        licenses a rebuild of a perfectly healthy window. `=` forces an exact
        name match and the trailing `:` forces a session target, which is what
        `list-windows` has always done.

        ONE WINDOW, even when two carry the same tag. Listing the session at once
        means panes arrive with no window identity unless the format carries it,
        and merging them would report a window as having roles that live in some
        OTHER window -- masking a missing pane during repair and aiming mutations
        at the wrong window. So panes are grouped by window and only the selected
        window's roles are returned. The selection is the last tagged window in
        listing order, which is the one `windows()` keeps when it collapses
        duplicates into a single mapping; both commands walk the session's
        windows in the same order.

        NO SEMANTIC CHANGE: a failed listing falls back to the two calls this
        method used to make, rather than inventing an answer from one failure.
        tmux exits non-zero both when the window is genuinely gone and when it
        could not be looked at, and those two want opposite outcomes -- absence
        licenses a rebuild, unknown must defer -- so a single failed listing
        cannot tell them apart. The old path could: `windows()` reports absence,
        and the per-window pane listing reports unknown. Collapsing them is a
        real weakness, but it is the SHIPPED one, and this method deliberately
        does not invent a better answer for itself while a dozen other call
        sites keep the old one. It is accepted debt rather than assigned work:
        the rebuild that would have answered it everywhere at once was dropped
        on 2026-11-14 as not worth its cost, so an incident -- not a hunch --
        reopens it, narrowly, where it bites. The fallback costs its two calls
        only when the fast path has already failed.

        REOPENED 2026-12-14, narrowly and here only: when the fallback's own
        `list-windows` also fails, `has-session` decides. A frame that is not
        there stays ABSENT, because the lease-restore path depends on that; a
        frame that is there and could not be listed is now `None` rather than
        `{}`. `windows()` is unchanged for every other caller. The remaining
        collapse is real and smaller: a SUCCESSFUL `list-windows` that names no
        window for this session is still read as absence, which it is.
        """
        if not session_id:
            return {}
        result = self.tmux(
            [
                "list-panes",
                "-s",
                "-t",
                f"={self.target}:",
                "-F",
                "#{@hive_ide_session_id}\t#{window_id}\t#{pane_active}\t#{@hive_ide_pane}\t#{pane_id}",
            ]
        )
        if result.returncode != 0:
            # The narrow fix the docstring above asks for, taken 2026-12-14 at
            # the one call site that bites: when BOTH listings fail, there is no
            # evidence of absence anywhere, and `{}` was handing callers a
            # verdict - `current_plan` refuses on it, `current_chat`'s
            # focus-only path refuses on it, and a rebuild reads it as "every
            # role is missing". `windows()` keeps its collapsed contract for
            # everyone else.
            observed = self._windows_observed()
            if observed is None:
                # BOTH listings failed, which is two different situations with
                # opposite answers, so the server itself settles which one.
                #
                # A frame that is NOT there is genuinely absent, and that answer
                # is load-bearing: a persisted plan lease outlives the tmux
                # server, and on the next run `PaneLeases.restore()` reaches its
                # reconstruction path only through `{}`. Answering unknown there
                # raises `pane_unobservable` (503) even with `force=True`, and
                # the session can never be repaired - the incident
                # `test_a_stopped_server_is_absence_not_unknown` was written for.
                #
                # A frame that IS there, whose listings both failed, observed no
                # absence at all. That is the hole this reopens: `windows()`
                # collapses its own failure into `{}`, so a live window nobody
                # could read was reported as a window with nothing in it.
                return {} if not self.exists() else None
            window_id = observed.get(session_id)
            if not window_id:
                return {}
            return self._role_panes_in_window(window_id)
        by_window: dict[str, dict[str, str]] = {}
        selected: str | None = None
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 5:
                continue
            pane_session, window_id, active, role, pane_id = fields
            if not window_id:
                continue
            # The tag is read from the window's ACTIVE pane only. `@name` in a
            # pane's format context resolves pane -> window -> session, so a
            # pane-local override is visible here but NOT to `list-windows`,
            # whose context is the window and its active pane. Taking any pane's
            # tag therefore lets an inactive pane in some other window claim the
            # session, and the two lookups then disagree about which window owns
            # it -- aiming an agent or plan mutation at a window nobody selected.
            # Reproduced on tmux 3.8. Nothing in this package writes a pane-local
            # session id, so this needs metadata from outside it.
            if active == "1" and pane_session == session_id:
                selected = window_id
            roles = by_window.setdefault(window_id, {})
            if role and pane_id:
                roles[role] = pane_id
        return by_window.get(selected, {}) if selected else {}

    # -- caller identity ---------------------------------------------------
    #
    # Three environment inputs describe where the calling process lives:
    # `TMUX_PANE` (the pane, set by tmux), `TMUX` (`<socket-path>,<pid>,<session>`,
    # set by tmux) and the IDE marker `HIVE_IDE_TMUX_SOCKET` (the `-L` name the
    # frame spawned the pane with). A pane id is unique only within one server, so
    # the pane means nothing until the server is known. Every verdict below is
    # tri-state and fails CLOSED: incomplete or self-contradictory evidence is
    # `None`, never "outside", because "outside" is what authorizes a kill.

    @staticmethod
    def caller_pane() -> str | None:
        """The tmux pane this process runs in, if any (`$TMUX_PANE`)."""
        return os.environ.get("TMUX_PANE") or None

    def socket_path(self) -> str:
        """The socket path `tmux -L <self.socket>` resolves to for this process.

        Resolved by `SocketReaper.default_directory`, so the two cannot drift.
        Every verdict below compares a real `$TMUX` against this, so a resolution
        that differs from tmux's own is not a cosmetic difference: it makes the
        caller's own server look foreign, and the guards then refuse the relaunch
        and defer the rebuild that a healthy pane is entitled to.
        """
        if self.socket_tmpdir:
            return str(
                Path(self.socket_tmpdir) / f"tmux-{os.getuid()}" / self.socket
            )
        return str(SocketReaper.default_directory() / self.socket)

    @staticmethod
    def tmux_var_socket_path(value: str | None) -> str | None:
        """The socket path from a well-formed `$TMUX` (`<abs-path>,<pid>,<session>`).

        Anything else — a missing field, a non-numeric pid or session, a relative
        or empty path — is malformed and yields None: malformed evidence is
        unknown, never a claim about which server the caller is on.
        """
        if not value:
            return None
        parts = value.split(",")
        if len(parts) != 3:
            return None
        path, pid, session = parts
        if not path or not os.path.isabs(path) or not pid.isdigit() or not session.isdigit():
            return None
        return path

    def _tmux_var_verdict(self) -> bool | None:
        """Does `$TMUX` name this server? `None` when absent or malformed."""
        return self.names_this_server(os.environ.get("TMUX"))

    def names_this_server(self, value: str | None) -> bool | None:
        """Does a `$TMUX`-shaped value name this server? `None` when unreadable.

        Takes the value rather than reading the environment, because `verify`
        asks the same question of the string the SERVER carries in its global
        environment, and two spellings of this comparison would drift.
        """
        path = self.tmux_var_socket_path(value)
        if path is None:
            return None
        expected = self.socket_path()
        if os.path.normpath(path) == os.path.normpath(expected):
            return True
        try:
            return os.path.realpath(path) == os.path.realpath(expected)
        except OSError:
            return None

    def caller_server(self) -> bool | None:
        """Is the caller on THIS frame's tmux server? Tri-state.

        `False` only when there is no tmux evidence at all (a plain terminal, a
        daemon) or when the marker and a well-formed `$TMUX` BOTH name a different
        server. `True` only when the evidence present agrees the caller is on this
        server. Anything else — a pane with no server evidence, a marker without
        `$TMUX` that names another server, a marker and `$TMUX` that disagree, a
        `$TMUX` that does not parse — is `None`.
        """
        pane = self.caller_pane()
        marker = os.environ.get("HIVE_IDE_TMUX_SOCKET") or None
        tmux = os.environ.get("TMUX") or None
        if not pane and not marker and not tmux:
            return False
        by_marker = (marker == self.socket) if marker else None
        by_tmux = self._tmux_var_verdict() if tmux else None
        if tmux and by_tmux is None:
            # Present but malformed: evidence that cannot be read is not evidence
            # of another server, and it leaves the marker unconfirmed.
            return None
        if by_marker is None and by_tmux is None:
            return None
        if by_marker is None:
            return True if by_tmux else None
        if by_tmux is None:
            return True if by_marker else None
        if by_marker and by_tmux:
            return True
        if not by_marker and not by_tmux:
            return False
        return None

    def pane_still_is(
        self, pane_id: str, *, role: str, session_id: str, tty: str
    ) -> bool:
        """Re-verify, in ONE round trip, that a pane is still what we resolved it to be.

        Used while a descriptor on `tty` is already open. Everything it checks can
        change between resolving a pane and writing to it: the pane can die (and the
        kernel re-issue its `/dev/pts/N` to someone else), `relayout --mode=adopt` runs
        on the same hook and can move the sidebar role to a different pane, and the
        window could have been rebuilt under a different session.

        One `display-message` rather than three calls, because this sits on the window
        switch path — the three-call version measured 144ms to a repainted sidebar
        against 88ms for this one.
        """
        result = self.tmux(
            [
                "display-message",
                "-p",
                "-t",
                pane_id,
                "#{pane_dead}\t#{pane_tty}\t#{@hive_ide_pane}\t#{@hive_ide_session_id}",
            ]
        )
        if result.returncode != 0:
            return False
        fields = result.stdout.strip().split("\t")
        if len(fields) != 4:
            return False
        dead, pane_tty, pane_role, pane_session = (f.strip() for f in fields)
        return (
            dead != "1"
            and pane_tty == tty
            and pane_role == role
            and pane_session == session_id
        )

    def pane_tty(self, pane_id: str) -> str:
        """A LIVE pane's tty device, or "" when tmux cannot say it is live.

        A process outside the pane can paint it by writing here: tmux owns the master
        side, so bytes written to the slave are rendered as that pane's own output.
        That is how a window switch repaints a sidebar WITHOUT respawning the pane,
        which would clear it and leave it blank until an interpreter started.

        Liveness is not a nicety, it is the whole safety of the mechanism. A pane kept
        after its process exited (`remain-on-exit`) still REPORTS its old tty, tmux has
        already closed that pty's master, and the kernel is free to hand the same
        `/dev/pts/N` to the next pane that opens one. Writing to the dead pane's
        reported path then paints a completely unrelated pane — reproduced on an
        isolated server during review, and it needs no race to happen. So a dead pane,
        a pane tmux will not describe, and a pane with no tty all return "", and the
        caller leaves the stale frame alone rather than guessing.
        """
        result = self.tmux(
            ["display-message", "-p", "-t", pane_id, "#{pane_dead}\t#{pane_tty}"]
        )
        if result.returncode != 0:
            return ""
        dead, _, tty = result.stdout.strip().partition("\t")
        if dead.strip() == "1":
            return ""
        tty = tty.strip()
        return tty if tty.startswith("/dev/") else ""

    def pane_is_caller(self, pane_id: str) -> bool | None:
        """Is `pane_id` the pane this process runs in? Tri-state.

        Destructive pane helpers act only on an exact `False`.

        The environment settles the negative answers; the affirmative one is
        corroborated against the kernel by `caller_in_pane`, because a claimed
        `$TMUX_PANE` can have been inherited from a terminal this process was
        never in.
        """
        server = self.caller_server()
        if server is False:
            return False
        pane = self.caller_pane()
        if not pane and server is True and self._tmux_var_verdict() is True:
            # tmux itself places us on this server and gave us no pane: tmux
            # exports `$TMUX_PANE` into every pane it creates, so a process on
            # this server without one is a popup, a `run-shell` or a hook — none
            # of which can BE the pane in question. Reading that as "cannot tell"
            # is what stopped the sidebar waking a sleeping agent, because the
            # options modal runs in a popup.
            #
            # `$TMUX` is required here, not just the marker. The marker is an
            # ordinary environment variable that a process can inherit from
            # somewhere else, so marker-only evidence stays unknown.
            #
            # The premise is tmux's OWN export, and a process can lose it: a
            # shell in the agent pane that unsets `$TMUX_PANE` while keeping
            # `$TMUX` reads exactly like a popup here, and this `False` is the
            # verdict that lets a helper respawn the pane that shell is sitting
            # in. So the kernel decides, and the environment's inference is not
            # used at all: a popup, a `run-shell` and a hook are all placed
            # ELSEWHERE by the same reading, which keeps their `False` - what is
            # removed is the firm refusal about the caller's own pane, and the
            # one it returned when the probe simply could not be read (review
            # reproduced a job on pipes inside the pane whose ancestry walk hit
            # the hop limit and got `False` about its own pane).
            #
            # A popup, a `run-shell` and a hook keep their `False`: the
            # readings place them in no pane of this server, and tmux's own
            # export is what turns that into a verdict. What defers now is the
            # one shape where that inference is unsafe AND actionable - the panes
            # listed, so the server is alive and a pane can be replaced, but the
            # process table would not read, so a job on pipes inside the pane
            # that lost `$TMUX_PANE` cannot be told from a popup.
            verdict, listed, walked = self._caller_pane_reading(pane_id)
            if verdict is not None:
                return verdict
            if listed and not walked:
                return None
            return False
        if server is True and not pane:
            # The environment could not settle this, but the kernel may. A caller
            # with a controlling terminal belonging to no pane of this server, and
            # no ancestor that is a pane's own process, is provably not in THIS
            # pane either. Without it an agent driving a release could never open
            # the supervisory board on the plan pane — seven consecutive runs
            # recorded that step skipped — because a marker without `$TMUX` and
            # without `$TMUX_PANE` reads as unknown and the guard rightly refuses
            # unknown.
            #
            # DELIBERATELY NARROW. Only when the server evidence AGREES this is
            # the server and the caller claims no pane at all:
            #   - a caller that claims a pane id stays unknown, because that id
            #     may be this very pane on a server we could not confirm;
            #   - conflicting server evidence (`$TMUX` and the marker naming
            #     different servers) stays unknown, because something is already
            #     misreporting and the kernel reading cannot say which.
            # Both cases have tests that predate this and assert deferral; the
            # fix does not get to overrule them by being newer.
            # Being in one pane is proof of not being in a different one, which
            # `caller_in_no_pane` cannot express: it answers False for "in SOME
            # pane", and that collapsed to unknown here - the reported
            # `pane_not_settled`, where a shell in the agent pane could not get a
            # verdict about the PLAN pane and the refresh was refused.
            verdict, listed, walked = self._caller_pane_reading(pane_id)
            if verdict is not None:
                return verdict
            # Unknown here is NOT handed on to `caller_in_no_pane`. That reading
            # takes its own listing and its own `ps`, and a transient failure in
            # the first pair followed by a success in the second can reach the
            # environment vote and answer True - a `False` verdict, licensing a
            # respawn, built on evidence this function already failed to read
            # (review). `caller_pane_verdict` returns an answer whenever the
            # readings worked, including the match-nothing case, so what is left
            # here is only the unreadable one.
            if listed and walked:
                # Read, and matched nothing. That is the shape `caller_in_no_pane`
                # is careful about and has a documented verdict for: a deferral
                # nobody can clear is a stalemate, and on 2026-11-22 it left a
                # window unrepairable from every terminal on the machine.
                return False if self.caller_in_no_pane() is True else None
            return None
        if server is None or not pane:
            return None
        if pane != pane_id:
            return False
        # The claim matches this pane — and a claim is all it is. `$TMUX_PANE` is
        # an ordinary environment variable, so the affirmative answer is the one
        # place this function still believed the environment about a pane it
        # could ask the kernel about. `caller_in_pane` confirms it or leaves it
        # unknown, never refutes it: unknown is as blocking as a `True` for
        # every destructive caller, so distrusting the claim takes no capability
        # away and grants none.
        return self.caller_in_pane(pane_id)

    def caller_in_pane(self, pane_id: str) -> bool | None:
        """Does the KERNEL place the caller in THIS pane? Tri-state.

        `pane_is_caller` had one witness for its affirmative answer: `$TMUX_PANE`.
        tmux does set that per pane, but it is an ordinary variable — a frame
        launched inside another tmux inherits the OUTER terminal's value and hands
        the same id to every job it starts, and when that id happens to name a
        real pane of this server the guard answers `True` about a pane the caller
        never touched. Clearing the inheritance removed the known source of a
        wrong id; this removes the trust, so the next source does not reopen it.

        Two questions the kernel can answer about one pane: is this pane's own
        process an ancestor of mine, and is this pane's terminal open on one of
        my own descriptors. Either one confirms the claim.

        **This function only ever CONFIRMS or defers — it never refutes.** The
        claim it is asked about already names this pane, so a refusal would be
        the verdict that licenses killing the pane, and the kernel readings
        available here cannot carry that weight: a caller using the pane through
        a nested pty, reparented out of the pane's ancestry, is attached to an
        inner terminal and holds the pane's only on a descriptor the `/proc`-less
        fallback scan may not reach — and that caller is in the pane. Codex
        reproduced both shapes against real ptys in review of the first version,
        which answered `False` for them.

        Deferring costs nothing this guard needs. Every destructive helper acts
        on an exact `False`, so an uncorroborated claim stays exactly as
        blocking as the `True` it replaces, and the id this exists to distrust
        is already absent from the frame's own jobs — the inheritance is cleared
        where it is set, so a job reaches the no-pane rule and its `False` the
        way a popup does. What is removed here is only the wrong `True`.
        """
        described = self.tmux(
            [
                "display-message",
                "-p",
                "-t",
                pane_id,
                "#{pane_dead}\t#{pane_pid}\t#{pane_tty}",
            ]
        )
        if described.returncode != 0:
            return None
        fields = described.stdout.strip().split("\t")
        if len(fields) != 3:
            return None
        dead, pid_field, pane_tty = (field.strip() for field in fields)
        if dead != "0":
            # An EXPLICIT live flag, not "not dead". A pane kept after its
            # process exited reports a tty tmux has already closed and the
            # kernel may have re-issued, and its root process is gone; an
            # unrecognised flag is a tmux we do not understand. Neither field
            # is evidence then, and there is nothing else on the row.
            return None
        pane_ttys = self._tty_names(pane_tty)
        # Our own descriptors first, and without needing the process table: they
        # cannot have been inherited from a pane we are not in, a detached child
        # keeps the pane's pty open while losing the pane from its ancestry, and
        # a helper can hold it on stderr alone. Asking for the ancestry first
        # would discard this evidence whenever `ps` failed or ran out of hops —
        # which is what an interactive caller in the agent pane has, and losing
        # it turns an ordinary `chat` there into a focus (Codex, round 1).
        if pane_ttys and (self._own_tty_names() & pane_ttys):
            return True
        ancestry = self.caller_ancestry()
        if ancestry is None:
            return None
        pids, tty = ancestry
        if pid_field.isdigit() and int(pid_field) in pids:
            return True
        # The nearest controlling terminal in the ancestry, compared in every
        # spelling (`pane_tty` says `/dev/ttys001`, `ps` says `s001`). A caller
        # attached to this pane's terminal is in it — and the comparison only
        # ever CONFIRMS here, so the macOS spelling that would never match costs
        # a deferral rather than a pane.
        if tty is not None and pane_ttys and (self._tty_names(tty) & pane_ttys):
            return True
        return None

    #: How far to walk the caller's ancestry before giving up. A process in a pane
    #: is a child of that pane's shell, usually within two or three hops; a long
    #: walk only adds chances to cross a reparent and read the wrong thing.
    CALLER_ANCESTRY_HOPS = 12

    def caller_ancestry(self) -> tuple[list[int], str | None] | None:
        """The caller's ancestor pids and the nearest controlling terminal.

        Read with `ps`, not `/proc`, because this package runs on macOS too.
        `None` when the process table cannot be read at all: unknown, never an
        empty answer.
        """
        pids: list[int] = []
        tty: str | None = None
        pid = os.getpid()
        reached_init = False
        for _hop in range(self.CALLER_ANCESTRY_HOPS):
            if pid <= 1:
                reached_init = True
                break
            pids.append(pid)
            try:
                out = subprocess.run(
                    ["ps", "-o", "ppid=,tty=", "-p", str(pid)],
                    capture_output=True, text=True, timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            fields = out.stdout.split()
            # EVERY incomplete walk is unknown, not a shorter answer. A nonzero
            # exit, empty output, a ppid that is not a number, or exhausting the
            # hop budget all leave ancestors unread — and `caller_outside_panes`
            # says "outside" partly BECAUSE no ancestor was a pane's process,
            # which is only meaningful if they were all seen. Review reproduced
            # pane_is_caller() answering False after a failed `ps`, which is the
            # verdict that lets a helper replace the caller's own pane. The
            # earlier version returned partial evidence for three of these four
            # paths; only the raised exception was covered.
            if out.returncode != 0 or not fields:
                return None
            if tty is None and len(fields) > 1 and fields[1] not in ("?", "-", "??"):
                tty = fields[1]
            if not fields[0].isdigit():
                return None
            pid = int(fields[0])
        if not reached_init:
            return None
        return pids, tty

    @staticmethod
    def _tty_names(value: str) -> set[str]:
        """Every spelling of one terminal, so two sources can be compared.

        `pane_tty` gives `/dev/pts/88` on Linux and `/dev/ttys001` on macOS, while
        `ps -o tty=` gives `pts/88` and `s001` for the same two. Comparing the raw
        strings would silently never match on macOS — and a comparison that can
        never match reads exactly like "the caller is somewhere else", which is the
        verdict that lets a destructive helper proceed.
        """
        name = value.strip()
        if not name:
            return set()
        short = name[5:] if name.startswith("/dev/") else name
        names = {name, short}
        if short.startswith("tty"):
            names.add(short[3:])
        else:
            names.add("tty" + short)
        return names

    def caller_outside_panes(self) -> bool | None:
        """Is the caller provably in NO pane of this server? Tri-state.

        The environment cannot settle this on its own: a marker is an ordinary
        variable that an unrelated process can inherit, which is why marker-only
        evidence stays unknown everywhere else in this file. The kernel's view
        cannot be inherited, so this asks it two independent questions — is any
        ancestor of mine the top process of a pane, and is the terminal I am
        attached to one of this server's panes.

        `True` needs a POSITIVE reading: the panes were listed, no ancestor is a
        pane's process, and a controlling terminal was found that belongs to none
        of them. No terminal anywhere in the ancestry is `None`, not `True` — a
        process that double-forked out of a pane looks exactly like that, and
        reading it as "outside" would let it replace the pane it is sitting in,
        which is the incident the caller guard exists for.
        """
        return self._pane_membership()[0]

    def caller_pane_verdict(self, pane_id: str) -> bool | None:
        """Does the KERNEL place the caller in this pane, or provably elsewhere?

        The verdict alone; `_caller_pane_reading` carries the second fact a
        caller may need, which is whether the readings happened at all.

        `caller_outside_panes` answers whether the caller is in any pane at all.
        This answers the question the guard actually asks, which that one cannot
        express: being in ONE pane is proof of not being in a DIFFERENT one. A
        shell in the agent pane asking about the plan pane got no verdict at all
        before, so refreshing the plan pane from it was refused.

        Every reading is one the kernel owns and a process cannot inherit
        wrongly - a pane's own process among the caller's ancestors, a pane's
        terminal on the caller's own descriptors, or a pane's terminal as the
        nearest controlling terminal in the ancestry - the same three
        `caller_in_pane` accepts for one pane.

        **A positive match is believed on its own; an EXCLUSION is not.** `True`
        needs only one reading to hit. `False` is the verdict that licenses
        killing a pane, so it additionally needs the reading about THIS pane to
        have been complete: its row present and explicitly live, and every one
        of our own descriptors examined. Review found both gaps - a pane kept by
        `remain-on-exit` reports a tty the kernel may have re-issued, and the
        macOS descriptor scan is bounded, so a caller holding this pane's
        terminal on a descriptor past the bound would read as elsewhere and have
        its own pane respawned.

        `None` whenever the panes would not list or the process table would not
        read: nothing observed, nothing concluded.
        """
        return self._caller_pane_reading(pane_id)[0]

    def _caller_pane_reading(
        self, pane_id: str
    ) -> tuple[bool | None, bool, bool]:
        """`(caller_pane_verdict, were the panes listed, was the tree walked)`.

        A `None` verdict has three different meanings to a caller deciding
        whether the environment may still speak, and they are not
        interchangeable:

        - the panes would not list: there is no server to read, and nothing on
          it to destroy either, so tmux's own export can still be reasoned from;
        - the panes listed but the process table would not read: this is the
          dangerous one. A job on pipes INSIDE a pane, which lost `$TMUX_PANE`
          and whose ancestry walk failed, is indistinguishable from a popup here
          - and the server is alive, so the `False` that inference produces is
          one a helper can act on. Review reproduced exactly that;
        - everything was read and matched nothing: the shape `caller_in_no_pane`
          has a documented verdict for.
        """
        listing = self.tmux(
            [
                "list-panes",
                "-a",
                "-F",
                "#{pane_id}\t#{pane_dead}\t#{pane_pid}\t#{pane_tty}",
            ]
        )
        if listing.returncode != 0:
            return None, False, False
        ancestry = self.caller_ancestry()
        if ancestry is None:
            return None, True, False
        pids, tty = ancestry
        held, descriptors_complete = self._own_ttys_with_completeness()
        nearest = self._tty_names(tty) if tty is not None else set()
        elsewhere = False
        target_readable = False
        for line in listing.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 4:
                continue
            row_id, dead, pane_pid, pane_tty = (field.strip() for field in fields)
            if not row_id:
                continue
            # An EXPLICIT live flag, as `caller_in_pane` requires of the same
            # fields: a pane kept after its process exited reports a tty tmux has
            # closed and the kernel may have re-issued, so a caller that happens
            # to hold that terminal now would match a pane it has never been in.
            if dead != "0":
                continue
            pane_ttys = self._tty_names(pane_tty)
            in_this_row = bool(
                (pane_pid.isdigit() and int(pane_pid) in pids)
                or (pane_ttys and (held & pane_ttys))
                or (pane_ttys and (nearest & pane_ttys))
            )
            if row_id == pane_id:
                if in_this_row:
                    return True, True, True
                target_readable = True
            elif in_this_row:
                elsewhere = True
        if elsewhere and target_readable and descriptors_complete:
            return False, True, True
        return None, True, True

    def _pane_membership(self) -> tuple[bool | None, bool]:
        """`(caller_outside_panes verdict, was the evidence readable at all)`.

        The two Nones this function used to return mean opposite things to a
        caller that wants to fall back on the environment:

        - the panes would not list, or the process table would not read: nothing
          was observed, so nothing may be concluded, and a caller inside a pane
          that cleared its tmux variables is indistinguishable from one outside;
        - everything WAS read, no ancestor is a pane's own process, and the only
          gap is a controlling terminal — which a process started by an agent
          harness or a systemd unit simply does not have.

        Only the second leaves room for the environment to decide. Keeping them
        apart is why `caller_in_no_pane` cannot license a rebuild on a caller
        whose `ps` merely failed (found in cross-model review of this change).
        """
        listing = self.tmux(
            ["list-panes", "-a", "-F", "#{pane_pid}\t#{pane_tty}"]
        )
        if listing.returncode != 0:
            return None, False
        pane_pids: set[int] = set()
        pane_ttys: set[str] = set()
        for line in listing.stdout.splitlines():
            pid, _, tty = line.partition("\t")
            if pid.strip().isdigit():
                pane_pids.add(int(pid.strip()))
            pane_ttys |= self._tty_names(tty)
        ancestry = self.caller_ancestry()
        if ancestry is None:
            return None, False
        pids, tty = ancestry
        if any(pid in pane_pids for pid in pids):
            return False, True
        # A process can be WRITING into a pane whatever its controlling terminal
        # says: a detached child keeps the pane's pty on its own descriptors
        # while losing the pane from its ancestry (reproduced in review with a
        # real pty and a double fork), and a helper can hold the pane on stderr
        # while its controlling terminal is something else entirely. Our own
        # descriptors are not inheritable evidence, so they always count.
        held = self._own_tty_names()
        if held & pane_ttys:
            return False, True
        if tty is None:
            return None, True
        return not (self._tty_names(tty) & pane_ttys), True

    #: How many of the caller's own descriptors to ask about. Far past the
    #: standard three, because a helper can hold a pane's pty on any of them,
    #: and small enough that the scan is a handful of failed syscalls.
    OWN_DESCRIPTOR_SCAN = 64

    def _own_tty_names(self) -> set[str]:
        """The terminals this process's own stdin/stdout/stderr are open on.

        `os.ttyname` asks the kernel about a descriptor we hold, so unlike an
        environment variable it cannot have been inherited from a pane we are
        not in — and unlike `lsof` it is stdlib and works on macOS too. An
        agent harness runs its commands on pipes, which is why this stays empty
        for the shape the no-tmux-variables rule exists for.

        Scanned as a RANGE, not just the standard three: review reproduced a
        helper with pipes on 0-2 and the pane's pty on fd 4, which the
        three-descriptor version read as outside. `os.ttyname` on a closed
        descriptor is a cheap `OSError`, and it needs no `/proc`, so the scan
        stays portable to macOS.
        """
        return self._own_ttys_with_completeness()[0]

    def _own_ttys_with_completeness(self) -> tuple[set[str], bool]:
        """`(_own_tty_names, was every descriptor examined)`.

        The bound matters to a caller that wants to RULE OUT a pane: a terminal
        held above it reads as not held, and "I do not hold this pane's tty" is
        half of "I am not in it". On Linux the list is complete; on macOS it is
        a bounded scan, and a verdict that needs completeness must defer there
        rather than exclude a pane on a reading that could have missed it.
        """
        complete = True
        try:
            descriptors = [int(name) for name in os.listdir("/proc/self/fd")]
        except (OSError, ValueError):
            complete = False
            # No `/proc` (macOS): fall back to a bounded scan. The bound is a
            # stated limit — a pane terminal held above it reads as outside —
            # and raising it costs an `lsof` dependency for a shape nothing in
            # this package produces.
            descriptors = list(range(self.OWN_DESCRIPTOR_SCAN))
        names: set[str] = set()
        for fd in descriptors:
            try:
                names |= self._tty_names(os.ttyname(fd))
            except (OSError, ValueError):
                continue
        return names, complete

    def caller_in_no_pane(self) -> bool | None:
        """Is the caller in NO pane of this server? Kernel first, environment last.

        `caller_outside_panes` asks the kernel and is believed whenever it can
        answer either way. When it cannot answer at all — the panes would not
        list, the process table would not read, nothing in the ancestry has a
        controlling terminal — the environment settles the one case it can:
        **tmux exports both `$TMUX` and `$TMUX_PANE` into every pane it creates**,
        so a caller carrying neither is in no pane of any server. The IDE socket
        marker cannot stand in for them; it is an ordinary variable that any
        descendant inherits, and it names a socket, never a pane.

        The environment only gets that vote when the kernel evidence was
        READ and merely silent (`_pane_membership`). If the panes would not
        list or the process table would not read, nothing was observed and this
        stays unknown.

        That last step is a verdict rather than a deferral because the inert
        outcome here is not safe. On 2026-11-22 a DJ DEV repair recorded
        `caller_pane: null` with `caller_in_window: null` twice, deferred as
        "caller location unknown", and told the user to re-run it from another
        pane or a plain terminal — which is where it already was. `force-rebuild`
        refuses on the same verdict, so no terminal on the machine could finish
        the rebuild, and the window stayed broken until the record was edited by
        hand. A deferral nobody can clear is a stalemate, not caution.

        A caller that strips its own environment inside a pane (`env -i`) is
        still caught, because the kernel reading answers `False` there — an
        ancestor is the pane's own process — and `False` is believed.
        """
        outside, readable = self._pane_membership()
        if outside is not None:
            return outside
        if not readable:
            # The panes or the process table could not be read. A caller sitting
            # in a pane with its tmux variables cleared looks exactly like one
            # outside, so the environment gets no vote here.
            return None
        if os.environ.get("TMUX") or self.caller_pane():
            return None
        return True

    def pane_ids(self, window_id: str) -> list[str] | None:
        """Every pane id in the window, or `None` when they cannot be observed."""
        result = self.tmux(["list-panes", "-t", window_id, "-F", "#{pane_id}"])
        if result.returncode != 0:
            return None
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def caller_location(self, window_id: str) -> bool | None:
        """Is the caller inside `window_id`? Tri-state.

        `False` is a verdict: the caller is provably outside — not in tmux at all,
        on a server that both the marker and `$TMUX` say is a different one, in a
        listed pane of some other window on this server, or carrying no pane id
        while `caller_in_no_pane` places it in no pane of this server at all. `True` is a verdict the
        other way. `None` covers everything that cannot be settled: partial or
        conflicting server evidence, a server match without a pane id, or a
        window whose panes could not be listed. A destructive caller treats `None`
        as "possibly inside".
        """
        server = self.caller_server()
        if server is False:
            return False
        caller = self.caller_pane()
        if not caller and self.caller_in_no_pane() is True:
            # No pane of this server holds us, so no window of it does either.
            # This also answers the marker-only caller that `caller_server`
            # leaves at `True`, which is the shape that deferred forever.
            return False
        if server is None or not caller:
            return None
        panes = self.pane_ids(window_id)
        if panes is None:
            return None
        return caller in panes

    def caller_in_window(self, window_id: str) -> bool:
        """True only when the caller pane is listed in `window_id` on this server."""
        return self.caller_location(window_id) is True

    def pane_hive_ide_env(self, pane_id: str) -> dict[str, str] | None:
        """The `HIVE_IDE_*` environment of the pane's own root process.

        The pane's identity is what tmux spawned it with: the `-e` values live in
        the environment of `#{pane_pid}`, the `sh -c` wrapper. Descendants are
        not evidence — an agent runs background jobs that drop or override
        `HIVE_IDE_SESSION_ID` for their own subprocesses, so a deeper process
        can both mask a genuine mismatch of the pane and fake one on a healthy
        pane. The root's environ is therefore the answer whenever it is
        readable, HIVE_IDE_ keys or not. Only when it cannot be read do the
        root's DIRECT children stand in, in pid order and never deeper: the
        first with an IDE key answers, else `{}` if any was readable.

        `{}` means an environment was read and carries no IDE identity. `None`
        means nothing could be observed: the pane's pid did not resolve, the
        pid is still the tmux server's pre-exec fork, or neither the root nor
        any direct child had a readable environment.

        The pre-exec fork matters: tmux forks the pane's process and only then
        execs the `sh -c` wrapper, so for a moment `#{pane_pid}` is a copy of
        the server whose environ is the SERVER's — a confident, wrong identity.
        The check runs before the read because exec is one-way: a pid that is
        no longer the server when checked cannot hand back the server's env.
        """
        pid = self.pane_pid(pane_id)
        if pid is None:
            return None
        if self._is_tmux_server(pid):
            return None
        root = self._process_env(pid)
        if root:
            return self._hive_ide_keys(root)
        readable = False
        for child in sorted(self._child_pids(pid)):
            env = self._process_env(child)
            if not env:
                continue
            readable = True
            identity = self._hive_ide_keys(env)
            if identity:
                return identity
        return {} if readable else None

    @staticmethod
    def _is_tmux_server(pid: int) -> bool:
        """Is `pid` a tmux server process (the server, or its pre-exec fork)?

        tmux renames its server to `tmux: server`: on Linux that is the
        `comm` (procfs), elsewhere the process title `ps` reports. Unreadable
        means the process is gone or unobservable; that is not the server, and
        the env read that follows reports unknown on its own.
        """
        if sys.platform.startswith("linux"):
            try:
                name = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8")
            except OSError:
                return False
            return name.strip().startswith("tmux: server")
        try:
            result = subprocess.run(
                ["ps", "-o", "comm=", "-o", "command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return "tmux: server" in result.stdout

    @staticmethod
    def _hive_ide_keys(env: dict[str, str]) -> dict[str, str]:
        return {key: value for key, value in env.items() if key.startswith("HIVE_IDE_")}

    @staticmethod
    def _child_pids(pid: int) -> list[int]:
        """Direct children of `pid`, unordered; `[]` when unreadable."""
        if sys.platform == "darwin":
            try:
                result = subprocess.run(
                    ["ps", "-axo", "pid=,ppid="], capture_output=True,
                    text=True, check=False, timeout=2,
                )
            except (OSError, subprocess.TimeoutExpired):
                return []
            if result.returncode:
                return []
            return [
                int(parts[0]) for line in result.stdout.splitlines()
                if len(parts := line.split()) == 2
                and all(part.isdigit() for part in parts) and int(parts[1]) == pid
            ]
        children = Path(f"/proc/{pid}/task/{pid}/children")
        try:
            return [
                int(item)
                for item in children.read_text(encoding="utf-8").split()
                if item.isdigit()
            ]
        except OSError:
            return []

    @staticmethod
    def _process_tree(pid: int) -> list[int]:
        if sys.platform == "darwin":
            # One snapshot per traversal, not one ps invocation per descendant.
            return sorted(ConversationHolders.descendants(pid, ConversationHolders.snapshot()))
        seen: set[int] = set()
        ordered: list[int] = []
        stack = [pid]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            ordered.append(current)
            stack.extend(Frame._child_pids(current))
        return ordered

    @staticmethod
    def _process_env(pid: int) -> dict[str, str]:
        if sys.platform == "darwin":
            from .darwin_env import process_environ

            raw = process_environ(pid)
        else:
            try:
                raw = Path(f"/proc/{pid}/environ").read_bytes()
            except OSError:
                return {}
        env: dict[str, str] = {}
        for item in raw.split(b"\0"):
            if b"=" not in item:
                continue
            key, value = item.split(b"=", 1)
            try:
                env[key.decode("utf-8")] = value.decode("utf-8", errors="replace")
            except UnicodeDecodeError:
                continue
        return env

    def _role_panes_in_window(self, window_id: str) -> dict[str, str] | None:
        result = self.tmux(
            [
                "list-panes",
                "-t",
                window_id,
                "-F",
                "#{@hive_ide_pane}\t#{pane_id}",
            ]
        )
        if result.returncode != 0:
            # Unobservable is not "no panes": a failed listing must never read as
            # "every role is missing" and license a rebuild.
            return None
        return {
            role: pane_id
            for line in result.stdout.splitlines()
            for role, _, pane_id in [line.partition("\t")]
            if role and pane_id
        }

    def _pane_rows(self, window_id: str) -> list[tuple[int, str, str]]:
        result = self.tmux(
            [
                "list-panes",
                "-t",
                window_id,
                "-F",
                "#{pane_index}\t#{pane_id}\t#{@hive_ide_pane}",
            ]
        )
        if result.returncode != 0:
            return []
        rows: list[tuple[int, str, str]] = []
        for line in result.stdout.splitlines():
            index, pane_id, role = (
                line.split("\t") if line.count("\t") == 2 else ("", "", "")
            )
            if index.isdigit() and pane_id:
                rows.append((int(index), pane_id, role))
        return rows

    def _order_role_panes(self, window_id: str) -> dict[str, str]:
        rows = self._pane_rows(window_id)
        roles = {role: pane_id for _, pane_id, role in rows if role}
        if set(self.PANE_ROLES) - set(roles):
            return roles
        for _ in range(len(self.PANE_ROLES)):
            changed = False
            rows = self._pane_rows(window_id)
            by_index = {index: (pane_id, role) for index, pane_id, role in rows}
            by_role = {role: index for index, _, role in rows if role}
            for index, role in enumerate(self.PANE_ROLES):
                current = by_index.get(index)
                if current and current[1] == role:
                    continue
                source_index = by_role.get(role)
                if source_index is None:
                    continue
                self.tmux(
                    [
                        "swap-pane",
                        "-d",
                        "-s",
                        f"{window_id}.{source_index}",
                        "-t",
                        f"{window_id}.{index}",
                    ]
                )
                changed = True
                break
            if not changed:
                break
        return self._role_panes_in_window(window_id) or {}

    def _module(
        self, module: str, args: list[str], *, interpreter: str | None = None
    ) -> str:
        return PythonCommand.module_command(
            module, args, python=interpreter or self.python
        )

    def _environment(
        self,
        record: dict[str, Any],
        *,
        role: str | None = None,
        gate: LaunchTarget | None = None,
    ) -> list[str]:
        source = record.get("source") or {}
        env = [
            "-e",
            f"HIVE_IDE_PROTOCOL_VERSION={PROTOCOL_VERSION}",
            "-e",
            f"HIVE_IDE_VERSION={__version__}",
            "-e",
            f"HIVE_IDE_STATE_HOME={self.store.home}",
            "-e",
            f"HIVE_IDE_WORKSPACE_KEY={self.store.workspace_key}",
            "-e",
            f"HIVE_IDE_TMUX_SOCKET={self.socket}",
            "-e",
            f"HIVE_IDE_SESSION_ID={record['id']}",
            "-e",
            f"HIVE_IDE_SESSION={record['name']}",
            "-e",
            f"HIVE_IDE_SOURCE={source.get('kind') or 'stable'}",
        ]
        if gate is not None:
            env.extend(self._gate_environment(record, gate))
        hive = (record.get("host") or {}).get("hive") or {}
        repo = hive.get("repo")
        if isinstance(repo, str) and repo:
            env.extend(["-e", f"HIVE_IDE_REPO={repo}"])
        legacy_skill = Path(self.store.workspace_key) / ".skills" / "hive-ide"
        if legacy_skill.is_dir():
            env.extend(["-e", f"HIVE_IDE_SKILL_DIR={legacy_skill}"])
        handoff = record.get("handoff")
        if isinstance(handoff, dict) and handoff:
            payload = json.dumps(handoff, separators=(",", ":"), sort_keys=True)
            env.extend(["-e", f"HIVE_IDE_HANDOFF_JSON={payload}"])
        if role:
            env.extend(["-e", f"HIVE_IDE_PANE_ROLE={role}", "-e", "HIVE_IDE_PANE_LEASE="])
        return env

    def _gate_environment(
        self, record: dict[str, Any], target: LaunchTarget
    ) -> list[str]:
        """What a queued launch tells the gate about itself.

        A staggered launch is `exec`ed many seconds after the frame chose its
        command, so the gate re-checks for a holder — and now for an owner — at
        the end of its wait. Asking the RECORD there asks about a session that
        may have moved on during the wait, while the command about to be
        `exec`ed has not, so the launch states itself here instead.

        It travels in the ENVIRONMENT, never as an argument: a session pinned to
        an older package source runs an older gate, whose parser exits 2 on a
        flag it has never seen — after the shell has already `exec`ed it, so the
        pane would close with no agent. An unknown environment variable is
        ignored instead, which is what makes this additive.

        Two variables, because two gates read them:

        `HIVE_IDE_LAUNCH_REFERENCE` is unchanged and stays byte-for-byte what
        every released gate already expects: the one conversation to ask about,
        EMPTY for an attach (an attach joins its own background host on purpose,
        and labelling it a resume to an older gate refused it against that very
        host) and empty for a launch that joins none. It is derived from
        `reference or carried` rather than from the first of `collides_with`, so
        a newly discovered second id never becomes the thing an older gate asks
        about.

        `HIVE_IDE_LAUNCH_JSON` is the whole frozen launch for a gate that knows
        it: the kind, so an attach keeps its host exemption and is still refused
        by an unrelated holder; the DRIVER id, because ownership is keyed on
        `(driver, reference)` and a `switch-driver` during the wait would
        otherwise have the gate ask the store about a pair this launch never
        had; every conversation the command names, in `collides_with` order; and
        the SESSION it was frozen for, so an inherited copy cannot answer for a
        pane it does not belong to.
        One versioned value rather than three flat ones: a reference is not
        guaranteed to be UUID-shaped or even space-free, so a list needs an
        encoding, and one payload is one thing for the reader to validate. The
        attach's FULL reference reaches the gate only here — its argv carries an
        abbreviated form, which is why the gate cannot re-derive this.
        """
        payload = {
            "v": 1,
            "kind": target.kind,
            "driver": target.driver_id or "",
            "names": list(target.collides_with()),
            # Which pane this was frozen for. The gate `exec`s the driver with
            # its own environment still set, so a tmux server started from an
            # agent pane hands this payload on to panes it spawns later — and a
            # pane built by an older frame sets only the scalar, leaving the
            # inherited payload as the richer-looking answer to a question it
            # was never frozen for.
            "session": str(record.get("id") or ""),
        }
        primary = (
            ""
            if target.kind == LAUNCH_ATTACH
            else (target.reference or target.carried or "")
        )
        return [
            "-e",
            f"HIVE_IDE_LAUNCH_REFERENCE={primary}",
            "-e",
            "HIVE_IDE_LAUNCH_JSON="
            + json.dumps(payload, separators=(",", ":"), sort_keys=True),
        ]

    def _driver_argv(
        self,
        command: str,
        *,
        delay: float = 0.0,
        label: str = "",
        python: str | None = None,
    ) -> list[str]:
        """The pane argv for a driver launch: `command` run with a PATH that can
        find the driver (see `_launch_path`).

        The PATH is set by `env` inside the pane command, not by `-e PATH=`: tmux
        (3.x) sets the PATH of a pane spawned by an unattached client from that
        client AFTER applying `-e`, so a `-e PATH=` from a daemon is discarded and
        the pane gets the daemon's PATH anyway.

        A positive `delay` puts `launch_gate` in front of the driver, which holds
        the launch for that long unless the user selects the window first. It is
        how `open` stops a whole frame of agents starting in the same second; a
        relaunch of ONE pane passes no delay and is never gated. The gate execs
        the same `sh -c <command>`, so the pane's own process still becomes the
        driver and nothing downstream can tell a gated launch from a plain one.
        """
        env = "/usr/bin/env" if os.path.exists("/usr/bin/env") else "env"
        prefix = [env, f"PATH={self._launch_path()}"]
        if delay <= 0:
            return [*prefix, "sh", "-c", command]
        return [*prefix, "sh", "-c", self._gated_pane_command(command, delay, label, python)]

    def _gated_pane_command(
        self, command: str, delay: float, label: str, python: str | None
    ) -> str:
        """`command`, behind the launch gate — and still `command` if the gate
        cannot start.

        The gate is imported, so it depends on the pane's interpreter resolving
        THIS package: a session pinned to another package source, or a checkout
        run from a source tree whose `PYTHONPATH` the tmux server never saw, has
        an interpreter that cannot import it. Without the fallback that pane's
        command would exit and the pane would close — a stagger costing the user
        an agent, which is the one outcome worth more than any amount of speed.
        So the import is probed first, and both branches `exec`: the driver runs
        exactly once either way, never twice.
        """
        interpreter = python or self.python
        probe = shlex.join([interpreter, "-c", "import hive_ide.launch_gate"])
        gate = PythonCommand.module_command(
            "launch_gate",
            # `--flag=value`, never `--flag value`: a session may be named
            # `--work`, and as a separate word that name parses as another flag.
            # argparse exits 2, and by then the shell has already `exec`ed the
            # gate, so the fallback below is gone and the agent never starts.
            # No new FLAGS here, ever: the probe above only establishes that the
            # pane's interpreter can IMPORT a gate, and a session pinned to an
            # older package source imports one whose parser rejects an argument
            # it has never seen. argparse exits 2 — after the shell has already
            # `exec`ed the gate, so the fallback is gone and the agent never
            # starts. What the gate needs to know travels in the pane's
            # environment, where an older gate simply ignores it.
            [f"--delay={delay:g}", f"--label={label}"],
            python=interpreter,
        )
        driver = shlex.join(["sh", "-c", command])
        return f"if {probe} 2>/dev/null; then exec {gate} -- {driver}; fi; exec {driver}"

    def _launch_path(self) -> str:
        """The PATH an agent pane is launched with, so it can find its driver.

        tmux gives a pane spawned by an unattached client (a launchd daemon running
        `wake`) that CLIENT's PATH, not the server's, and a daemon's PATH lacks the
        per-user bin dirs a driver such as `claude` lives in: the pane exits 127.
        The server's global PATH is the one the user's own panes get. The per-user
        dirs are appended to it in case the server itself was started by such a
        client; with no server PATH, the client's PATH is used with them in front.
        """
        result = self.tmux(["show-environment", "-g", "PATH"], timeout=2)
        name, sep, server = result.stdout.strip().partition("=")
        server = server if result.returncode == 0 and sep and name == "PATH" else ""
        entries = [e for e in (server or os.environ.get("PATH", "")).split(os.pathsep) if e]
        extra = [d for d in dict.fromkeys(self._user_bin_dirs()) if d not in entries]
        return os.pathsep.join([*entries, *extra] if server else [*extra, *entries])

    @staticmethod
    def _user_bin_dirs() -> list[str]:
        """Where per-user installs put driver executables."""
        home = Path.home()
        dirs = [str(home / ".local" / "bin")]
        dirs += [os.environ[v] for v in ("PIPX_BIN_DIR", "PNPM_HOME") if os.environ.get(v)]
        prefix = os.environ.get("NPM_CONFIG_PREFIX") or ""
        if not prefix:
            try:
                lines = (home / ".npmrc").read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in lines:
                key, sep, value = line.partition("=")
                if sep and key.strip() == "prefix":
                    prefix = value.strip()
        if prefix:
            dirs.append(str(Path(os.path.expanduser(prefix)) / "bin"))
        return dirs

    def _refresh_source_if_needed(
        self, record: dict[str, Any], interpreter: str
    ) -> None:
        handshake = inspect_interpreter(interpreter)
        source = record.get("source") or {}
        if handshake["package_version"] == source.get("version"):
            return
        if (
            source.get("kind") in ("stable", "dev")
            and handshake.get("protocol_version") == PROTOCOL_VERSION
            and handshake.get("schema_version") == SCHEMA_VERSION
        ):
            # A `dev` source floats like a stable one. It points at an editable
            # checkout whose code is loaded live from the source tree, while
            # `__version__` comes from the INSTALLED metadata — and an editable
            # install does not restamp its metadata when the checkout's version
            # changes. So the pinned version drifts on its own, with nothing about
            # the interpreter actually broken, and refusing to open the window left
            # the one dev-pinned session permanently unopenable until a human
            # re-ran `pip install -e .`. Compatibility is carried by protocol and
            # schema, which are still checked above; the version is a label.
            # An explicit source stays strict — its version was chosen, not derived.
            record["source"] = {**source, "version": handshake["package_version"]}
            self.store.write("sessions", record["id"], record)
            return
        raise UsageError(
            f"Session source version changed at {interpreter}; run source-set again."
        )

    def _sidebar_command(self, record: dict[str, Any]) -> str:
        command = self._module(
            "sidebar",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--session-id",
                record["id"],
                "--tmux-socket",
                self.socket,
            ],
            interpreter=self._record_python(record),
        )
        capture = self._sidebar_visibility_capture()
        # The nap is a BACKGROUND sleep that is waited on, not a plain `sleep`: a
        # trapped signal cuts a `wait` short, and that is what makes one loop both
        # a cheap backstop and an instant activation path. Verified standalone
        # under bash 5.3, dash and busybox ash 1.37 — tmux runs this command as
        # `sh -c`, never through `default-shell`, so per-distro /bin/sh is the
        # whole portability surface (this fleet's default-shell is fish, which has
        # no `trap` at all and never sees this).
        nap = (
            'sleep "$hive_ide_nap" & hive_ide_sleeper=$!; '
            'wait "$hive_ide_sleeper" 2>/dev/null; '
            'kill "$hive_ide_sleeper" 2>/dev/null'
        )
        # A wake that arrives between the probe and the `wait` must not be lost.
        # The trap records it instead of only interrupting a sleep, and the flag is
        # checked immediately before napping: otherwise a signal delivered while
        # the probe was still running is consumed by the handler and the shell then
        # sleeps out the whole backstop, so the window the user just switched to
        # waits 30s for a wake that was already delivered. Reproduced by review.
        # The remaining window is the two instructions between the flag test and
        # `wait`; POSIX sh has no sigsuspend, so that is the floor without
        # introducing a second process per iteration.
        return self._interactive_command(
            f"{self.SIDEBAR_WAKE_MARKER}; hive_ide_woke=0; "
            "trap 'hive_ide_woke=1' USR1; "
            "while :; do "
            f"{capture}; hive_ide_rc=$?; "
            f'if [ "$hive_ide_rc" != 0 ]; then hive_ide_nap={self.SIDEBAR_RETRY_SECONDS}; '
            'elif [ "$out" = 1 ]; then '
            f"{command}; "
            f"{capture}; hive_ide_rc=$?; "
            'if [ "$hive_ide_rc" != 0 ] || [ "$out" = 1 ]; '
            f"then hive_ide_nap={self.SIDEBAR_RETRY_SECONDS}; "
            f"else hive_ide_nap={self.SIDEBAR_NAP_SECONDS}; fi; "
            f"else hive_ide_nap={self.SIDEBAR_NAP_SECONDS}; fi; "
            'if [ "$hive_ide_woke" = 1 ]; then hive_ide_woke=0; continue; fi; '
            f"{nap}; hive_ide_woke=0; done"
        )

    def pane_wake_target(self, pane_id: str) -> tuple[int, str] | None:
        """`(pid, start command)` for a pane in ONE tmux call, or None.

        Both fields in one listing because the decision needs them together: the
        pid is who to signal and the start command is whether signalling is safe.
        """
        result = self.tmux(
            ["display-message", "-p", "-t", pane_id, "#{pane_pid}\t#{pane_start_command}"]
        )
        if result.returncode != 0:
            return None
        pid, _, start = result.stdout.strip().partition("\t")
        if not pid.isdigit() or int(pid) <= 1:
            return None
        return int(pid), start

    @staticmethod
    def _sidebar_visibility_capture() -> str:
        """Read `window_active` into `$out`, exiting non-zero when it could not be read.

        Split out from the boolean probe because the loop needs THREE answers, not
        two: visible, confirmed hidden, and could-not-tell. The boolean collapses
        the last two, and they want opposite naps — a confirmed-hidden window
        should sleep out the backstop, while a failed observation must be retried
        promptly or a VISIBLE sidebar sits dead for the length of the backstop.
        The probe kills its own tmux client after 250ms, so a transient stall is a
        reachable way to get there, not a theoretical one.
        """
        return (
            'out=$(tmux display-message -p -t "$TMUX_PANE" "#{window_active}" '
            "2>/dev/null & pid=$!; "
            '(sleep 0.25; kill "$pid" 2>/dev/null) & guard=$!; '
            'wait "$pid" 2>/dev/null; rc=$?; '
            'kill "$guard" 2>/dev/null; wait "$guard" 2>/dev/null; '
            'exit "$rc")'
        )

    # `_sidebar_visible_probe` was REMOVED, not renamed. It returned the capture
    # plus `&& [ "$out" = 1 ]`, and once the loop needed the probe's exit status it
    # stopped calling it — leaving a method with no production caller that tests
    # were still monkeypatching. The integration test freezes the keep-alive by
    # patching that seam, so the freeze silently became inert: the keep-alive was
    # built unfrozen, started a renderer, and the test's final assertion failed
    # intermittently with nothing wrong in production. A seam nothing calls is
    # worse than no seam, because a patch against it still LOOKS applied.
    # `_sidebar_visibility_capture` is now the only seam, and
    # `test_the_builder_uses_the_visibility_seam` fails if the builder stops using
    # it.

    @classmethod
    def _interactive_command(cls, command: str) -> str:
        """Keep launcher-only display controls out of the interactive frame."""
        names = " ".join(cls.INTERACTIVE_ENV_UNSET)
        return f"unset {names}; {command}"

    @staticmethod
    def _is_sleeping(record: dict[str, Any]) -> bool:
        return (record.get("sleep") or {}).get("state") == "sleeping"

    @classmethod
    def _blocked_agent_command(cls, detail: str) -> str:
        """The agent pane of a session whose driver could not start.

        It carries the reason, in the pane, because that is where the person
        looking at the empty column is. The sleeping message would be a lie here
        — the session is not asleep — and it names `hive-ide chat`, which for a
        held conversation now refuses rather than duplicating the driver.
        """
        message = shlex.quote(f"\n  hive-ide: no agent — {detail}\n\n")
        return cls._interactive_command(f'printf %s {message}; exec "${{SHELL:-/bin/sh}}"')

    @classmethod
    def _sleeping_agent_command(cls) -> str:
        return cls._interactive_command(
            "printf '\\n  hive-ide: agent sleeping. Run `hive-ide chat` to wake.\\n\\n'; "
            'exec "${SHELL:-/bin/sh}"'
        )

    @classmethod
    def _attach_argv(
        cls,
        driver: dict[str, Any],
        *,
        rows: list[tuple[int, int, str]] | None = None,
    ) -> list[str] | None:
        """`attach` argv when this driver's conversation is live in the background.

        A backgrounded session already owns its conversation, so the recorded
        `--resume` argv would put a SECOND driver on it and the pane would never
        paint. The driver's own `attach` reconnects to the running session, which is
        what opening the session means while it is backgrounded.

        None when there is nothing to attach: no reference, a driver with no attach
        of its own, or no background host observed. The last case folds an
        unreadable process table into "resume as usual" deliberately — not seeing a
        host is not evidence there is none, and a normal resume is the recoverable
        direction, where a wrong attach would reconnect nothing.

        Reads the LAUNCH's reference for the same reason `_refuse_if_held` does:
        it builds the command for a launch whose record `prepare_agent_launch`
        has already reconciled, so the argv names the conversation being joined.
        """
        if driver.get("id") != "claude":
            return None
        # Through the validated accessor: a record whose `resume` is not a dict
        # at all (`"resume": "bad"`) made `.get` raise AttributeError out of
        # every launch path, past the per-session handler that keeps one bad
        # record from stopping a whole frame from opening.
        reference = AgentResumeState.reference_from_driver(driver)
        if not reference:
            return None
        if not ConversationHolders.background_hosts(reference, rows=rows):
            return None
        # The configured executable, not a bare `claude`: a declarative driver can
        # replace the bundled command with an absolute path or a wrapper, and
        # attaching through whatever is on PATH could reach a different install.
        argv = driver.get("launch_argv") or []
        executable = argv[0] if argv else "claude"
        return [executable, "attach", ConversationHolders.attach_id(reference)]

    def _record_python(self, record: dict[str, Any]) -> str:
        source = record.get("source") or {}
        interpreter = source.get("interpreter")
        return interpreter if isinstance(interpreter, str) and interpreter else self.python

    @staticmethod
    def _sidebar_source_marker(record: dict[str, Any]) -> str:
        source = record.get("source") or {}
        marker = {
            "kind": source.get("kind"),
            "interpreter": source.get("interpreter"),
            "version": source.get("version"),
        }
        return json.dumps(marker, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _agent_argv(record: dict[str, Any]) -> list[str]:
        """Keep Codex execution and hooks in the process spawned for this session.

        Its shared daemon inherits the first TUI's pane environment. A later
        session then sends commands and completion hooks with that other pane's
        identity. Apply the opt-out at launch, including stored pre-fix argv.
        Custom wrappers retain responsibility for their own command-line flags.
        """
        driver = record.get("driver") or {}
        argv = list(driver.get("launch_argv") or [])
        if (
            driver.get("id") == "codex"
            and argv
            and Path(argv[0]).name == "codex"
            and "--no-daemon" not in argv
        ):
            argv.insert(1, "--no-daemon")
        return argv

    @classmethod
    def agent_launch_argv(cls, record: dict[str, Any]) -> list[str]:
        """The exact argv this package starts a driver with for `record`.

        Public because the release path in `repair` has to decide whether a live
        process IS this session's driver, and the only honest way to decide it is
        against what we really launch — comparing against anything assembled
        separately would be comparing against a second guess. `_agent_command`
        builds its command from this same method, so the two cannot drift.

        Empty where the record carries no launch argv; a shell fallback belongs
        to starting a pane, never to identifying a driver.
        """
        argv = cls._agent_argv(record)
        return cls._argv_with_handoff_prompt(argv, record) if argv else []

    @classmethod
    def _agent_command(
        cls, record: dict[str, Any], target: LaunchTarget | None = None
    ) -> str:
        # The argv comes from `select_launch`, which made the attach decision and
        # applied Codex isolation and the handoff prompt once, in one process
        # snapshot. Re-deciding it here is what let validation and execution
        # disagree: a background host appearing in between turned the command
        # into an attach, and the one-shot prompt it was supposed to carry was
        # dropped while `wake` reported success (round 4).
        driver = record.get("driver") or {}
        if target is None:
            # No selection was handed down. Make one from the record the only way
            # a classmethod can, so a direct caller gets the same command the
            # frame would run rather than a different assembly of it.
            argv = list(cls.agent_launch_argv(record))
            attach = cls._attach_argv(driver)
            if attach and not record.get("launch_prompt"):
                argv = attach
        else:
            argv = list(target.argv)
        # `agent_launch_argv` is empty for a record with no launch argv at all; a
        # shell belongs to starting a pane, never to identifying a driver, so the
        # fallback lives here rather than in that accessor.
        argv = argv or cls._argv_with_handoff_prompt(
            [os.environ.get("SHELL", "/bin/sh")], record
        )
        command = shlex.join(argv)
        handoff = record.get("handoff")
        if isinstance(handoff, dict) and handoff:
            lines = [
                "",
                "HIVE IDE handoff",
                f"- session: {handoff.get('session_name') or record.get('name')} ({record.get('id')})",
                f"- driver: {handoff.get('from_driver') or 'unknown'} -> {handoff.get('to_driver') or driver.get('id') or 'unknown'}",
                f"- cwd: {handoff.get('working_dir') or record.get('working_dir') or ''}",
            ]
            if handoff.get("plan"):
                lines.append(f"- plan: {handoff['plan']}")
            if handoff.get("active_task"):
                lines.append(f"- active task: {handoff['active_task']}")
            if handoff.get("target_driver_prompt"):
                driver_id = driver.get("id") or "driver"
                lines.extend(
                    [
                        "",
                        f"Handoff prompt sent to {driver_id}; agent should start below.",
                    ]
                )
            prefix = "printf %s " + shlex.quote("\n".join(lines) + "\n\n")
            command = f"{prefix}; {command}"
        return cls._interactive_command(
            f"{command}; status=$?; "
            'if [ "$status" -ne 0 ]; then '
            "printf '\\nhive-ide: driver command failed with exit %s\\n' \"$status\"; "
            "fi; "
            'exec "${SHELL:-/bin/sh}"'
        )

    PROMPT_DRIVERS = ("claude", "codex")
    LAUNCH_PROMPT_MAX = 4000

    @classmethod
    def launch_prompt_problem(cls, prompt: Any, driver_id: str | None) -> str | None:
        """Why `prompt` cannot be a session's launch prompt, or None when it can.

        It is passed as the driver's positional prompt argument, never typed, so
        the only hazards are a driver that takes no prompt, a value the driver
        would parse as an option (a leading `-`), and bytes argv cannot carry.
        """
        if driver_id not in cls.PROMPT_DRIVERS:
            return "only the claude and codex drivers take a launch prompt"
        if not isinstance(prompt, str) or not prompt.strip():
            return "empty"
        if len(prompt) > cls.LAUNCH_PROMPT_MAX:
            return f"longer than {cls.LAUNCH_PROMPT_MAX} characters"
        if prompt != prompt.strip():
            return "leading or trailing whitespace"
        if prompt.startswith("-"):
            return "must not start with - (the driver would read it as an option)"
        if any(ord(ch) < 0x20 and ch not in "\n\t" for ch in prompt) or "\x7f" in prompt:
            return "control characters are not allowed"
        return None

    @classmethod
    def _argv_with_handoff_prompt(
        cls, argv: list[str], record: dict[str, Any]
    ) -> list[str]:
        """Append the one prompt this launch carries: a handoff's, else the
        session's launch prompt (`create --prompt`). Never typed into the pane."""
        driver_id = (record.get("driver") or {}).get("id")
        if driver_id not in cls.PROMPT_DRIVERS:
            return argv
        handoff = record.get("handoff")
        prompt = handoff.get("target_driver_prompt") if isinstance(handoff, dict) else None
        if not isinstance(prompt, str) or not prompt.strip():
            prompt = record.get("launch_prompt")
            if cls.launch_prompt_problem(prompt, driver_id):
                return argv
        return [*argv, prompt]

    def _plan_command(
        self, record: dict[str, Any], *, line: int | None = None
    ) -> str:
        try:
            path = self.plan_path(record)
        except UsageError:
            path = None
        if path is not None:
            editor = self._plan_pane_editor_argv(self._editor_argv())
            if line and line > 1 and Path(editor[0]).name in self.PLUS_LINE_EDITORS:
                editor.append(f"+{line}")
            return self._interactive_command(
                f"{shlex.join([*editor, str(path)])}; "
                'exec "${SHELL:-/bin/sh}"'
            )
        return self._interactive_command(
            'printf "\\n  No plan linked.\\n"; exec "${SHELL:-/bin/sh}"'
        )

    def safe_working_dir(self, record: dict[str, Any]) -> str:
        working_dir = Path(str(record.get("working_dir") or "")).expanduser()
        if working_dir.is_dir():
            return str(working_dir.resolve())
        return self.store.workspace_key

    @staticmethod
    def resolve_plan_path(reference: str | Path, record: dict[str, Any]) -> Path:
        path = Path(reference).expanduser()
        if path.is_absolute():
            candidates = [path]
        else:
            workspace = record.get("workspace_key")
            if not workspace:
                raise UsageError("Session workspace key is missing; cannot resolve plan path.")
            candidates = [Path(str(workspace)).expanduser() / path]
            working_dir = Path(str(record.get("working_dir") or "")).expanduser()
            if working_dir.is_dir():
                candidates.append(working_dir / path)

        for candidate in candidates:
            resolved = candidate.resolve()
            if resolved.is_file():
                return resolved
        checked = ", ".join(str(candidate.resolve()) for candidate in candidates)
        raise UsageError(f"Plan file does not exist: {checked}")

    @staticmethod
    def plan_path(record: dict[str, Any]) -> Path:
        reference = (record.get("plan") or {}).get("path")
        if not reference:
            raise UsageError("No plan is linked to this session.")
        return Frame.resolve_plan_path(reference, record)

    def _editor_argv(self) -> list[str]:
        configured = (self.settings.get("editor") or {}).get("argv")
        if (
            isinstance(configured, list)
            and configured
            and all(isinstance(value, str) for value in configured)
        ):
            return list(configured)
        return resolve_editor_argv({})

    @classmethod
    def _plan_pane_editor_argv(cls, editor: list[str]) -> list[str]:
        if not editor:
            return editor
        flags = cls.PLAN_PANE_VIEWER_FLAGS.get(Path(editor[0]).name)
        if not flags:
            return list(editor)
        return [editor[0], *flags, *editor[1:]]

    def _send_micro_command(self, pane_id: str, command: str) -> None:
        self.tmux(["send-keys", "-t", pane_id, "C-e"])
        self.tmux(["send-keys", "-t", pane_id, command, "Enter"])

    def _pane_has_micro(self, pane_id: str) -> bool:
        """True when micro HOLDS the pane's terminal, not merely lives in it.

        The steer that follows this answer types `set readonly true` and
        `goto <line>` into the pane, so the question is which process will read
        those keystrokes - the foreground one. A micro suspended with ctrl-z is
        still a descendant of the pane while the shell owns the terminal, and
        the scan below used to answer True for it, sending micro's own commands
        to that shell as text.

        tmux's `#{pane_current_command}` is already a foreground answer: it
        names the process in the terminal's foreground group, which is why a
        suspended micro reads back as the shell. The process walk is the
        fallback for a micro under a wrapper the pane's command does not name,
        and it now asks the same question the first branch does.
        """
        current = self.tmux(
            ["display-message", "-p", "-t", pane_id, "#{pane_current_command}"]
        ).stdout.strip()
        if current == "micro":
            return True
        pid = self.pane_pid(pane_id)
        if pid is None:
            return False
        candidates = [
            candidate
            for candidate in self._process_tree(pid)
            if self._process_command_name(candidate) == "micro"
        ]
        if not candidates:
            return False
        # Only a KNOWN foreground group is evidence. An unreadable process table
        # is not a reason to type into a pane whose reader is unknown: the steer
        # it would authorise is keystrokes, and the fallback for refusing is a
        # terminal editor that works.
        foreground = self._pane_foreground_group(pid)
        if foreground is None:
            return False
        groups = self._process_groups(candidates)
        return any(groups.get(candidate) == foreground for candidate in candidates)

    @staticmethod
    def _pane_foreground_group(pid: int) -> int | None:
        """The process group holding this process's terminal foreground.

        `ps`, not `/proc`, for the same reason `caller_ancestry` uses it: this
        package runs on macOS. `None` is UNKNOWN - ps refusing, and a process
        with no controlling terminal, are both answers this must not read as a
        group number. The second is spelled differently per platform, which is
        why the guard is `> 0` and not `!= -1`: Linux reports `-1`, and macOS
        reports `0` (measured on both, 2026-12-14).
        """
        try:
            out = subprocess.run(
                ["ps", "-o", "tpgid=", "-p", str(pid)],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        field = out.stdout.strip()
        if out.returncode != 0 or not field.lstrip("-").isdigit():
            return None
        group = int(field)
        return group if group > 0 else None

    @staticmethod
    def _process_groups(pids: list[int]) -> dict[int, int]:
        """Each pid's process group, in one `ps` call rather than one each.

        A pid missing from the answer is simply absent from the mapping: it
        exited between the walk and here, which the caller reads as "not the
        foreground group" - the same as any other process that is not it.

        The comma form (`-o pid=,pgid=`) is deliberate and matches the rest of
        the package. Cross-model review called it a BSD trap - that an empty
        header swallows the rest of the argument, so macOS would return one
        column and this would answer `{}` for every process. Measured on the
        fleet's Mac instead of taken on faith: Darwin's `ps` prints both columns
        for the comma form exactly as GNU does. Rejected on the measurement.
        """
        if not pids:
            return {}
        try:
            out = subprocess.run(
                ["ps", "-o", "pid=,pgid=", "-p", ",".join(str(pid) for pid in pids)],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        groups: dict[int, int] = {}
        for row in out.stdout.splitlines():
            fields = row.split()
            if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
                groups[int(fields[0])] = int(fields[1])
        return groups

    @staticmethod
    def _process_command_name(pid: int) -> str | None:
        try:
            name = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
        except OSError:
            name = ""
        if name:
            return name
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0", 1)[0]
        except OSError:
            return None
        if not raw:
            return None
        return Path(raw.decode("utf-8", errors="replace")).name

    @staticmethod
    def _process_argv(pid: int) -> list[str] | None:
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None
        if not raw:
            return None
        decoded = raw.decode("utf-8", errors="replace")
        return [part for part in decoded.split("\0") if part]

    def _plan_viewer_launched_on(self, pane_id: str, path: Path) -> bool | None:
        """Was the pane's open viewer LAUNCHED on this file? Tri-state.

        A steer is the only move available on a pane that already has a viewer,
        and `set readonly true` cannot change which file is open. So after the
        linked plan changes - a `relink`, a volume roll - the pane keeps the old
        file while `current_plan` returns the new path. The launch argv is the
        one place that records which file the viewer was started on.

        It is NOT a reading of what is on screen, and the name says so. An editor
        can open a second file without its argv changing, so a `True` here means
        "started on this plan" and nothing stronger; the report and the message
        are worded to claim only that (review). A buffer-level reading would need
        the editor to tell us, which micro does not.

        `None` when nothing could be read: no editor in the pane's tree, an
        unreadable cmdline, a platform without `/proc`, or MORE THAN ONE process
        matching the editor - a suspended viewer and a foreground one can sit in
        the same pane on different files, and this traversal cannot tell which is
        in front, so it declines to guess (review).
        """
        editor = self._editor_argv()
        name = Path(editor[0]).name if editor else ""
        if not name:
            return None
        pid = self.pane_pid(pane_id)
        if pid is None:
            return None
        viewers = [
            candidate
            for candidate in self._process_tree(pid)
            if self._process_command_name(candidate) == name
        ]
        if len(viewers) != 1:
            return None
        argv = self._process_argv(viewers[0])
        if argv is None:
            return None
        # The LAST operand, which is where `_plan_command` puts the file, rather
        # than every argument: `-readonly true` has an option value that is a
        # perfectly good relative filename, and scanning everything was how it
        # could be read as one (review).
        operand = argv[-1] if len(argv) > 1 else None
        if operand is None:
            return False
        return self._same_file(operand, path, cwd=self._process_cwd(viewers[0]))

    @staticmethod
    def _process_cwd(pid: int) -> Path | None:
        """The process's working directory, or None where it cannot be read."""
        try:
            return Path(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            return None

    @staticmethod
    def _same_file(argument: str, path: Path, *, cwd: Path | None = None) -> bool:
        """Do an argv entry and a path name the same file?

        Compared as text first, then resolved, because the argv carries whatever
        spelling the launch used while the record may resolve through a symlink
        (every plan under the Hive drive does). A relative operand is resolved
        against the VIEWER's working directory, never the caller's: `hive-ide
        plan` can be run from anywhere, and resolving `plan.md` against the
        caller's cwd reported both wrong matches and wrong mismatches (review).
        Without that directory a relative operand is unknown, so it answers no.

        A resolution that raises is not a match rather than an error: this only
        ever feeds a report, and `Path.resolve` raises RuntimeError rather than
        OSError on a symlink loop, which would otherwise abort the whole command
        for a plan that is perfectly fine (review).

        Flags are not filtered out by their shape. `-readonly` and `+12` are
        answered on their merits like any other argument, and they answer no,
        because they do not name the plan file. A `startswith` guard here could
        only ever turn a correct match into a miss - an argument that really did
        name the file would be the file, whatever it starts with - and the
        mutation gate could not observe it either way.
        """
        if not argument:
            return False
        if argument == str(path):
            return True
        candidate = Path(argument)
        if not candidate.is_absolute():
            if cwd is None:
                return False
            candidate = cwd / candidate
        try:
            return candidate.resolve() == path.resolve()
        except (OSError, RuntimeError):
            return False

    def _plan_viewer_is_stale(self, pane_id: str) -> bool:
        """True when the pane's open viewer lacks a flag this build would pass.

        A pane that already holds a viewer is only ever STEERED, never rebuilt,
        so a release that changes the launch flags cannot reach it: 1.0.111
        shipped `micro -mouse false` and every open plan pane kept its mouse
        until someone quit micro by hand. Reading the running argv is what lets
        `current_plan` notice and respawn instead of steering forever.

        Unreadable is not stale. A pid that will not resolve, or a cmdline that
        will not read, returns False — an unknown must never cost a pane.
        """
        editor = self._editor_argv()
        name = Path(editor[0]).name if editor else ""
        flags = self.PLAN_PANE_VIEWER_FLAGS.get(name) if name else None
        if not flags:
            return False
        pid = self.pane_pid(pane_id)
        if pid is None:
            return False
        for candidate in self._process_tree(pid):
            if self._process_command_name(candidate) != name:
                continue
            argv = self._process_argv(candidate)
            if argv is None:
                return False
            return not self._argv_carries(argv, flags)
        return False

    @staticmethod
    def _argv_carries(argv: list[str], flags: list[str]) -> bool:
        """True when `flags` appears in `argv` as one contiguous run.

        Membership alone is not enough, because the flags are option/value
        pairs: `micro -readonly true -mouse true -backup false` contains every
        token of `-readonly true -mouse false` while meaning the opposite — the
        mouse is still grabbed, and reading it as current suppresses the very
        warning that would get it reopened. `_plan_pane_editor_argv` always
        emits the flags contiguously after the editor, so matching the run
        reads the pairing correctly and still fits `vim -R -c 'set mouse='`,
        where `-R` takes no value at all.
        """
        return any(
            argv[i:i + len(flags)] == flags
            for i in range(len(argv) - len(flags) + 1)
        )

    @staticmethod
    def _plan_steer_say(
        path: Path, *, stale: bool, launched_on: bool | None = None
    ) -> str:
        if launched_on is False:
            # Said first and said plainly: the viewer was started on a DIFFERENT
            # file, and no steer can move it. Reporting the linked path as though
            # it were on screen is how `relink` came to confirm a plan the pane
            # was not showing.
            return (
                f"The plan pane's open viewer was not started on {path} — a"
                " viewer already running cannot be sent to another file. Close"
                " it and run `plan` again, or `plan --force`, to reopen it there."
            )
        if launched_on is None:
            # The `say` is the only field the ordinary CLI prints, so an
            # unverified file cannot be reported with the wording used for a
            # verified one (review). True on macOS for every steer, where there
            # is no `/proc` to read the viewer's argv from.
            return (
                f"Set the plan pane's open viewer to readonly. Could not read"
                f" which file it has open, so it may not be on {path} — close it"
                " and run `plan` again, or `plan --force`, to be sure."
            )
        steered = (
            f"Steered the plan pane's open viewer, started on {path} (readonly)."
        )
        if not stale:
            return steered
        return (
            f"{steered} Its launch flags are older than this build — close it"
            " and run `plan` again, or `plan --force`, to pick up the current ones."
        )

    @staticmethod
    def plan_focus_line(path: Path) -> int:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return 1
        todo = next(
            (
                index
                for index, text in enumerate(lines)
                if text.lstrip().startswith("- [ ]")
            ),
            None,
        )
        if todo is not None:
            return todo + 1
        done = next(
            (
                index
                for index, text in reversed(list(enumerate(lines)))
                if text.lstrip().lower().startswith("- [x]")
            ),
            None,
        )
        if done is not None:
            return done + 1
        tasks = next(
            (
                index
                for index, text in enumerate(lines)
                if text.strip() == "## Tasks"
            ),
            None,
        )
        return tasks + 1 if tasks is not None else 1

    @staticmethod
    def ensure_scratchpad(path: Path) -> int:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise HiveIdeError(f"Could not read plan {path}: {exc}") from exc
        lines = text.splitlines()
        scratchpad = next(
            (
                index
                for index, line in enumerate(lines)
                if line.strip().lower() == "## scratchpad"
            ),
            None,
        )
        if scratchpad is not None:
            return scratchpad + 1
        insert_at = next(
            (
                index
                for index, line in enumerate(lines)
                if line.strip() == "## Tasks"
            ),
            None,
        )
        if insert_at is None:
            insert_at = next(
                (
                    index
                    for index, line in enumerate(lines)
                    if line.strip().lower() in {"## status log", "## status"}
                ),
                None,
            )
        if insert_at is None:
            insert_at = len(lines)
        insert = ["## Scratchpad", ""]
        if insert_at > 0 and lines[insert_at - 1].strip():
            insert.insert(0, "")
        new_lines = [*lines[:insert_at], *insert, *lines[insert_at:]]
        try:
            path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        except OSError as exc:
            raise HiveIdeError(f"Could not update plan {path}: {exc}") from exc
        return insert_at + (2 if insert[0] == "" else 1)

    @staticmethod
    def tasks_line(path: Path) -> int | None:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise HiveIdeError(f"Could not read plan {path}: {exc}") from exc
        lines = text.splitlines()
        if not any(line.strip() == "## Tasks" for line in lines):
            return None
        return Frame.plan_focus_line(path)

    def scratchpad_editor_argv(self) -> list[str]:
        if shutil.which("micro"):
            return ["micro"]
        return self._editor_argv()

    def popup_size(self, *, width: str, height: str) -> tuple[str, str]:
        result = self.tmux(["display-message", "-p", "#{client_width}"])
        if result.returncode != 0:
            return width, height
        raw = result.stdout.strip()
        if raw.isdigit() and int(raw) < self.SIDEBAR_ZOOM_MAX:
            return "96%", "92%"
        return width, height

    def plan_popup(
        self, record: dict[str, Any], *, mode: str = "scratchpad"
    ) -> dict[str, Any]:
        path = self.plan_path(record)
        if mode == "scratchpad":
            line = self.ensure_scratchpad(path)
        elif mode == "tasks":
            line = self.tasks_line(path)
            if line is None:
                return {
                    "ok": False,
                    "reason": "no_tasks",
                    "session_id": record["id"],
                    "plan": str(path),
                }
        elif mode == "plan":
            line = 1
        else:
            raise UsageError(f"Unknown plan popup mode {mode!r}.")
        editor = self.scratchpad_editor_argv()
        if line > 1 and Path(editor[0]).name in self.PLUS_LINE_EDITORS:
            editor.append(f"+{line}")
        command = shlex.join([*editor, str(path)])
        width, height = self.popup_size(width="72%", height="70%")
        result = self.tmux(
            [
                "display-popup",
                "-E",
                "-w",
                width,
                "-h",
                height,
                command,
            ]
        )
        if result.returncode != 0:
            raise HiveIdeError(result.stderr.strip() or "Could not open Scratchpad.")
        return {
            "session_id": record["id"],
            "plan": str(path),
            "line": line,
            "opened": f"{mode}-popup",
        }

    def scratchpad(self, record: dict[str, Any]) -> dict[str, Any]:
        return self.plan_popup(record, mode="scratchpad")

    @serialized
    def current_plan(
        self,
        record: dict[str, Any],
        *,
        focus: bool = False,
        force: bool = False,
        editor: bool = True,
    ) -> dict[str, Any]:
        lease = LeaseStore(self.store).live(record["id"])
        if lease and focus and not force:
            pane = (self.role_panes(record["id"]) or {}).get("plan")
            if pane:
                self.tmux(["select-pane", "-t", pane])
            return {
                "session_id": record["id"],
                "reason": "pane_leased",
                "lease": LeaseStore.summary(lease),
                # A returned refusal is read by the same caller as the raised one
                # and strands them the same way — see `LeaseStore.refusal`.
                "message": LeaseStore.refusal(lease),
                "opened": "plan-pane",
            }
        PaneLeases(self).check(record["id"], force=force)
        path = self.plan_path(record)
        line = self.plan_focus_line(path) if focus else None
        # The None is kept: `role_panes` returns it for "could not look", which
        # is not the same answer as "this session has no plan pane", and the
        # refusal below must not claim the second when it only has the first.
        roles = self.role_panes(record["id"])
        pane_id = (roles or {}).get("plan")
        if pane_id:
            # Only where there IS a frame to bind. A plan opened outside the
            # frame falls through to a terminal editor and has no server of
            # ours to heal, so reaching for tmux there is pure noise.
            self.ensure_key_bindings()
        # Steering a live micro is harmless, so it only needs "not provably the
        # caller's pane"; the respawn below kills the pane, so it needs a settled
        # "not the caller's pane" and otherwise falls back to a terminal editor.
        verdict = self.pane_is_caller(pane_id) if pane_id else None
        if pane_id and verdict is not True and self._pane_has_micro(pane_id):
            stale = self._plan_viewer_is_stale(pane_id)
            launched_on = self._plan_viewer_launched_on(pane_id, path)
            # A respawn kills the pane, so rebuilding needs BOTH an explicit
            # request and a settled "not the caller's pane". Staleness alone is
            # not enough: README documents editing from a long-lived plan pane
            # (`set readonly false`), a runtime change that never reaches the
            # launch argv — so a pane that reads stale may hold unsaved edits,
            # and replacing it unasked would discard them. A stale viewer is
            # steered and SAYS it is stale; the operator asks for the rebuild.
            if not (force and verdict is False):
                self._send_micro_command(pane_id, "set readonly true")
                # Deliberately NOT `set mouse false` here. `readonly` is a
                # per-buffer option, so steering it is local and free; `mouse` is
                # global, and micro's `set` WRITES a global option through to the
                # user's settings.json — measured: it rewrites the file, adds
                # "mouse": false and drops keys it does not recognise. That would
                # disable the mouse in every later micro, including the editable
                # popups. `setlocal mouse false` does not persist but also does
                # not take effect, so the launch flag in PLAN_PANE_VIEWER_FLAGS is
                # the only safe lever: a micro that was already running keeps its
                # mouse until the pane respawns.
                if focus:
                    self._send_micro_command(pane_id, f"goto {line}")
                    self.tmux(["select-pane", "-t", pane_id])
                return {
                    "session_id": record["id"],
                    "plan": str(path),
                    "line": line,
                    "opened": "plan-pane",
                    "action": "steered",
                    "stale_viewer": stale,
                    # Tri-state on purpose: False is "started on another
                    # file", None is "could not read which", and a caller must
                    # not treat the second as the first.
                    "launched_on_plan": launched_on,
                    "say": self._plan_steer_say(
                        path, stale=stale, launched_on=launched_on
                    ),
                }
        if pane_id and verdict is False:
            result = self.tmux(
                [
                    "respawn-pane",
                    "-k",
                    "-t",
                    pane_id,
                    "-c",
                    self.safe_working_dir(record),
                    *self._environment(record, role="plan"),
                    "sh",
                    "-c",
                    self._plan_command(record, line=line),
                ]
            )
            if result.returncode != 0:
                raise HiveIdeError(
                    result.stderr.strip() or "Could not reopen the plan pane."
                )
            self.tmux(["select-pane", "-T", self._plan_title(record), "-t", pane_id])
            if focus:
                self.tmux(["select-pane", "-t", pane_id])
            return {
                "session_id": record["id"],
                "plan": str(path),
                "line": line,
                "opened": "plan-pane",
                "action": "respawned",
                "say": f"Reopened the plan pane on {path}.",
            }
        if self.caller_server() is True and not self.caller_pane():
            # A caller ON this frame's server that claims no pane of it is a job
            # — a `display-popup`, a `run-shell`, a hook. Its terminal is not its
            # own: the popup belongs to whoever opened it. What follows is a
            # BLOCKING editor in that terminal, and micro draws through
            # `/dev/tty` rather than stdout, so it renders over the frame even
            # when the caller captured both pipes. That is the reported symptom:
            # the options modal's "plan pane" row painting the plan as a modal
            # nobody asked for.
            #
            # NARROW ON PURPOSE, and narrowed twice. Mutation said the first
            # version was too tight (it also required a plan pane, leaving the
            # same editor in the same popup for a session that has none). The
            # review then said the second was too loose: `is not False` refused
            # two callers that are entitled to the editor — someone typing
            # `hive-ide plan` in the plan pane's own shell after quitting the
            # viewer, which `current_plan` had always reopened, and someone in an
            # ORDINARY outer tmux, whose `$TMUX` without our marker reads as
            # unknown rather than foreign. Both have a terminal of their own.
            #
            # This guard does NOT catch the reported frame, and says so rather
            # than implying otherwise: a server carrying an inherited
            # `TMUX_PANE` hands the popup a pane id, so the popup does not
            # "claim no pane" and reads as that pane. Clearing the inheritance is
            # the fix for that; this is the general case — a job whose identity
            # was never settled must not be handed someone else's screen.
            if pane_id:
                detail = (
                    f"the plan pane {pane_id} could not be reopened from here, "
                    "because this caller's identity on the frame is unsettled "
                    "and a respawn would kill whichever pane that turns out to be"
                )
            elif roles is None:
                # Unknown, not absent. `role_panes` could not look.
                detail = (
                    "this session's panes could not be read, so there is no "
                    "pane to open the plan in and no safe terminal to fall back on"
                )
            else:
                detail = (
                    "this session has no plan pane, and the only way left to "
                    "show a plan is an editor in a terminal this caller does "
                    "not own"
                )
            raise CommandOutcome(
                {
                    "ok": False,
                    "reason": "pane_not_settled" if pane_id else "no_plan_pane",
                    "session_id": record["id"],
                    "plan": str(path),
                    "pane": pane_id,
                    "panes_unknown": roles is None,
                    "caller_verdict": verdict,
                    "message": (
                        f"Nothing was opened: {detail}. Rebuild the window with "
                        f"`hive-ide repair --session-id={record['id']}`, or open "
                        f"{path} from a terminal of your own."
                    ),
                },
                2,
            )
        # The last resort is a BLOCKING full-screen editor in this caller's own
        # terminal, which is right for a person and wrong for everything else. An
        # agent runs its commands on pipes, so the editor it starts here never
        # draws, never gets a keystroke and never exits: the shell hangs, which
        # is the report this guard answers. Refused two ways - because the caller
        # said so, and because there is no terminal to run it in - and the two
        # are reported apart, since one is a choice and the other a fact.
        refused_by = (
            "caller" if not editor else None if self._caller_has_a_terminal() else "no_terminal"
        )
        if refused_by is not None:
            raise CommandOutcome(
                {
                    "ok": False,
                    "reason": "editor_refused",
                    "refused_by": refused_by,
                    "session_id": record["id"],
                    "plan": str(path),
                    "pane": pane_id,
                    "message": (
                        f"Nothing was opened: this session has no plan pane, and"
                        f" the only way left to show a plan is a blocking editor"
                        f" in this terminal, which "
                        + (
                            "the caller refused."
                            if refused_by == "caller"
                            else "there is no terminal for."
                        )
                        + f" Give the session a plan pane with `hive-ide repair"
                        f" --session-id={record['id']}`, or read {path} directly."
                    ),
                },
                2,
            )
        argv = self._editor_argv()
        if line and line > 1 and Path(argv[0]).name in self.PLUS_LINE_EDITORS:
            argv.append(f"+{line}")
        result = subprocess.run([*argv, str(path)])
        if result.returncode != 0:
            raise HiveIdeError(f"The plan editor exited with status {result.returncode}.")
        return {
            "session_id": record["id"],
            "plan": str(path),
            "line": line,
            "opened": "terminal",
            "action": "terminal",
        }

    @staticmethod
    def _caller_has_a_terminal() -> bool:
        """Can a blocking full-screen editor actually run here?

        Both ends, because such an editor reads keystrokes and draws: a caller
        with a terminal on only one of them cannot drive it.

        A closed or absent stream is not a terminal either, and both are decided
        by asking and catching: an agent harness can hand a command a stdin of
        None, whose `isatty` raises AttributeError, and a closed one raises
        ValueError. An explicit `is None` test in front of that was redundant
        with the handler - the mutation gate could not observe its removal - so
        the handler is the one place this is settled.
        """
        for stream in (sys.stdin, sys.stdout):
            try:
                if not stream.isatty():
                    return False
            except (AttributeError, ValueError, OSError):
                return False
        return True

    def _focus_only_wake(self, record: dict[str, Any], pane_id: str) -> dict[str, Any]:
        """Wake the session in its own agent pane, or focus the pane and say why not.

        For a caller whose terminal is not its own - the options modal's popup.
        `respawn-pane -k` kills what the pane holds, and `pane_is_caller` being
        False only says the caller is somewhere else; it says nothing about who
        is USING the pane. So this asks two more questions before it kills
        anything, and answers "focus it and say what is in it" to either:

        * Is the session asleep? A sleeping session's agent pane holds the shell
          `sleep_agent` put there to be replaced, which is the one pane in the
          frame that is unambiguously the package's to take. An AWAKE session
          whose driver exited is a pane a person may have gone on to use; `chat`
          run in that pane still relaunches it, which is what the returned
          sentence tells them, and that `chat` is their own decision in their own
          terminal rather than a popup's on their behalf.
        * Is something live under that shell? `repair` asks this before the same
          decision (`_shell_agent_has_live_driver_child`), and it answers "yes"
          when it cannot see - a driver wrapped in something the pane does not
          name reads as a plain shell from `#{pane_current_command}` alone.

        Codex found both: the first version killed any recognized shell in any
        non-`term` session, awake or not, with a live driver underneath it.
        """
        # EVERY question and every write under ONE lock, re-entrant so a
        # launching caller that already holds it is unaffected. Two people
        # clicking the row on the same session half a second apart both observed
        # a shell, and both reached `respawn-pane -k`: the second killed the
        # driver the first had just started, and the pending one-shot prompt -
        # spent inside `respawn_agent` - was delivered to both conversations.
        # Codex interleaved exactly that. The same window let `clear_sleep`
        # write over a status the new driver's own hook had already recorded.
        #
        # The record is re-read INSIDE it and every question asked of that copy.
        # An earlier version asked `sleeping?` once before the lock as a fast
        # path and again inside it; the outer copy was then unobservable - the
        # inner one answers for both - and a guard no test can fail is a guard
        # that rots. One question, one place.
        with self.store.mutation_lock():
            fresh = self.store.find_session(record["id"])
            if not fresh:
                raise UsageError("The session is no longer available.")
            if (fresh.get("sleep") or {}).get("state") != "sleeping":
                return self._focused_idle_pane(fresh, pane_id)
            if self._agent_shell_has_live_driver_child(fresh):
                return self._focused_idle_pane(
                    fresh,
                    pane_id,
                    say=(
                        "The agent pane is focused. Something is still running "
                        "in it, so it was left alone - run `hive-ide chat` from "
                        "that pane once you can see what it is."
                    ),
                )
            fresh = self._canonicalize_launch_argv(fresh)
            if not self.respawn_agent(fresh, pane_id):
                # An unsettled verdict: `respawn_agent` refuses before it kills.
                return self._focused_idle_pane(fresh, pane_id)
            # BEFORE the clear, as `wake_agent` does it. tmux accepting the
            # respawn confirms the SHELL started, not the driver: a missing
            # executable exits 127 at once, and clearing first recorded a
            # sleeping session as awake with nothing running in it. (The open
            # error `respawn_agent` clears is cleared ahead of this on every
            # launch path, `wake_agent` included - pre-existing and shared, so
            # it is named on the plan rather than changed from here.)
            self._confirm_agent_launch(pane_id)
            self.clear_sleep(fresh)
            record = fresh
        focused = self.focus_pane(pane_id)
        woken: dict[str, Any] = {
            "session_id": record["id"],
            "driver": (record.get("driver") or {}).get("id"),
            "opened": "agent-pane",
        }
        if not focused:
            # Reported, not raised, exactly like the launching path's: the driver
            # is running in the pane by now, and an exception saying nothing
            # happened invites a retry that starts a second one on the
            # conversation this one holds.
            woken["focused"] = False
            woken["say"] = (
                f"The agent is running in pane {pane_id}, but tmux would not "
                "focus it; the window may have changed since. Switch to it "
                "yourself. The agent is not affected."
            )
        return woken

    def _focused_idle_pane(
        self, record: dict[str, Any], pane_id: str, *, say: str | None = None
    ) -> dict[str, Any]:
        """Focus a pane this caller may not relaunch, and report what is in it.

        No `clear_sleep` on this return: it leaves no agent running, and the
        record must not say otherwise.

        The window first, for the reason `focus_pane` states: this return's whole
        payload is a sentence telling the person what is in a pane, and a pane
        they cannot see is a sentence about nothing.
        """
        if self.tmux(["select-window", "-t", pane_id]).returncode != 0:
            raise HiveIdeError(f"Could not focus the agent pane {pane_id}.")
        focused = self.tmux(["select-pane", "-t", pane_id])
        if focused.returncode != 0:
            # The pane closed between the listing and here. The modal reads `ok`
            # to decide whether to close, so reporting a focus that did not
            # happen leaves the person looking at an unchanged screen. (Codex
            # round 1. The two launching paths share this gap: those are
            # pre-existing returns with their own callers, left alone
            # deliberately rather than widened on the way past - plan carries it.)
            raise HiveIdeError(
                focused.stderr.strip() or f"Could not focus the agent pane {pane_id}."
            )
        return {
            "session_id": record["id"],
            "driver": (record.get("driver") or {}).get("id"),
            "opened": "existing-agent-pane",
            "agent_running": False,
            "say": say
            or (
                "The agent pane is focused, but no agent is running in it. "
                "Run `hive-ide chat` from that pane to start one."
            ),
        }

    def _agent_shell_has_live_driver_child(self, record: dict[str, Any]) -> bool:
        """Is a driver alive under the agent pane's shell? Unknown counts as yes.

        `repair` owns this reader and the tests that patch it by name; imported
        here rather than moved, because `repair` imports this module.
        """
        from .repair import SessionRepair

        return SessionRepair(self.store, self)._shell_agent_has_live_driver_child(record)

    def _canonicalize_launch_argv(self, record: dict[str, Any]) -> dict[str, Any]:
        """Re-render a stale `launch_argv` through its driver, as `chat` does.

        The CLI does this for an ordinary `chat` under the same lock, and the
        focus-only branch skips the CLI's launch preparation on purpose - it
        must not refuse because the driver is missing from the POPUP's PATH,
        when the command runs in the pane with the pane's PATH. Skipping the
        canonicalization with it was an accident: Codex launched a stale Codex
        record from the row and got a house flag with no conversation reference
        at all, where ordinary `chat` restores the resume.

        The same executable only, for the reason stated at the CLI's copy:
        re-rendering another program's command is substitution, not
        canonicalization. Silent on anything it cannot settle - this is a
        best-effort repair on the way past, never a gate.
        """
        driver_record = record.get("driver") or {}
        driver_id = driver_record.get("id")
        reference = AgentResumeState.reference_from_driver(driver_record)
        if not driver_id or not reference:
            return record
        try:
            definition = self.driver_registry().get(driver_id)
            canonical = definition.resolve(
                name=record.get("name") or "",
                working_dir=str(record.get("working_dir") or ""),
                conversation_reference=reference,
            )
        except (HiveIdeError, UsageError, OSError, ValueError):
            return record
        if (
            list(driver_record.get("launch_argv") or [])[:1]
            == list(canonical.get("launch_argv") or [])[:1]
        ):
            record["driver"] = canonical
            self.store.write("sessions", record["id"], record)
        return record

    def focus_pane(self, pane_id: str) -> bool:
        """Focus `pane_id` and the window holding it, reporting tmux's verdict.

        tmux refuses a pane that closed between a listing and here, and it says
        so only in the return code - which every focus caller in this file used
        to discard, reporting a focus that never happened.

        `select-pane` ALONE only sets the active pane of the pane's OWN window;
        it never moves the client, so focusing a pane in any other window put
        the cursor somewhere the person could not see. That is how waking a
        sleeping session read as having done nothing in 4.1.2: the options modal
        opens from a right-click on a sidebar ROW, which does not switch to that
        session first, so the driver relaunched correctly in a window nobody was
        looking at.

        The window goes FIRST so a refusal leaves nothing behind: a window tmux
        will not select is a window that closed, and its pane closed with it, so
        selecting the pane anyway would be a side effect attached to a reported
        failure.
        """
        if self.tmux(["select-window", "-t", pane_id]).returncode != 0:
            return False
        return self.tmux(["select-pane", "-t", pane_id]).returncode == 0

    def current_chat(
        self, record: dict[str, Any], *, launch: bool = True
    ) -> dict[str, Any]:
        """Focus the session's agent pane, or start its driver here.

        `launch=False` forbids the second only: the driver may still be
        relaunched in the session's own agent pane over tmux - which is what
        waking a sleeping session is - but never in THIS terminal. For a caller
        whose terminal is not its own: the options modal's popup, a hook, a job.
        """
        driver = record.get("driver") or {}
        argv = self._agent_argv(record)
        if not argv:
            raise UsageError("The session has no agent command to resume.")
        # The None is kept: `role_panes` returns it for "could not look", which
        # is not the same answer as "this session has no agent pane", and the
        # focus-only refusal below must not claim the second when it only has
        # the first.
        roles = self.role_panes(record["id"])
        pane_id = (roles or {}).get("agent")
        verdict = self.pane_is_caller(pane_id) if pane_id else None
        # `not launch` joins the verdict. A focus-only caller is never the agent
        # pane itself, so a wrong `True` — which is what an unsettled pane id
        # produces — must not route it past the pane and into the foreground
        # launch at the bottom of this method.
        if pane_id and (verdict is not True or not launch):
            current = self.tmux(
                ["display-message", "-p", "-t", pane_id, "#{pane_current_command}"]
            ).stdout.strip()
            if self.is_shell_agent_pane(record, current):
                # `respawn_agent` relaunches the driver IN THE AGENT PANE,
                # over tmux. Nothing starts in the caller's own terminal, so a
                # focus-only caller may take this path - and it must: waking a
                # sleeping session from the options modal IS this respawn, and
                # the row is the only way a person has to wake one without
                # typing `hive-ide chat` into the pane themselves.
                #
                # What `launch=False` forbids is the FOREGROUND launch at the
                # bottom of this method, which inside `display-popup` starts a
                # driver in the popup and holds it for as long as the agent
                # lives. That guard is still below, untouched.
                #
                # 4.1.0 blocked this respawn as well, and that shipped: every
                # sleeping session answered the chat row with "the pane is
                # focused, but no agent is running in it", and `repair` leaves a
                # sleeping session's exited driver pane alone by design, so the
                # only way back was to type the command into the pane by hand.
                #
                # `respawn_agent` refuses unless the pane is provably NOT the
                # caller's, and refuses before it kills anything, so an
                # unsettled verdict still costs the pane's shell nothing.
                if not launch:
                    # The whole focus-only policy lives in one place, because it
                    # is a policy and not a branch: WHICH idle panes a caller
                    # that is not the person's own terminal may take, and what
                    # it owes a pane it may not.
                    return self._focus_only_wake(record, pane_id)
                if not self.respawn_agent(record, pane_id):
                    # Relaunching kills the pane's shell, which may be this very
                    # terminal: the caller's location is not settled.
                    raise UsageError(
                        "The agent pane is idle but this command may be running "
                        "inside it; run `hive-ide chat` from another pane or a "
                        "plain terminal to relaunch the agent."
                    )
                # The handoff is consumed by `respawn_agent`, which knows what
                # the command it launched carried. Clearing it here cleared it
                # for an ATTACH too, and an attach carries no prompt — so a
                # pending handoff was dropped without ever being delivered.
                self.clear_sleep(record)
                focused = self.focus_pane(pane_id)
                opened: dict[str, Any] = {
                    "session_id": record["id"],
                    "driver": driver.get("id"),
                    "opened": "agent-pane",
                }
                # `focused` and `say` appear only when the selection was
                # REFUSED. A success returns exactly what it returned before, by
                # design: these are pre-existing returns with their own callers
                # and their own assertions, and widening a success shape was not
                # the fault being fixed. Read it as `result.get("focused", True)`.
                if not focused:
                    opened["focused"] = False
                    # Reported, NOT raised. The driver is already running in the
                    # pane: an exception here would tell the caller nothing
                    # happened, and a retry starts a second driver on the
                    # conversation this one holds. The success shape is
                    # deliberately unchanged - `opened` still says what was
                    # opened - and the failure rides alongside it.
                    opened["say"] = (
                        f"The agent is running in pane {pane_id}, but tmux would "
                        "not focus it; the window may have changed since. Switch "
                        "to it yourself. The agent is not affected."
                    )
                return opened
            self.clear_sleep(record)
            focused = self.focus_pane(pane_id)
            existing: dict[str, Any] = {
                "session_id": record["id"],
                "driver": driver.get("id"),
                "opened": "existing-agent-pane",
            }
            # Refusal-only, as above.
            if not focused:
                existing["focused"] = False
                # Also reported rather than raised, for a different reason: this
                # path mutates before it selects (`clear_sleep` has already
                # written the record awake), so an exception would leave the
                # caller believing nothing happened when something did. The
                # agent itself is untouched either way.
                existing["say"] = (
                    f"The agent pane {pane_id} could not be focused; it may have "
                    "closed. Rebuild the window with `hive-ide repair "
                    f"--session-id={record['id']}`."
                )
            return existing
        if not launch:
            # Everything below LAUNCHES a driver and waits on it in the
            # foreground. The options modal's row advertises "focus the agent
            # pane", and its runner captures both pipes inside a
            # `display-popup`, so a driver started here starts IN the popup —
            # Codex reproduced exactly that with the launch stubbed and read
            # back `opened="terminal"`. By here there is no pane left to focus,
            # so the honest answer is to open nothing and say why.
            #
            # Deliberately NOT a caller-identity test like `current_plan`'s.
            # This fallback is legitimate work when a person runs `chat` in a
            # driverless agent pane's own shell — which is what the frame tells
            # them to do — and no identity check separates that person from a
            # popup claiming their pane. What separates them is the caller's
            # INTENT, which only the caller knows, so it is passed in rather
            # than inferred.
            raise CommandOutcome(
                {
                    "ok": False,
                    "reason": "panes_unknown" if roles is None else "no_agent_pane",
                    "session_id": record["id"],
                    "driver": driver.get("id"),
                    "panes_unknown": roles is None,
                    "message": (
                        "Nothing was opened: "
                        + (
                            "this session's panes could not be read, so there is "
                            "no agent pane to focus"
                            if roles is None
                            else "this session has no agent pane to focus"
                        )
                        + ". Rebuild the window with `hive-ide repair "
                        f"--session-id={record['id']}`, or run `hive-ide chat` "
                        "from a terminal of your own to start the agent."
                    ),
                },
                2,
            )
        # Every other launch path goes through this check; this one did not, and
        # it is the path `chat` takes when there is no agent pane or when the
        # caller IS that pane. Running the recorded `--resume` argv there starts a
        # second driver on a conversation another process holds, which is the
        # fault the guard exists for — and a driverless pane is exactly where a
        # user is told to run `chat`.
        # No one-shot input rides on THIS path: two overlapping `chat` calls both
        # run in the foreground for as long as the agent lives, so a prompt
        # cleared only on exit is delivered twice. They stay pending in the store
        # for the window build, which is where one is delivered and spent. Asked
        # of the SELECTION rather than removed from the record — the reconcile
        # inside persists this record, so popping them here erased them for good
        # without either reaching a driver.
        selected = self.prepare_agent_launch(record, deliver_inputs=False)
        # `prepare_agent_launch` reconciles the record: a conversation confirmed
        # gone is dropped, which rewrites `driver` and its argv. `argv` was read
        # before that, so launching it would run the stale `--resume <deleted-id>`
        # while the stored session already says otherwise. Re-read both.
        driver = record.get("driver") or driver
        # Through `_agent_argv` again, not the raw `launch_argv`: this is a launch,
        # so Codex isolation has to apply to the re-read argv exactly as it did to
        # the first one. Reading the raw value here left the one path a driverless
        # pane invites the user to run as the only un-isolated launch in the frame.
        # The SELECTED command. This path assembled its own argv, so it could
        # validate an attach and then execute a resume — a second driver on a
        # conversation that is live in the background, which is the blank pane
        # the holder guard exempts that host FOR. It is also the path a
        # driverless pane tells the user to run.
        argv = list(selected.argv) or argv
        result = subprocess.run(argv, cwd=record["working_dir"])
        if result.returncode != 0:
            # A failed ATTACH never falls back to a fresh conversation: the
            # conversation is running in the background, and starting a new one
            # under this session's name would hide it behind a chat that looks
            # like it.
            #
            # Neither does a failed RESUME, for the same reason one step removed.
            # A launch that promised a conversation and then started a different
            # one is indistinguishable, afterwards, from the promised one having
            # been lost: the new conversation takes the session's name and its
            # pane, the frame records the new id, and the promised one is filed
            # into `resume_history` without a word. Observed 2026-12-03 on the
            # `RFR` session — eight ids, seven of them forty-line stubs, while
            # the 2632-line conversation it kept promising sat untouched on disk.
            # Nothing was lost either time; it was unreachable, which reads as
            # loss and is worse, because nothing reports it.
            #
            # So the fallback is for a launch that promised NOTHING. A fresh
            # start has no conversation to betray, and retrying it bare is the
            # kindness it was written for.
            # `collides_with()`, not `reference or carried`: a configured command
            # can NAME a conversation without this installation having established
            # it as the destination — `["claude", "--resume", "<uuid>"]` with no
            # stored reference leaves both of those None while `named` holds the id.
            # Gating on the narrower pair let exactly that configuration fall back
            # to a fresh chat and report success. The guard already has one answer
            # for "every conversation this command can reach"; this asks it.
            reachable = selected.collides_with()
            promised = reachable[0] if reachable else None
            # ONLY a launch whose destination is established as FRESH may retry.
            # Gating on "no conversation id was found" was too weak: an explicit
            # `claude --resume incident-review` or `claude --continue` names no
            # UUID, so nothing landed in `collides_with()` and the retry ran --
            # substituting a brand-new chat for the one the user asked to continue,
            # which is the whole defect this guard exists to stop. `LAUNCH_UNKNOWN`
            # is precisely "the destination cannot be established" and the drivers
            # module already refuses to fold it into either other kind; honouring
            # that here is `unknown-is-not-a-verdict` applied to a launch. Attach
            # is excluded by construction, since it is never FRESH.
            if driver.get("id") == "claude" and selected.kind == LAUNCH_FRESH:
                # RE-READ before retrying. `selected` was resolved before the agent
                # started, and a fresh launch ACQUIRES a conversation while it runs
                # -- the hook writes the id as soon as the first turn lands. So a
                # user can open a fresh chat, talk for an hour, hit a crash, and the
                # pre-run verdict still says "there is nothing here to lose", which
                # permits the retry to open a SECOND chat under the same name. That
                # is the same defect as replacing a resumed conversation, one step
                # later in time, and a stale read is what hides it.
                current = self.store.read("sessions", record["id"]) or record
                acquired = (
                    ((current.get("driver") or {}).get("resume") or {}).get("reference")
                )
                if acquired:
                    # Reported as what it is -- acquired mid-run, not resumed -- so
                    # the message never claims a destination this launch was given.
                    raise HiveIdeError(
                        f"{argv[0] if argv else 'The agent'} exited with status "
                        f"{result.returncode} (in {record['working_dir']}). It "
                        f"started fresh and took conversation {acquired} while it "
                        f"ran, so Hive did not start a second conversation in its "
                        f"place."
                    )
                fallback_argv = ["claude"]
                name = " ".join(str(record.get("name") or "").split())
                if name:
                    fallback_argv.extend(["--name", name])
                fallback = subprocess.run(fallback_argv, cwd=record["working_dir"])
                if fallback.returncode == 0:
                    self.clear_sleep(record)
                    self._clear_open_error(record)
                    return {
                        "session_id": record["id"],
                        "driver": driver.get("id"),
                        "opened": "claude",
                    }
            # What may be NAMED back to the user is only a reference this
            # installation established -- `selected.reference`. `collides_with()`
            # also reports ids merely SCANNED out of the command, and that scan
            # matches any UUID-shaped argument, `--token=<uuid>` included; printing
            # the first of those to stderr would publish a credential. So the
            # message names the destination when we promised one, and otherwise
            # says a conversation is still pointed at without quoting it.
            established = selected.reference if selected.reference in (reachable or ()) else None
            if promised:
                # Says only what was OBSERVED. "The conversation is untouched" was
                # a claim this code cannot support: the user may have resumed, talked
                # for an hour and then hit a crash, and a hook can move the reference
                # while the agent runs. What is true is the exit status, that no
                # second conversation was started, and where the session still points.
                #
                # The command itself is NOT echoed. A configured driver can carry a
                # credential in its arguments (`--token …`), and this message goes to
                # stderr. The executable and the exit status identify the launch
                # without printing arbitrary argv.
                # Says what Hive ATTEMPTED, not what the session points at NOW.
                # `established` was resolved BEFORE the agent ran, so a concurrent
                # `attach-conversation` can persist a different reference while it
                # runs -- and then "this session still points at X" is a
                # present-tense claim about state this code last saw minutes ago.
                # The attempt is a fact we observed; the current pointer is not.
                tried = (
                    f"was resuming {established}" if established
                    else "was resuming the conversation its command names"
                )
                raise HiveIdeError(
                    f"{argv[0] if argv else 'The agent'} exited with status "
                    f"{result.returncode} (in {record['working_dir']}). Hive did not "
                    f"start a second conversation in its place; it {tried}."
                )
            raise HiveIdeError(f"The agent exited with status {result.returncode}.")
        self.clear_sleep(record)
        self._clear_open_error(record)
        return {
            "session_id": record["id"],
            "driver": driver.get("id"),
            "opened": "terminal",
        }

    def clear_sleep(self, record: dict[str, Any]) -> bool:
        if (record.get("sleep") or {}).get("state") != "sleeping":
            return False
        current = self.store.find_session(record["id"])
        if current is None:
            return False
        current.pop("sleep", None)
        current["last_active"] = utc_now()
        self.store.write("sessions", current["id"], current)
        self.store.delete("status", current["id"])
        return True

    @classmethod
    def is_shell_agent_pane(
        cls, record: dict[str, Any], current_command: str
    ) -> bool:
        driver = record.get("driver") or {}
        return driver.get("id") != "term" and Path(current_command).name in cls.SHELL_COMMANDS

    def agent_pane_command(self, record: dict[str, Any]) -> str | None:
        pane_id = (self.role_panes(record["id"]) or {}).get("agent")
        if not pane_id:
            return None
        result = self.tmux(
            ["display-message", "-p", "-t", pane_id, "#{pane_current_command}"]
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def agent_pane_pid(self, record: dict[str, Any]) -> int | None:
        pane_id = (self.role_panes(record["id"]) or {}).get("agent")
        if not pane_id:
            return None
        return self.pane_pid(pane_id)

    def driver_registry(self) -> DriverRegistry:
        """The drivers THIS installation defines, declarative ones included.

        The guard re-renders a session's launch whenever it changes its
        conversation reference, and `resolve()` is the only renderer. Rendering
        from the bundled registry would quietly rewrite a declarative driver's
        own executable and flags into the bundled shape — reported in review
        with a configured `/custom/claude` becoming a bare `claude`. Read the
        config the way the hook receiver does; a config that will not load
        leaves the bundled set, which is what every caller had before.
        """
        try:
            return configured_registry(
                load_config(config_path(self.config_file)), plugins=True
            )
        except (HiveIdeError, OSError, ValueError):
            return DriverRegistry()

    def select_launch(
        self,
        record: dict[str, Any],
        *,
        rows: list[tuple[int, int, str]] | None = None,
        deliver_inputs: bool = True,
    ) -> LaunchTarget:
        """Choose the command this frame will run for `record`, ONCE.

        Every launch decision downstream reads this value instead of deriving
        its own: validation, the two collision guards, the command tmux is
        given, and the cleanup that runs once the panes exist. Deriving it twice
        is the defect this closes. `prepare_agent_launch` read the background
        host and `_agent_command` read it again, so a host appearing in between
        made validation and execution disagree: validation passed, the command
        became an `attach`, and the one-shot prompt it carried went nowhere while
        the command reported success (review round 4). That was fixed by adding a
        second check beside the first; one decision is the fix.

        Call it AFTER `ConversationGuard` has reconciled the record — it reports
        the destination of the command as it now stands, not of a candidate.
        """
        driver = record.get("driver") or {}
        driver_id = driver.get("id")
        driver_id = driver_id if isinstance(driver_id, str) and driver_id else None
        # Only a launch that names a conversation can attach to one or collide
        # over one, and reading the process table costs a `ps` — which the window
        # build did not pay before this selection existed. Both the attach
        # decision and the holder check used to return before reading it.
        named = bool(AgentResumeState.reference_from_driver(driver))
        if named and rows is None:
            rows = ConversationHolders.snapshot()
        attach = self._attach_argv(driver, rows=rows) if named else None
        if attach:
            # The attach wins even with a one-shot prompt pending. It cannot
            # carry the prompt — so the prompt stays unspent for the next real
            # launch, which is what `carries_a_prompt` tells the cleanup — but
            # the alternative was worse in both directions: suppressing the
            # attach resumed instead, putting a SECOND driver on a conversation
            # whose host is live, and the window build then cleared the prompt
            # as soon as tmux made the panes. A caller that PROMISED to deliver
            # a prompt refuses on this kind instead; an ordinary open gets the
            # pane it asked for.
            return LaunchTarget(
                LAUNCH_ATTACH,
                driver_id,
                AgentResumeState.reference_from_driver(driver),
                None,
                tuple(attach),
            )
        kind, destination, may_land = self._stored_destination(record, driver_id)
        stored = AgentResumeState.reference_from_driver(driver)
        carried = (
            stored
            if kind != LAUNCH_RESUME
            and stored
            and (
                any(stored in str(part) for part in driver.get("launch_argv") or [])
                # `claude --continue` names no id and may still rejoin the
                # conversation the record holds — on main the guards asked about
                # that reference, and reading the command as fresh dropped the
                # protection for a launch that can genuinely collide.
                or may_land
            )
            else None
        )
        # `deliver_inputs=False` renders the same command WITHOUT the one-shot
        # prompt. It is for a caller that must not spend one — the foreground
        # `chat`, where two overlapping calls would each carry it. Asked for by
        # the caller rather than taken off the record: this record is the one
        # `ConversationGuard` has just reconciled and PERSISTED, so stripping it
        # here wrote the stripped copy back and erased a pending handoff and
        # launch prompt for good, with neither reaching a driver (review round 7,
        # a P1 in the fix for round 6).
        argv = (
            self.agent_launch_argv(record)
            if deliver_inputs
            else self._agent_argv(record)
        )
        # Every id the STORED command names. `conversation_ids_in` reads only a
        # token that IS an id or the value half of `--flag=<id>`, and the stored
        # argv is the command before this frame appends a one-shot prompt — so a
        # prompt that merely quotes a conversation id is not evidence that this
        # launch can reach it.
        #
        # Asked of EVERY kind, not only an unestablished destination. A
        # configured `command` of `["claude", "--resume", B]` with
        # `resume_strategy: none` classifies as FRESH — the stored reference is
        # not in the rendered argv, so nothing corroborates a resume — while the
        # command resumes B all the same. Scoping the scan to UNKNOWN left that
        # launch with no candidates at all.
        #
        # Minus the name this renderer generated: `claude --resume A --name <B>`
        # is a session NAMED after some other conversation, which the display
        # name puts in the argv while the command provably resumes A. The name
        # is ours, so excluding it needs no driver-CLI knowledge — and without
        # the exclusion an ordinary resume was refused because somebody else was
        # on the conversation this session is merely named after.
        #
        # The known bound: an id that is not UUID-shaped is invisible to the
        # scan, so a `resume_argv` of `["codex", "resume", "project-chat"]`
        # names a conversation nothing here can see. Finding which positional of
        # a driver's own CLI is a session selector needs the per-driver option
        # knowledge the `-c` task carries; `resume_vouched` already stops such a
        # driver promising anything.
        named = tuple(
            sorted(
                conversation_ids_in(driver.get("launch_argv"))
                - {destination, str(record.get("name") or "")}
            )
        )
        return LaunchTarget(
            kind, driver_id, destination, carried, tuple(argv), named
        )

    @staticmethod
    def _selects_for_itself(argv: Any) -> bool:
        """Does this command choose a conversation on its own terms?

        Then no id in it is a destination. The option list is
        `ConversationHolders.OVERRIDING_SELECTION_OPTIONS`, shared with the
        holder path so there is one place this driver-CLI knowledge lives — and,
        as there, it can only ever REFUSE an answer, never authorize one.
        """
        return any(
            str(part) in ConversationHolders.OVERRIDING_SELECTION_OPTIONS
            for part in (argv or [])
        )

    @classmethod
    def _may_land_on_the_records_reference(cls, rendered: dict[str, Any]) -> bool:
        """Could this command end up on the conversation the record names?

        Not the same question as its destination. A command that selects for
        itself, or one whose whole strategy is to continue a WORKSPACE, may well
        reopen the conversation the record holds while naming nothing — so a
        collision guard is still given that reference, even though nothing can be
        PROMISED through it. A configured wrapper reached this by its own
        continuation word (`["wrapper", "reopen"]`), which no option list knows.

        Both answers come from the RENDERED result, never from an attribute of
        the definition: a plugin returns `resume.strategy` from `resolve()`
        without necessarily carrying a `resume_strategy` attribute at all, and
        reading the attribute lost the reference for exactly the plugin-shaped
        driver this protects.
        """
        resume = rendered.get("resume") if isinstance(rendered, dict) else None
        strategy = resume.get("strategy") if isinstance(resume, dict) else None
        return cls._selects_for_itself(rendered.get("launch_argv")) or (
            strategy == "workspace_continue"
        )

    def _stored_destination(
        self, record: dict[str, Any], driver_id: str | None
    ) -> tuple[str, str | None, bool]:
        """Where the record's STORED command lands, per the renderer that made it.

        UNKNOWN for a command this installation did not generate — a configured
        wrapper, a plugin not loaded here, a record from another version. Reading
        such a command through our own rendering is the reading half of the
        mistake `ConversationGuard.launch_is_ours` guards on the writing half: it
        would take a wrapper's own executable, flags and store selection to be
        the ones we would have produced, and report a destination from them.
        """
        driver = record.get("driver") or {}
        if driver_id is None:
            return (LAUNCH_UNKNOWN, None, True)
        try:
            definition = self.driver_registry().get(driver_id)
        except HiveIdeError:
            return (LAUNCH_UNKNOWN, None, True)
        name = str(record.get("name") or "")
        working_dir = str(record.get("working_dir") or self.store.workspace_key)
        ours = definition.resolve(
            name=name,
            working_dir=working_dir,
            conversation_reference=AgentResumeState.reference_from_driver(driver),
        )
        # Compared with this driver's own launch flags filtered out of both
        # sides. They are what this package adds at the execution boundary
        # (`_agent_argv` inserts Codex isolation into a stored pre-fix argv), so
        # a record saved before one was introduced differs from the current
        # rendering by exactly that flag — and reading it as a command we did not
        # generate refused a `wake` on every legacy Codex session.
        flags = set(getattr(definition, "launch_flags", None) or [])

        def comparable(argv: Any) -> list[str]:
            return [a for a in (list(argv or [])) if a not in flags]

        stored = comparable(driver.get("launch_argv"))
        if stored == comparable(ours.get("launch_argv")):
            # `rendered_destination` makes the self-selecting-option call itself,
            # so the guard's adoption path gets it too.
            kind, destination = rendered_destination(ours)
            return (kind, destination, self._may_land_on_the_records_reference(ours))
        # No branch of ours rendered this command. There is no third case to
        # handle: every writer renders with the reference the record holds, so a
        # stored argv matching the FRESH rendering while the metadata names a
        # conversation is not a state this package can reach — and a guard for a
        # path nothing reaches is a guard no test can observe.
        return (LAUNCH_UNKNOWN, None, True)

    def prepare_agent_launch(
        self,
        record: dict[str, Any],
        *,
        expect_reference: str | None = None,
        deliver_inputs: bool = True,
    ) -> LaunchTarget:
        """Drop confirmed-gone conversation refs, and refuse a held conversation.

        Every driver launch goes through here — `respawn_agent` and the window
        `build` both call it — which is why the collision check lives here rather
        than in either caller. Putting it in `respawn_agent` alone left `open`
        exposed, and `open` is the path that produced the original fault.
        """
        try:
            ConversationGuard(self.store, registry=self.driver_registry()).check(
                record, working_dir=self.safe_working_dir(record), apply=True
            )
        except (HiveIdeError, OSError):
            # A failed reconcile must never stop a window from opening.
            pass
        # One snapshot for the whole launch: the attach decision and the holder
        # check below must not read the process table twice, or they can disagree
        # about the same instant. Taken here only when there is a conversation to
        # read it for; `select_launch` takes its own when called on its own.
        rows = (
            ConversationHolders.snapshot()
            if AgentResumeState.reference_from_driver(record.get("driver") or {})
            else None
        )
        target = self.select_launch(
            record, rows=rows, deliver_inputs=deliver_inputs
        )
        if expect_reference is not None and AgentResumeState.reference_from_driver(
            record.get("driver") or {}
        ) != expect_reference:
            # A caller that already PROMISED this conversation. `wake` validates
            # a reference and the reconcile above runs again at launch time, so
            # a transcript deleted in between would have the launch start a
            # fresh conversation and deliver the caller's one-shot prompt into
            # it while the command reported success. A per-request decision is
            # threaded to the place that can still refuse, rather than checked
            # where another reconcile can follow it.
            raise HiveIdeError(
                "The conversation this launch promised is no longer available; "
                "nothing was started."
            )
        if (
            deliver_inputs
            and record.get("launch_prompt")
            and target.kind == LAUNCH_ATTACH
        ):
            # A background host for this conversation appeared, so the launch is
            # an attach — and an attach carries no argv, so this prompt cannot
            # ride on it. Refused for EVERY caller, not only one that promised a
            # reference: an ordinary open with a prompt pending used to resume
            # instead, which starts a second driver on the live conversation,
            # and then cleared the prompt as soon as the panes existed.
            raise HeldConversationError(
                "The conversation is now running in the background, and an "
                "attach carries no prompt; nothing was started."
            )
        if expect_reference is not None and (
            target.kind != LAUNCH_RESUME or target.reference != expect_reference
        ):
            # The promised conversation is still the one the record names, but
            # the command would not go there: a `resume_strategy: none` driver
            # carries a reference it cannot resume, and an opaque wrapper's
            # destination cannot be established at all. Both used to pass this
            # gate, because it compared the record's metadata and a metadata
            # reference is not a destination. Checked AFTER the comparison above
            # so a conversation that simply went away still says so.
            raise HiveIdeError(
                "This session's launch would "
                + (
                    "start a new conversation rather than resume the one promised"
                    if target.kind == LAUNCH_FRESH
                    else "run a command this installation did not generate, so "
                    "where it would land cannot be established"
                )
                + "; nothing was started."
            )
        self.refuse_owned_conversation(record, target)
        self.refuse_held_conversation(record, target, rows=rows)
        return target

    def refuse_owned_conversation(
        self, record: dict[str, Any], target: LaunchTarget | None = None
    ) -> None:
        """Raise when the launch would join a conversation another session is ON.

        The holder guard below asks the PROCESS TABLE, and a sleeping session has
        no process — so it cannot answer for one. That gap is reachable now that
        ownership is decided by what a session is on rather than by what its argv
        says, which is correct and has this consequence: a session that moves
        from X to Y stops owning X, another session may legitimately attach X,
        and the first session's stored `--resume X` is left behind. When Y is
        later deleted the guard forgets Y and the stale argv is all that remains
        — and it resumes the other session's conversation. On the `wake` path
        that delivers a one-shot prompt into someone else's chat.
        """
        # The selected command's destination, not the record's metadata: a
        # `resume_strategy: none` driver keeps a reference it cannot resume, and
        # refusing on it blocks a command that was never a collision. Searching
        # the argv for the reference was the first fix for that and was too
        # coarse in both directions — a session NAMED after a conversation put
        # the id in a fresh launch's argv, and `agy -c` joins a conversation its
        # argv never names. An `attach` IS a destination and is checked here too:
        # joining a background session another session is on is the same
        # collision as resuming it.
        target = self.select_launch(record) if target is None else target
        driver_id = target.driver_id
        if not driver_id:
            return
        # Every conversation the command names, not only the one it promises:
        # the owner of a second id in an uninterpretable command is as much a
        # collision as the owner of the first, and asking about one of the two
        # let an ordinary open start a second driver on the other. In the order
        # `collides_with` gives, so the primary is what a refusal names when
        # both are owned.
        for reference in target.collides_with():
            owner = self.store.find_conversation_owner(
                driver_id=driver_id,
                reference=reference,
                exclude_session_id=record.get("id"),
            )
            if owner is None:
                continue
            # Refuses rather than silently dropping the reference. Dropping would
            # start a fresh chat under a name the user recognizes, which is the
            # failure they would NOT look for; a refusal that names the other
            # session is the one they can act on. `ConversationGuard` has already
            # had its chance to move this launch somewhere legitimate, and reaching
            # here means it could not.
            raise HeldConversationError(
                f"Conversation {reference[:8]} belongs to "
                f"{owner.get('name') or owner.get('id')}; not starting a second agent "
                "on it. Give this session another conversation with "
                f"`hive-ide attach-conversation --session-id={record['id']} "
                "--reference=<id>`, or start a fresh one by clearing this session's "
                "stored conversation."
            )

    def refuse_held_conversation(
        self,
        record: dict[str, Any],
        target: LaunchTarget | None = None,
        *,
        rows: list[tuple[int, int, str]] | None = None,
    ) -> None:
        """Raise when a process outside this session's own agent pane holds the
        conversation this launch would join.

        Starting a second driver on one conversation is what produced a session that
        looked frozen: the orphan went on holding it, the fresh `--resume` never
        painted, and the pane kept its stale frame. Raising rather than returning
        lets `open` record it per session in `failed`, so it is reported instead of
        silently skipped.

        Four things are deliberately NOT a refusal, because each would block a
        launch the user asked for:

        - the session's own agent pane, whose driver this launch is replacing;
        - an unreadable process table, which is not proof of anything — refusing
          every relaunch there would make the IDE unopenable;
        - a pane whose pid tmux will not report, since without it the session's own
          driver cannot be told from an outside one, and treating "unknown" as
          "outside" blocks a healthy session from relaunching;
        - a BACKGROUND session host, which holds the conversation because the user
          backgrounded it on purpose. That is not a collision to refuse but a
          session to attach, and `_agent_command` launches `attach` for it. Refusing
          it instead made a perfectly live session unopenable and, because the raise
          lands mid-`build`, left a half-built window behind on every retry.

        Reads the LAUNCH's reference, not the session's, and may do so because
        of where it runs: `prepare_agent_launch` reconciles the record through
        `ConversationGuard` before any of this, so by here the launch names the
        conversation this launch is about to join. That is the question a
        collision check asks — who else is on the conversation we are joining —
        and it is not the same as `AgentResumeState.session_reference`, which
        answers what the session is on right now.
        """
        # Keyed on the SELECTED command's destination, from the same snapshot
        # the command was chosen in. Reading the record's metadata instead
        # refused an ordinary fresh `claude` because some other process held a
        # reference the stored command would not have resumed, and left the
        # attach exemption deciding from a second read of the process table.
        # A destination this installation cannot establish declines to refuse,
        # for the reason the unreadable process table does: refusing on a guess
        # makes a session unopenable, and repair and `verify` still report the
        # holder.
        target = self.select_launch(record, rows=rows) if target is None else target
        references = target.collides_with()
        if not references:
            return      # before tmux and before `ps`: nothing to ask about
        agent_pane = (self.role_panes(record["id"]) or {}).get("agent")
        exclude = self.pane_pid(agent_pane) if agent_pane else None
        if agent_pane and exclude is None:
            return      # cannot establish ownership; do not refuse on a guess
        # One snapshot and one pane exclusion for every candidate: two reads of
        # the process table can disagree about the same instant, and the second
        # would cost a `ps` per conversation the command names.
        rows = ConversationHolders.snapshot() if rows is None else rows
        for reference in references:
            held = ConversationHolders.holders(
                reference, exclude_tree=exclude, rows=rows
            )
            # A background session is attachable, so it is not a conflict. The
            # exemption covers the host AND its children, because the host's child
            # is usually the real driver and carries no marker of its own. Only
            # holders that would genuinely collide with a fresh driver can refuse a
            # launch.
            if target.kind == LAUNCH_ATTACH:
                # Exempt only for a launch that is actually attaching. The exemption
                # exists because an attach JOINS that host deliberately — but a
                # queued `--resume` released after a host appeared is the collision
                # this guard is for, and exempting it there let a second driver
                # start on a live conversation. An attach has ONE destination and
                # names nothing else (`named` is set only for an unestablished
                # one), so this exempts a host for the conversation being joined
                # and never for a second id beside it.
                backgrounded = ConversationHolders.background_tree(reference, rows=rows)
                held = [h for h in held if h["pid"] not in backgrounded]
            if not held:
                continue
            who = ", ".join(
                f"pid {h['pid']}" + (" (orphaned)" if h["orphaned"] else "") for h in held
            )
            raise HeldConversationError(
                f"Conversation {reference[:8]} is already held by {who}; not starting a "
                "second agent on it. A second driver on one conversation leaves the pane "
                "permanently blank. Stop that process, or give this session another "
                "conversation with `hive-ide attach-conversation --session-id="
                f"{record['id']} --reference=<id>`."
            )

    def pane_pid(self, pane_id: str) -> int | None:
        """The pane's root process, or None when tmux will not say.

        `None` is UNKNOWN, not "no process": tmux declining to answer and a pane
        with nothing in it are different states, and callers that stale-check a
        lease depend on the difference. There used to be an identical private
        `_pane_pid` beside this, which other modules reached through instead --
        `pane_lease` among them, which is what a public one is for.
        """
        result = self.tmux(["display-message", "-p", "-t", pane_id, "#{pane_pid}"])
        if result.returncode != 0:
            return None
        raw = result.stdout.strip()
        return int(raw) if raw.isdigit() else None

    def respawn_agent(
        self,
        record: dict[str, Any],
        pane_id: str,
        *,
        expect_reference: str | None = None,
    ) -> bool:
        """Relaunch the driver in the agent pane.

        False, and nothing killed, unless the pane is provably not the caller's.

        `prepare_agent_launch` refuses a conversation another process already holds;
        see `refuse_held_conversation`. It lives there rather than here because the
        window `build` launches drivers too, and a check in this method alone left
        that path — the one the original fault came through — unguarded.
        """
        if self.pane_is_caller(pane_id) is not False:
            return False
        selected = self.prepare_agent_launch(record, expect_reference=expect_reference)
        result = self.tmux(
            [
                "respawn-pane",
                "-k",
                "-t",
                pane_id,
                "-c",
                self.safe_working_dir(record),
                *self._environment(record, role="agent"),
                *self._driver_argv(self._agent_command(record, selected)),
            ]
        )
        if result.returncode != 0:
            raise HiveIdeError(result.stderr.strip() or "Could not reopen the agent pane.")
        self._forget_launch_looks()
        if (
            selected.carries_a_prompt()
            and self._delivered_inputs(record)
            and self._launch_failure(pane_id) is None
        ):
            # What the launched command carried is spent; an attach carried
            # nothing, and its prompt stays pending for the next real launch.
            #
            # Spent only once the launch is not refuted. tmux accepting the
            # respawn confirms the SHELL started, so a missing driver executable
            # printed exit 127 while this cleared the one instruction the launch
            # was for — and repair comes through here for an exited driver pane,
            # so fixing the executable and retrying had nothing left to deliver.
            # The observation costs a settle wait, which is why it is asked
            # only when the RECORD has an undelivered input. `carries_a_prompt`
            # is a property of the command — true for every ordinary resume —
            # so asking on that alone made every respawn and every immediate
            # build wait two seconds for nothing. Not a refusal —
            # the pane was respawned either way, and the caller that needs the
            # failure raised still calls `_confirm_agent_launch`.
            self._clear_consumed_handoff(record)
        # The driver this session could not start is now running, so the recorded
        # open error is spent. `hive-ide chat` is what the held-conversation refusal
        # tells the user to run; leaving the error behind would mark the session
        # broken after the user had fixed it.
        self._clear_open_error(record)
        return True

    def wake_agent(
        self, record: dict[str, Any], *, expect_reference: str | None = None
    ) -> str:
        """Launch a woken session's driver through the ordinary launch paths.

        The caller has already cleared the sleep state and stored the one-shot
        launch prompt, so `_agent_command` resumes the conversation with the
        prompt as its last argv. No window: `build` makes one. A window (the
        sleeping shell in its agent pane): `respawn_agent` relaunches that pane.
        Nothing is typed into any pane. Returns "built" or "respawned".
        """
        target = self.windows().get(record["id"])
        if not target:
            target = self.build(record, expect_reference=expect_reference)
            self._confirm_agent_launch((self._role_panes_in_window(target) or {}).get("agent"))
            return "built"
        roles = self._role_panes_in_window(target)
        pane_id = (roles or {}).get("agent")
        if not pane_id:
            raise HiveIdeError(
                "The session window's agent pane could not be found; run "
                "`hive-ide repair` and retry."
            )
        if not self.respawn_agent(record, pane_id, expect_reference=expect_reference):
            raise HiveIdeError(
                "The agent pane may be the pane this command runs in; run wake "
                "from another pane or a plain terminal."
            )
        # No second clear here. `respawn_agent` knows what the command it
        # launched carried and whether the launch was refuted; repeating the
        # clear from outside spent an input the launch had deliberately kept —
        # the same mistake `chat` made for an attach.
        self._confirm_agent_launch(pane_id)
        return "respawned"

    #: How many driver launches `open` lets start together, and the gap it leaves
    #: before the next batch. Sized for the cost of ONE start, not of a frame: a
    #: `claude --resume` of a large conversation is a node boot, a transcript
    #: parse and two Hive session-start hooks, and a 17-session workspace used to
    #: run sixteen of those at once while the user waited on the one window they
    #: had switched to. The window the user lands on is never gated, so these
    #: govern only the agents nobody is looking at yet.
    LAUNCH_BATCH = 3
    LAUNCH_BATCH_SECONDS = 4.0

    LAUNCH_SETTLE_SECONDS = 2.0
    LAUNCH_POLL_SECONDS = 0.2
    LAUNCH_FAILED_MARKER = "hive-ide: driver command failed with exit"

    #: What this frame's last look at a just-launched pane found, as
    #: (pane, failure). Dropped by `_forget_launch_looks` the moment this frame
    #: launches anything again, so it can only ever answer for the launch it was
    #: made about. One launch is observed ONCE — see `_launch_failure`.
    _launch_looked_at: tuple[str, str | None] | None = None

    def _forget_launch_looks(self) -> None:
        """Called by every launch site right after tmux has started something:
        what was known about that pane was about the PREVIOUS launch."""
        self._launch_looked_at = None

    def _launch_failure(self, pane_id: str | None) -> str | None:
        """What `pane_id` says about the driver just launched there, or None.

        `respawn-pane` and `split-window` succeed as soon as tmux starts `sh`, so
        a driver that is not on PATH (exit 127) still looked like a launch. The
        agent command prints `LAUNCH_FAILED_MARKER` and execs a shell on a
        non-zero exit, so the pane stays alive: the marker is the evidence, with
        `pane_dead` for a pane whose shell itself died. Bounded by
        `LAUNCH_SETTLE_SECONDS`, and a pane tmux will not describe is not
        evidence of failure, so it never reports one on a guess — which makes
        None "nothing refutes this launch", not "the driver is up".

        The marker must OPEN its line: the launcher prints it with `printf` on a
        line of its own, while a handoff banner prints the session's active task
        into the same pane — so matching it anywhere in a line let an
        instruction that quotes the diagnostic read as the diagnostic, and a
        launch that had in fact delivered it kept it for a second delivery.

        Observed once per launch: the verdict is remembered for the pane and
        thrown away by `_forget_launch_looks` as soon as this frame launches
        anything again, so a later launch in the same pane is a new question.
        Two looks at one launch can honestly disagree — the failed driver execs
        a shell, and a pane cleared or scrolled in between reads as healthy —
        and then the caller that spends the one-shot input and the caller that
        reports the launch answer differently about the same launch. The first
        look decides for both.
        """
        if not pane_id:
            return None
        if self._launch_looked_at is not None:
            looked_at, remembered = self._launch_looked_at
            if looked_at == pane_id:
                return remembered
        failure: str | None = None
        deadline = time.monotonic() + self.LAUNCH_SETTLE_SECONDS
        while failure is None:
            state = self.tmux(
                ["display-message", "-p", "-t", pane_id, "#{pane_dead}\t#{pane_dead_status}"],
                timeout=1,
            )
            dead, _, status = state.stdout.strip().partition("\t")
            if state.returncode == 0 and dead.strip() == "1":
                failure = f"The agent exited at launch (status {status.strip() or '?'})."
                break
            shown = self.tmux(["capture-pane", "-p", "-J", "-t", pane_id], timeout=1)
            if shown.returncode == 0:
                for line in shown.stdout.splitlines():
                    if line.strip().startswith(self.LAUNCH_FAILED_MARKER):
                        hint = " (127: the driver was not found on the launch PATH)" if line.strip().endswith(" 127") else ""
                        failure = f"The agent exited at launch: {line.strip()}{hint}."
                        break
            if failure is not None:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(self.LAUNCH_POLL_SECONDS)
        self._launch_looked_at = (pane_id, failure)
        return failure

    def _confirm_agent_launch(self, pane_id: str | None) -> None:
        """Raise when the driver just launched in `pane_id` exits at once."""
        failure = self._launch_failure(pane_id)
        if failure:
            raise HiveIdeError(failure)

    def sleep_agent(self, record: dict[str, Any]) -> dict[str, Any]:
        driver = record.get("driver") or {}
        if driver.get("id") == "term":
            raise UsageError("Terminal sessions do not have an agent to sleep.")
        pane_id = (self.role_panes(record["id"]) or {}).get("agent")
        if not pane_id:
            return {
                "session_id": record["id"],
                "driver": driver.get("id"),
                "window_existed": record["id"] in self.windows(),
                "agent_pane_existed": False,
                "memory_released": False,
            }
        command = self._sleeping_agent_command()
        result = self.tmux(
            [
                "respawn-pane",
                "-k",
                "-t",
                pane_id,
                "-c",
                self.safe_working_dir(record),
                *self._environment(record, role="agent"),
                "sh",
                "-c",
                command,
            ]
        )
        if result.returncode != 0:
            raise HiveIdeError(result.stderr.strip() or "Could not sleep the agent pane.")
        return {
            "session_id": record["id"],
            "driver": driver.get("id"),
            "window_existed": True,
            "agent_pane_existed": True,
            "memory_released": True,
        }

    def sidebar_refresh_target(self, record: dict[str, Any]) -> str | None:
        """The sidebar pane that a refresh would respawn, or None when no respawn
        is needed or allowed. Read-only, so a caller can announce the respawn
        before `refresh_sidebar_if_needed` performs it."""
        pane_id = (self.role_panes(record["id"]) or {}).get("sidebar")
        if not pane_id or self.pane_is_caller(pane_id) is not False:
            return None
        if not self._sidebar_needs_refresh(pane_id, record):
            return None
        return pane_id

    def refresh_sidebar_if_needed(self, record: dict[str, Any]) -> bool:
        pane_id = self.sidebar_refresh_target(record)
        if not pane_id:
            return False
        return self.respawn_role_pane(record, "sidebar", pane_id)

    @serialized
    def respawn_role_pane(
        self,
        record: dict[str, Any],
        role: str,
        pane_id: str,
        *,
        force: bool = False,
        _lease_restore: bool = False,
    ) -> bool:
        """Relaunch one sidebar/plan pane in place, in the session's own environment.

        The pane keeps its id and position; only its process is replaced, and the
        replacement is spawned with this record's `HIVE_IDE_*` variables rather
        than whatever the tmux session environment inherited from the first window.
        Returns False (does nothing) unless the pane is provably not the caller's
        own and the role has an in-place command.
        """
        if not _lease_restore:
            PaneLeases(self).check(record["id"], role, force=force)
        commands = {
            "sidebar": self._sidebar_command,
            "plan": self._plan_command,
        }
        builder = commands.get(role)
        if builder is None or self.pane_is_caller(pane_id) is not False:
            return False
        result = self.tmux(
            [
                "respawn-pane",
                "-k",
                "-t",
                pane_id,
                "-c",
                self.safe_working_dir(record),
                *self._environment(record, role=role),
                "sh",
                "-c",
                builder(record),
            ]
        )
        if result.returncode != 0:
            raise HiveIdeError(
                result.stderr.strip() or f"Could not respawn the {role} pane."
            )
        self.tmux(["set-option", "-p", "-t", pane_id, "@hive_ide_pane", role])
        if role == "sidebar":
            self._tag_sidebar_source(pane_id, record)
        title = (
            self._plan_title(record)
            if _lease_restore and role == "plan"
            else self._pane_titles(record)[role]
        )
        self.tmux(["select-pane", "-T", title, "-t", pane_id])
        self.tmux(["set-option", "-p", "-t", pane_id, "@hive_ide_title", title])
        return True

    def _sidebar_needs_refresh(self, pane_id: str, record: dict[str, Any]) -> bool:
        marker = self.tmux(
            ["display-message", "-p", "-t", pane_id, "#{@hive_ide_sidebar_source}"]
        )
        if marker.returncode != 0:
            return self._sidebar_wrapper_is_stale(pane_id)
        value = marker.stdout.strip()
        if "\n" in value or "\t" in value:
            return self._sidebar_wrapper_is_stale(pane_id)
        if value != self._sidebar_source_marker(record):
            return True
        return self._sidebar_wrapper_is_stale(pane_id)

    def _tag_sidebar_source(self, pane_id: str, record: dict[str, Any]) -> None:
        self.tmux(
            [
                "set-option",
                "-p",
                "-t",
                pane_id,
                "@hive_ide_sidebar_source",
                self._sidebar_source_marker(record),
            ]
        )

    def _sidebar_wrapper_is_stale(self, pane_id: str) -> bool:
        """True when this pane's sidebar wrapper has to be respawned to be current.

        Two separate staleness questions, and the first one is why upgrades reach
        running frames at all. Installing a new hive-ide does not replace a command
        already running in a pane, so a frame that was up before the wake marker
        existed keeps a wrapper `wake` must refuse to signal — and would poll once a
        second forever, which is the cost this whole change removes. Reporting it
        stale hands it to `refresh_sidebar_if_needed`, the respawn path that already
        exists for a changed source marker and already carries the caller-pane
        guard, so an old pane upgrades ONCE at a point the package already treats as
        safe to respawn. No new respawn site, and nothing respawns on a window
        switch (that is what blanked the pane and got the respawn approach
        reverted).

        Read from the pane's START COMMAND, which is portable, and deliberately
        conservative: a start command that does not look like a keep-alive at all is
        left alone rather than respawned on a guess. The `/proc` check below answers
        the OTHER question — a pane running the sidebar with no wrapper around it —
        and is unchanged, Linux-only as it always was.
        """
        target = self.pane_wake_target(pane_id)
        if target is not None:
            start = target[1]
            if "window_active" in start and self.SIDEBAR_WAKE_MARKER not in start:
                return True
        result = self.tmux(["display-message", "-p", "-t", pane_id, "#{pane_pid}"])
        if result.returncode != 0:
            return False
        raw = result.stdout.strip()
        if not raw.isdigit():
            return False
        try:
            cmdline = Path(f"/proc/{raw}/cmdline").read_bytes().replace(b"\0", b" ")
        except OSError:
            return False
        return b"hive_ide.sidebar" in cmdline and b"window_active" not in cmdline

    def driver_rename(
        self,
        record: dict[str, Any],
        *,
        name: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Type `/rename <name>` into the live agent pane.

        Gates from `nudge.AgentNudge`, decided from hook state and
        never the screen: the pane must be a live, observable agent outside copy
        mode; Claude must have reported a hook and not have a dialog
        Notification latest; Codex must be provably idle unless `force`. The
        recent-human-keystroke check is skipped: the requester IS the human.
        """
        driver = record.get("driver") or {}
        driver_id = driver.get("id")
        display_name = " ".join(str(name or record.get("name") or "").split())
        if not display_name:
            raise UsageError("A session display name is required.")
        if driver_id not in {"claude", "codex"}:
            raise UsageError(
                "Interactive driver rename is currently supported only for Claude and Codex."
            )
        pane_id = (self.role_panes(record["id"]) or {}).get("agent")
        if not pane_id:
            raise UsageError("The session has no live agent pane to rename.")
        from .nudge import AgentNudge

        gate = AgentNudge(self)
        allowed, reason, detail = gate.pane_gate(pane_id)
        if not allowed:
            raise UsageError(
                f"The agent pane is not safe to type into ({reason}"
                f"{': ' + detail if detail else ''}); /rename was not sent."
            )
        allowed, reason = gate.driver_gate(record, force=force)
        if not allowed:
            if driver_id == "codex":
                raise UsageError(
                    f"Codex is not provably idle ({reason}); /rename was not sent "
                    "because typing into Codex mid-turn interrupts it. Retry once "
                    "its turn has ended, or pass --force to send it anyway."
                )
            raise UsageError(
                f"Claude is not ready for typed input ({reason}); /rename was not "
                "sent so it cannot answer a dialog. Retry once the dialog is "
                "closed (or, for state_unknown, once Claude has started)."
            )
        # Bounded like the gate's probes: a wedged tmux must never hold the
        # workspace lock the CLI takes around this command.
        for keys in (["-l", "-t", pane_id, f"/rename {display_name}"], ["-t", pane_id, "Enter"]):
            if keys[-1] == "Enter":
                gate.sleep(gate.ENTER_DELAY_SECONDS)  # see AgentNudge.ENTER_DELAY_SECONDS
            result = self.tmux(["send-keys", *keys], timeout=gate.TMUX_TIMEOUT)
            if result.returncode != 0:
                detail = (result.stderr or "").strip()
                raise HiveIdeError(
                    "Could not send driver rename"
                    + (f": {detail}" if detail else ".")
                )
        return {
            "session_id": record["id"],
            "driver": driver_id,
            "name": display_name,
            "sent": "/rename",
        }

    @classmethod
    def _delivered_inputs(cls, record: dict[str, Any]) -> tuple[str, ...]:
        """Which one-shot inputs a launch of this record actually carries.

        `_agent_command` renders the handoff BLOCK for any handoff, and
        `_argv_with_handoff_prompt` appends exactly ONE prompt: the handoff's if
        it has one, else the session's `create --prompt`. So a session holding
        both delivers the handoff's and still owes the other — and clearing both
        threw away a prompt the driver never saw. A driver that takes no prompt
        at all carries only the block.
        """
        driver_id = (record.get("driver") or {}).get("id")
        handoff = record.get("handoff")
        keys = ["handoff"] if isinstance(handoff, dict) and handoff else []
        if driver_id not in cls.PROMPT_DRIVERS:
            return tuple(keys)
        rode = handoff.get("target_driver_prompt") if isinstance(handoff, dict) else None
        if isinstance(rode, str) and rode.strip():
            return tuple(keys)
        prompt = record.get("launch_prompt")
        if prompt and not cls.launch_prompt_problem(prompt, driver_id):
            keys.append("launch_prompt")
        return tuple(keys)

    def _clear_consumed_handoff(self, record: dict[str, Any]) -> None:
        """Drop the launch inputs a driver launch just delivered, so a later
        relaunch never repeats one — and only those it delivered."""
        delivered = {
            key: record[key]
            for key in self._delivered_inputs(record)
            if key in record
        }
        if not delivered:
            return
        with self.store.mutation_lock():
            fresh = self.store.read("sessions", record["id"])
            if fresh is not None:
                # Only the inputs THIS launch carried. The read used to fall back
                # to the in-memory record and write that back, which on the
                # `chat` path runs after an interactive driver exits — minutes or
                # hours later — and so could resurrect a session archived in the
                # meantime, or delete a handoff queued after this one was
                # delivered. A value that no longer matches was not ours to spend.
                spent = [k for k, v in delivered.items() if fresh.get(k) == v]
                if spent:
                    for key in spent:
                        fresh.pop(key, None)
                    self.store.write("sessions", record["id"], fresh)
        for key in delivered:
            record.pop(key, None)

    def _tag(
        self,
        target: str,
        record: dict[str, Any],
        role_panes: dict[str, str] | None = None,
    ) -> None:
        self.tmux(["set-option", "-w", "-t", target, "automatic-rename", "off"])
        self.tmux(["set-option", "-w", "-t", target, "allow-rename", "off"])
        self.tmux(["rename-window", "-t", target, record["name"]])
        for key, value in (
            ("@hive_ide_session_id", record["id"]),
            ("@hive_ide_workspace_hash", self.store.workspace_hash),
            ("@hive_ide_workspace_key", self.store.workspace_key),
        ):
            self.tmux(["set-option", "-w", "-t", target, key, value])
        if role_panes is None:
            role_panes = {
                role: f"{target}.{index}"
                for index, role in enumerate(self.PANE_ROLES)
            }
        for role, pane in role_panes.items():
            self.tmux(["set-option", "-p", "-t", pane, "@hive_ide_pane", role])
            if role == "sidebar":
                self._tag_sidebar_source(pane, record)
        self._retitle_panes(target, record)

    @serialized
    def _retitle_panes(self, target: str, record: dict[str, Any]) -> bool:
        """Write the titles; True only when every write for every pane succeeded.

        The results used to be discarded, so a caller was told the panes had been
        retitled even when every write failed — `cmd_label` reported
        `"retitled": true` against a wedged server that had changed nothing.
        """
        titles = self._pane_titles(record)
        roles = self._order_role_panes(target)
        ok = True
        for role, title in titles.items():
            pane = roles.get(role)
            if not pane:
                continue
            for args in (
                ["select-pane", "-T", title, "-t", pane],
                ["set-option", "-p", "-t", pane, "@hive_ide_title", title],
            ):
                if self.tmux(args, timeout=self.RETITLE_TIMEOUT).returncode != 0:
                    ok = False
        return ok

    #: Bounds the tmux calls made while retitling. `cmd_label` reaches this path
    #: holding the workspace mutation lock, and tmux has no timeout of its own, so
    #: an unresponsive server would hang labelling and block every other command
    #: and hook waiting on that lock. A timed-out call returns a failed result
    #: rather than raising, which the success check already handles.
    RETITLE_TIMEOUT = 3.0

    @serialized
    def retitle_panes(self, record: dict[str, Any]) -> bool:
        target = self.windows().get(record["id"])
        if not target:
            return False
        titles = self._pane_titles(record)
        roles = self._order_role_panes(target)
        changed = False
        for role, title in titles.items():
            pane = roles.get(role)
            if not pane:
                continue
            current = self.tmux(
                ["display-message", "-p", "-t", pane, "#{@hive_ide_title}"],
                timeout=self.RETITLE_TIMEOUT,
            ).stdout.strip()
            if current != title:
                changed = True
                break
        if not changed:
            return False
        return self._retitle_panes(target, record)

    @staticmethod
    def _relay_suffix(record: dict[str, Any]) -> str:
        """The session's relay agent name, ready to append, or '' when it has none.

        Nine of fifteen live sessions carry no relay label, so the absence is the
        normal case and must render as nothing at all rather than as empty brackets.

        Sanitised rather than trusted: the value is written by relay registration,
        not typed here, and the border is drawn through `pane-border-format`, where
        `#` opens a format or style sequence — so a `#` arriving in the title would
        distort the border instead of printing. Bounded too, because the chat pane's
        border is narrow and a long name would crowd out the session name it is
        meant to annotate.
        """
        labels = record.get("labels")
        if not isinstance(labels, dict):
            return ""
        value = labels.get("relay")
        if not isinstance(value, str):
            return ""
        return " ".join(value.replace("#", "").split())[:24]

    def _pane_titles(self, record: dict[str, Any]) -> dict[str, str]:
        workspace = Path(self.store.workspace_key).name or self.store.workspace_hash[:8]
        name = str(record.get("name") or "chat")
        relay = self._relay_suffix(record)
        return {
            "sidebar": workspace,
            "agent": f"{name} ({relay})" if relay else name,
            "plan": (LeaseStore(self.store).live(record["id"]) or {}).get("title")
            or self._plan_title(record),
        }

    def _plan_title(self, record: dict[str, Any]) -> str:
        try:
            path = self.plan_path(record)
        except UsageError:
            return "No plan"
        title = self._plan_internal_title(path)
        return title or path.stem.replace("-", " ").replace("_", " ").title()

    @staticmethod
    def _plan_internal_title(path: Path) -> str | None:
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                text = line.strip()
                if text.startswith("# "):
                    value = text[2:].strip()
                    return value or None
        except OSError:
            return None
        return None

    def _apply_columns(self, target: str) -> None:
        roles = self._order_role_panes(target)
        sidebar_pane = roles.get("sidebar", f"{target}.0")
        plan_pane = roles.get("plan", f"{target}.2")
        width = self.tmux(
            ["display-message", "-p", "-t", target, "#{window_width}"]
        ).stdout.strip()
        columns = IdeLayout.columns(int(width)) if width.isdigit() else None
        if width.isdigit():
            # Leave the answer on the window for the zoom hook and the pane keys.
            # Set HERE as well as in the relayout ladder because a window built
            # while a narrow client is attached gets no resize event of its own,
            # and an unset option reads as "not mobile" — the three crushed
            # columns, which is the state this whole phase is about.
            self.tmux(
                ["set-option", "-w", "-t", target, IdeLayout.MOBILE_OPTION,
                 IdeLayout.mobile_flag_value(int(width))]
            )
        if columns is None:
            self.tmux(["select-pane", "-t", sidebar_pane])
            zoomed = self.tmux(
                ["display-message", "-p", "-t", target, "#{window_zoomed_flag}"]
            ).stdout.strip()
            if zoomed != "1":
                self.tmux(["resize-pane", "-Z", "-t", sidebar_pane])
            return
        sidebar, _, plan = columns
        self.tmux(["resize-pane", "-t", sidebar_pane, "-x", str(sidebar)])
        self.tmux(["resize-pane", "-t", plan_pane, "-x", str(plan)])

    def apply_columns(self, record: dict[str, Any]) -> bool:
        target = self.windows().get(record["id"])
        if not target:
            return False
        self._apply_columns(target)
        return True

    @serialized
    def build(
        self,
        record: dict[str, Any],
        *,
        force: bool = False,
        no_driver: str | bool = False,
        launch_delay: float = 0.0,
        expect_reference: str | None = None,
    ) -> str:
        PaneLeases(self).check(record["id"], force=force)
        working_dir = record["working_dir"]
        if not Path(working_dir).is_dir():
            raise UsageError(f"Session working directory does not exist: {working_dir}")
        interpreter = (record.get("source") or {}).get("interpreter") or self.python
        self._refresh_source_if_needed(record, interpreter)
        sidebar = ["sh", "-c", self._sidebar_command(record)]
        if self.exists():
            created = self.tmux(
                [
                    "new-window",
                    "-d",
                    "-t",
                    self.target,
                    "-n",
                    record["name"],
                    "-P",
                    "-F",
                    "#{window_id}",
                    "-c",
                    working_dir,
                    *self._environment(record, role="sidebar"),
                    *sidebar,
                ]
            )
        else:
            created = self.tmux(
                [
                    "new-session",
                    "-d",
                    "-s",
                    self.target,
                    "-n",
                    record["name"],
                    "-P",
                    "-F",
                    "#{window_id}",
                    "-c",
                    working_dir,
                    *self._environment(record, role="sidebar"),
                    *sidebar,
                ],
                clean_start=True,
            )
        if created.returncode != 0:
            raise HiveIdeError(
                created.stderr.strip() or f"Could not create window {record['name']}."
            )
        target = created.stdout.strip()
        if not target:
            raise HiveIdeError(f"tmux did not return an id for window {record['name']}.")
        # A server is born carrying whatever terminal started it, and the clear
        # in `bind_keys` does not run on every path that gets here: `repair`
        # reaches this through `ensure`, and `wake` through `build`, both of
        # which can create the server and return without binding (Codex review,
        # 2026-12-09). Creation is the one moment every one of those paths
        # passes through, so the inheritance is dropped here as well as there.
        self._normalize_frame_environment()
        try:
            window = self._finish_build(
                record, target, working_dir, no_driver=no_driver,
                launch_delay=launch_delay, expect_reference=expect_reference,
            )
        except BaseException:
            # The window exists but is not a frame window yet: it holds only the
            # sidebar pane, carries no role or session tags, and so can never be
            # selected — nothing maps the session to it. Leaving it behind made every
            # retry add another, and a session whose launch always fails (a held
            # conversation, say) accumulated nine of them, each re-probing tmux once
            # a second. The half-built window goes, and the error still propagates.
            self.tmux(["kill-window", "-t", target])
            raise
        if not no_driver:
            self._clear_open_error(record)
        return window

    def _finish_build(
        self,
        record: dict[str, Any],
        target: str,
        working_dir: str,
        *,
        no_driver: str | bool = False,
        launch_delay: float = 0.0,
        expect_reference: str | None = None,
    ) -> str:
        """Fill the window's agent and plan panes.

        `no_driver` builds the window with no driver, for a session whose driver
        cannot start right now; a string is shown in the agent pane as the reason.
        The window, its sidebar and its plan are what make the session reachable
        at all — the sidebar marks it, the error key shows the recorded error, and
        the pane itself carries the reason. Refusing the window instead left the
        session with no surface to act from.
        """
        # A sleeping session starts no driver, so there is nothing for a held
        # conversation to collide with — refusing its window was pure loss, and it
        # is the same mistake as refusing the frame: a check placed where it does
        # not apply. `wake` runs the launch paths, and prepares there.
        # `selected`, not `target`: in this method `target` is the tmux window.
        selected: LaunchTarget | None = None
        if not no_driver and not self._is_sleeping(record):
            selected = self.prepare_agent_launch(
                record, expect_reference=expect_reference
            )
        if no_driver:
            agent_command = (
                self._blocked_agent_command(no_driver)
                if isinstance(no_driver, str)
                else self._sleeping_agent_command()
            )
        elif self._is_sleeping(record):
            agent_command = self._sleeping_agent_command()
        else:
            agent_command = self._agent_command(record, selected)
        # The frozen launch, for the gate's re-check at the end of its wait —
        # only when there IS a gate, and only on the pane that will become the
        # driver. Saying nothing at all is what an older frame does, and the
        # gate falls back to the record there; `_gate_environment` holds the
        # protocol and the reasoning for both variables it sets.
        gate = selected if selected is not None and launch_delay > 0 else None
        for role, command in (
            ("agent", agent_command),
            ("plan", self._plan_command(record)),
        ):
            result = self.tmux(
                [
                    "split-window",
                    "-h",
                    "-t",
                    target,
                    "-c",
                    working_dir,
                    *self._environment(
                        record,
                        role=role,
                        gate=gate if role == "agent" else None,
                    ),
                    *(
                        self._driver_argv(
                            command,
                            delay=launch_delay,
                            label=str(record.get("name") or ""),
                            python=self._record_python(record),
                        )
                        if role == "agent"
                        and not no_driver
                        and not self._is_sleeping(record)
                        else ["sh", "-c", command]
                    ),
                ]
            )
            if result.returncode != 0:
                raise HiveIdeError(
                    result.stderr.strip() or f"Could not split window {record['name']}."
                )
            if role == "agent":
                self._forget_launch_looks()
        self._tag(target, record)
        self._apply_columns(target)
        self.tmux(["select-pane", "-t", f"{target}.0"])
        if selected is not None and selected.carries_a_prompt():
            # Keyed on the command that was actually launched, not on a fresh
            # probe: a background host appearing between the launch and here
            # would make this read "attach" and leave a prompt the driver has
            # already been given pending for the next launch, which delivers it
            # twice. `selected is None` covers the two cases that launch no driver
            # — no driver, and a sleeping window — where clearing the record
            # would drop a prompt that was never delivered at all. Left pending,
            # it reaches the next real launch instead.
            #
            # And only once the launch is not refuted, as in `respawn_agent`:
            # this is the FIRST launch of a session created with `--prompt`, so
            # an unstartable driver ate the instruction before the session had
            # ever run. STATED LIMIT: a staggered launch has not exec'd the
            # driver yet when this runs — there is nothing to observe, and
            # waiting out the stagger here would serialize the frame it exists
            # to keep responsive — so a delayed launch spends its input on
            # tmux's acceptance exactly as before.
            refuted = (
                launch_delay <= 0
                and self._delivered_inputs(record)
                and self._launch_failure(
                    (self._role_panes_in_window(target) or {}).get("agent")
                )
            )
            if not refuted:
                self._clear_consumed_handoff(record)
        return target

    def ensure(
        self, record: dict[str, Any], *, launch_delay: float | None = None
    ) -> bool:
        """Build this session's window if it has none. True when it built one.

        With no `launch_delay`, the frame's launch plan decides — which is what
        makes repair's builds staggered too, without repair having to know the
        plan exists. An explicit delay still wins, so a caller that means "now"
        can say so.
        """
        if record["id"] in self.windows():
            return False
        if launch_delay is None:
            launch_delay = (self._launch_plan or {}).get(record["id"], 0.0)
        self.build(record, launch_delay=launch_delay)
        return True

    @serialized
    def restore_missing_panes(
        self, record: dict[str, Any], missing_roles: tuple[str, ...], *, force: bool = False
    ) -> tuple[str, ...]:
        target = self.windows().get(record["id"])
        if not target:
            return ()
        restored: list[str] = []
        working_dir = self.safe_working_dir(record)
        commands = {
            "sidebar": self._sidebar_command(record),
            "plan": self._plan_command(record),
        }
        for role in missing_roles:
            leases = LeaseStore(self.store)
            lease = leases.read(record["id"], role) if role == "plan" else None
            if lease:
                if leases.alive(lease) and not force:
                    continue
                PaneLeases(self).check(record["id"], role, force=force)
                if role in (self.role_panes(record["id"]) or {}):
                    restored.append(role)
                    continue
            command = commands.get(role)
            if command is None:
                continue
            created = self.tmux(
                [
                    "split-window",
                    "-h",
                    "-t",
                    target,
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "-c",
                    working_dir,
                    *self._environment(record, role=role),
                    "sh",
                    "-c",
                    command,
                ]
            )
            if created.returncode != 0:
                raise HiveIdeError(
                    created.stderr.strip() or f"Could not restore {role} pane."
                )
            pane_id = created.stdout.strip()
            if pane_id:
                self.tmux(["set-option", "-p", "-t", pane_id, "@hive_ide_pane", role])
                if role == "sidebar":
                    self._tag_sidebar_source(pane_id, record)
            restored.append(role)
        if restored:
            self._retitle_panes(target, record)
            self._apply_columns(target)
        return tuple(restored)

    def select_session(self, session_id: str, *, pane: int = 1) -> bool:
        target = self.windows().get(session_id)
        if not target:
            return False
        self.tmux(["select-window", "-t", target])
        roles = self._order_role_panes(target)
        role = self.PANE_ROLES[pane] if 0 <= pane < len(self.PANE_ROLES) else None
        pane_target = roles.get(role or "", f"{target}.{pane}")
        self.tmux(["select-pane", "-t", pane_target])
        return True

    @serialized
    def rebuild(self, record: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        """Replace the session's window with one built from its record.

        Returns `{"rebuilt", "deferred", "reason", "window"}`. A rebuild kills the
        old window, so when the calling process lives in one of its panes (the
        Hive skill runs repair from the agent pane) nothing happens and the result
        is `deferred`: the caller must run the rebuild from outside the window.
        """
        existing = self.windows().get(record["id"])
        if existing:
            location = self.caller_location(existing)
            if location is True:
                return {
                    "rebuilt": False,
                    "deferred": True,
                    "reason": "caller-inside-window",
                    "window": existing,
                }
            if location is None:
                return {
                    "rebuilt": False,
                    "deferred": True,
                    "reason": "caller-location-unknown",
                    "window": existing,
                }
        lease = LeaseStore(self.store).live(record["id"])
        if lease and not force:
            return {
                "rebuilt": False,
                "deferred": True,
                "reason": "pane_leased",
                "window": existing,
                "lease": LeaseStore.summary(lease),
                # The refusal a long-running procedure hits when the lease is
                # held by its OWN monitor: the rebuild defers, and `reason`
                # named no holder, so the caller looked blocked by nothing.
                "message": LeaseStore.refusal(lease),
            }
        PaneLeases(self).check(record["id"], force=force)
        previous_index = None
        selected = False
        active_before = self.tmux(
            ["display-message", "-p", "-t", self.target, "#{window_id}.#{pane_index}"]
        ).stdout.strip()
        if existing:
            previous_index = (
                self.tmux(
                    ["display-message", "-p", "-t", existing, "#{window_index}"]
                ).stdout.strip()
                or None
            )
            selected = (
                self.tmux(
                    ["display-message", "-p", "-t", existing, "#{window_active}"]
                ).stdout.strip()
                == "1"
            )
        replacement = self.build(record)
        if existing:
            killed = self.tmux(["kill-window", "-t", existing])
            if killed.returncode != 0:
                raise HiveIdeError(
                    f"Built replacement window {replacement} for {record['name']} but "
                    f"could not kill the old window {existing}: "
                    f"{killed.stderr.strip() or 'kill-window failed'}. Both windows "
                    "are still open; close the old one by hand."
                )
        if previous_index and replacement:
            current_index = self.tmux(
                ["display-message", "-p", "-t", replacement, "#{window_index}"]
            ).stdout.strip()
            if current_index != previous_index:
                moved = self.tmux(
                    [
                        "move-window",
                        "-s",
                        replacement,
                        "-t",
                        f"{self.target}:{previous_index}",
                    ]
                )
                if moved.returncode != 0:
                    raise HiveIdeError(
                        moved.stderr.strip()
                        or f"Could not preserve window index {previous_index}."
                    )
                replacement = self.windows().get(record["id"], replacement)
        if selected and replacement:
            self.tmux(["select-window", "-t", replacement])
            self.tmux(["select-pane", "-t", f"{replacement}.1"])
        elif replacement:
            self.tmux(["select-window", "-t", replacement])
            self.tmux(["select-pane", "-t", f"{replacement}.1"])
            self.tmux(["send-keys", "-t", f"{replacement}.1", "C-l"])
            if active_before:
                self.tmux(["select-pane", "-t", active_before])
        return {
            "rebuilt": True,
            "deferred": False,
            "reason": None,
            "window": replacement or None,
        }

    def close(self, session_id: str) -> bool:
        window_id = self.windows().get(session_id)
        if not window_id:
            return False
        return self.tmux(["kill-window", "-t", window_id]).returncode == 0

    def rename(self, session_id: str, display_name: str) -> bool:
        window_id = self.windows().get(session_id)
        if not window_id:
            return False
        renamed = (
            self.tmux(["rename-window", "-t", window_id, display_name]).returncode
            == 0
        )
        record = self.store.read("sessions", session_id)
        if record is not None:
            # The agent pane's titlebar carries the display name too.
            self._retitle_panes(window_id, {**record, "name": display_name})
        return renamed

    @serialized
    def refresh_plan_pane(self, record: dict[str, Any], *, force: bool = False) -> bool:
        """Reload the plan pane after the linked plan changes or is cleared."""
        PaneLeases(self).check(record["id"], force=force)
        pane_id = (self.role_panes(record["id"]) or {}).get("plan")
        if not pane_id or self.pane_is_caller(pane_id) is not False:
            return False
        try:
            return self.respawn_role_pane(record, "plan", pane_id)
        except HiveIdeError:
            return False

    def _key_bindings(self) -> dict[str, str | None]:
        settings = self.settings.get("keys") or {}
        bindings = settings.get("bindings")
        if isinstance(bindings, dict):
            return {**DEFAULT_KEYS["bindings"], **bindings}
        return dict(DEFAULT_KEYS["bindings"])

    def _terminal_title(self) -> str:
        workspace = Path(self.store.workspace_key).name or self.store.workspace_hash[:8]
        host = self._host_title_suffix()
        if host:
            return f"{workspace} {host}"
        return workspace

    @classmethod
    def _host_title_suffix(cls) -> str | None:
        override = cls._clean_title_label(os.environ.get("HIVE_IDE_HOST_NAME"))
        if override:
            return override
        return cls._clean_title_label(os.environ.get("HOSTNAME") or os.uname().nodename)

    @staticmethod
    def _clean_title_label(value: str | None) -> str | None:
        if not value:
            return None
        label = value.strip().strip("[]").split(".", 1)[0]
        label = re.sub(r"[^A-Za-z0-9_-]+", "-", label).strip("-_")
        return label[:24] or None

    def _normalize_terminal_title(self) -> None:
        title = self._terminal_title()
        self.tmux(["set-option", "-g", "set-titles", "on"])
        self.tmux(["set-option", "-g", "set-titles-string", title])
        self.tmux(["set-option", "-t", self.target, "set-titles", "on"])
        self.tmux(["set-option", "-t", self.target, "set-titles-string", title])

    def _normalize_frame_environment(self) -> None:
        """Clear both scopes, because a job reads them merged.

        tmux overlays the SESSION environment on the global one when it builds a
        job's environment — measured on 3.8 (`temp/scripts/probe-show-env-cases.sh`):
        with only the session value set, a `run-shell` still read `%77` while
        `show-environment -g` answered `unknown variable`. A global-only clear
        leaves the defect and a global-only check calls it fixed (Codex review,
        2026-12-09). The session call is harmless before the session exists; its
        failure is ignored exactly as the global one's is.
        """
        for name in self.FRAME_ENV_UNSET:
            self.tmux(["set-environment", "-g", "-u", name])
            self.tmux(["set-environment", "-t", self.target, "-u", name])

    def foreign_frame_environment(self) -> dict[str, list[str]] | None:
        """Another tmux server's identity, carried in THIS server's global environment.

        `None` when the environment could not be read at all: unknown, never an
        empty answer. Otherwise `findings` names what is wrong and `unreadable`
        what could not be judged — a malformed `TMUX` is not evidence of another
        server, so it dents coverage instead of becoming a finding.

        Checked because the consequence is silent. The frame on the Mac that
        reported this had carried a nursery session's `TMUX_PANE` since the day
        it was launched, which disabled every repair gated on "not the caller's
        own pane", and `verify` called it green the whole time. `set-environment
        -g -u` (see `FRAME_ENV_UNSET`) is what clears it, so a frame that was
        built before that shipped keeps reporting until it is rebuilt.
        """
        findings: list[str] = []
        unreadable: list[str] = []
        for scope, where in ((None, "server"), (self.target, "session")):
            for name in ("TMUX_PANE", "TMUX"):
                state, value = self._environment_value(name, target=scope)
                if state == "gone":
                    if scope is None:
                        # No server, nothing to carry. ABSENCE — "nothing to
                        # say" — and reporting it as a check that could not run
                        # would put a permanent `incomplete` on every workspace
                        # with no frame open, which is the noise that teaches a
                        # reader to ignore the field.
                        return {"findings": [], "unreadable": []}
                    break  # the session is gone; the server was still readable
                if state == "unreadable":
                    unreadable.append(
                        f"the frame's {where} environment would not say what "
                        f"{name} is"
                    )
                elif state == "present" and name == "TMUX_PANE":
                    # tmux sets `TMUX_PANE` per PANE and never in a server or
                    # session environment, so any value here was inherited from
                    # the terminal the frame was launched in — and every job
                    # this server spawns reads it as the pane it is running in.
                    findings.append(
                        f"TMUX_PANE={value} is in this frame's {where} "
                        "environment, inherited from outside it; every popup "
                        "and run-shell on the frame claims to be that pane"
                    )
                elif state == "present":
                    verdict = self.names_this_server(value)
                    if verdict is False:
                        findings.append(
                            f"TMUX={value} in this frame's {where} environment "
                            "names a different tmux server"
                        )
                    elif verdict is None:
                        unreadable.append(
                            f"TMUX={value} in this frame's {where} environment "
                            "could not be read"
                        )
        return {"findings": findings, "unreadable": unreadable}

    #: tmux's own words for each outcome of a one-name `show-environment`,
    #: measured on 3.8 (`temp/scripts/probe-show-env-cases.sh`). A name that was
    #: never set and one cleared with `-u` both answer `unknown variable`, so the
    #: `-NAME` form never appears in a per-name query.
    _ENV_ABSENT = "unknown variable"
    _ENV_NO_FRAME = ("error connecting to", "no server running", "no such session")

    def _environment_value(
        self, name: str, *, target: str | None = None
    ) -> tuple[str, str | None]:
        """One variable's state: `present`, `absent`, `gone` or `unreadable`.

        ONE NAME PER CALL, deliberately. Reading the whole environment and
        splitting it into lines cannot be made safe: tmux prints values
        verbatim, so a value containing a newline followed by `TMUX_PANE=%5`
        produces a finding about a variable nobody set (Codex review,
        2026-12-09). Asking for the name wanted takes the parsing away.
        """
        scope = ["-t", target] if target else ["-g"]
        result = self.tmux(["show-environment", *scope, name])
        if result.returncode == 0:
            value = result.stdout.strip().partition("=")[2]
            # `NAME=` is a variable set to nothing, which names no pane and no
            # server: absent, not a finding.
            return ("present", value) if value else ("absent", None)
        error = (result.stderr or "").strip().lower()
        if self._ENV_ABSENT in error:
            return ("absent", None)
        if any(phrase in error for phrase in self._ENV_NO_FRAME):
            return ("gone", None)
        # Anything else is a frame that would not answer. `exists()` cannot
        # stand in for this: it maps EVERY non-zero `has-session` to False, so a
        # permission error there reads as "no frame" and this check would go
        # quiet on exactly the server it could not inspect.
        return ("unreadable", None)

    def _normalize_status_rows(self) -> None:
        """Keep the dedicated IDE frame to its single window-status row."""
        options = self.tmux(["show-options", "-g", "status-format"])
        for line in options.stdout.splitlines():
            name = line.partition(" ")[0]
            if re.fullmatch(r"status-format\[(?!0\])\d+\]", name):
                self.tmux(["set-option", "-g", "-u", name])

    def _normalize_pane_titlebars(self) -> None:
        self.tmux(["set-option", "-g", "pane-border-status", "top"])
        self.tmux(["set-option", "-g", "pane-active-border-style", "fg=colour51"])
        self.tmux(["set-option", "-g", "pane-border-style", "fg=colour238"])
        self.tmux(
            [
                "set-option",
                "-g",
                "pane-border-format",
                "#{?pane_active,#[fg=colour16;bg=colour51;bold],#[fg=colour244]} "
                "#{@hive_ide_title} #[default]",
            ]
        )

    def _normalize_resize_behavior(self) -> None:
        """Follow the latest attached client so mobile SSH cannot pin desktop geometry."""
        self.tmux(["set-option", "-g", "window-size", "latest"])
        self.tmux(["set-window-option", "-g", "aggressive-resize", "off"])
        for window_id in self.windows().values():
            self.tmux(["set-window-option", "-t", window_id, "aggressive-resize", "off"])

    def ensure_key_bindings(self) -> bool:
        """Re-bind when the live tmux server's bindings predate this build.

        `bind_keys()` runs only on resume, working-dir change, force rebuild,
        source switch and frame build, so installing a new hive-ide leaves a
        running server on its old bindings. After the 1.0.111 install the
        server still had tmux's stock `WheelUpPane` and no `WheelDownPane` at
        all — the plan pane had its mouse released and no wheel, which is the
        exact regression that binding exists to prevent, and it had to be
        applied by hand. The stamp lets an install self-heal on the next
        command that touches the frame.
        """
        stamped = self.tmux(
            ["show-option", "-gvq", "@hive_ide_bound_version"]
        ).stdout.strip()
        if stamped == __version__:
            return False
        self.bind_keys()
        return True

    def _seed_mobile_flags(self) -> None:
        """Write `@hive_ide_mobile` on every window this server already has.

        Installing bindings on a RUNNING frame is the upgrade path, and until this
        ran, the hook and the pane keys read an option nobody had written — which
        is "not mobile", the three crushed columns. `activate` only relays out when
        the controller changes, so an upgrade from the same client reported success
        and changed nothing a phone could see (Codex review, 2026-11-17). The ladder
        keeps the flag current afterwards; this is what gives it a value to keep.
        """
        rows = self.tmux(
            ["list-windows", "-t", self.target, "-F", "#{window_id}\t#{window_width}"]
        ).stdout
        for line in rows.splitlines():
            window, _, width = line.partition("\t")
            if window and width.strip().isdigit():
                self.tmux(
                    ["set-option", "-w", "-t", window, IdeLayout.MOBILE_OPTION,
                     IdeLayout.mobile_flag_value(int(width.strip()))]
                )

    def bind_keys(self) -> None:
        self._normalize_frame_environment()
        self._normalize_status_rows()
        self._normalize_terminal_title()
        self._normalize_pane_titlebars()
        self._normalize_resize_behavior()
        keys = self._key_bindings()
        prefix = (self.settings.get("keys") or {}).get("prefix")
        base_prefix = self.tmux(
            ["show-option", "-gvq", "@hive_ide_base_prefix"]
        ).stdout.strip()
        if not base_prefix:
            base_prefix = self.tmux(["show-option", "-gv", "prefix"]).stdout.strip()
            if base_prefix:
                self.tmux(
                    ["set-option", "-g", "@hive_ide_base_prefix", base_prefix]
                )
        if prefix:
            self.tmux(["set-option", "-g", "prefix", prefix])
        elif base_prefix:
            self.tmux(["set-option", "-g", "prefix", base_prefix])
        previous_keys = self.tmux(
            ["show-option", "-gvq", "@hive_ide_bound_keys"]
        ).stdout.split()
        for previous in previous_keys:
            self.tmux(["unbind-key", previous])
        self.tmux(["set-option", "-g", "mouse", "on"])
        self.tmux(["set-option", "-g", "focus-events", "on"])
        self.tmux(["set-option", "-s", "extended-keys", "on"])
        self.tmux(["set-option", "-as", "terminal-features", "xterm*:extkeys"])
        self.tmux(
            [
                "bind-key",
                "-T",
                "root",
                "MouseDown1Pane",
                "select-pane",
                "-t",
                "=",
                "\\;",
                "send-keys",
                "-M",
            ]
        )
        # tmux 3.7's default WheelUpPane sends the wheel to any pane on the
        # alternate screen, whether or not it asked for the mouse — so a viewer
        # that leaves the mouse to tmux (the plan pane) gets no scrolling at all.
        # Restore the pre-3.7 fallback for exactly that case: arrow keys. Panes
        # that do grab the mouse, and the sidebar, keep `send-keys -M` unchanged.
        wheel_bindings = (
            (
                "WheelUpPane",
                "if-shell -F '#{alternate_on}' 'send-keys -N3 Up' 'copy-mode -e'",
            ),
            (
                "WheelDownPane",
                "if-shell -F '#{alternate_on}' 'send-keys -N3 Down'",
            ),
        )
        for wheel_key, otherwise in wheel_bindings:
            self.tmux(
                [
                    "bind-key",
                    "-T",
                    "root",
                    wheel_key,
                    "if-shell",
                    "-F",
                    "#{||:#{pane_in_mode},#{mouse_any_flag}}",
                    "send-keys -M",
                    otherwise,
                ]
            )
        new_modal = self._module(
            "newmodal",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--tmux-socket",
                self.socket,
            ],
        )
        # A FORMAT here, not an if-shell: tmux chooses the VALUE of -w/-h.
        #
        # The `%` sits OUTSIDE the ternary, and that is not cosmetic. tmux runs
        # `display-message`/format output through strftime, and the two libcs
        # disagree about a `%` that emerges from inside `#{?...}`: glibc keeps it,
        # BSD (macOS) eats it. Measured on both, tmux 3.8 either side:
        #
        #     #{?x,96%,52%}   ->  Linux "52%"   macOS "52"     <- `-w 52` is CELLS
        #     #{?x,96,52}%    ->  Linux "52%"   macOS "52%"
        #
        # So the inside form silently sized every popup on macOS in columns
        # instead of percent -- a 52-cell box on a wide screen, and on a phone a
        # "96%" popup that is 96 cells wide. Keeping the ternary purely numeric
        # and appending the literal `%` gives the same string on both platforms.
        mobile_popup = IdeLayout.tmux_popup_mobile_format()
        new_popup_width = "#{?" + mobile_popup + ",96,52}%"
        new_popup_height = "#{?" + mobile_popup + ",92,42}%"
        if key := keys.get("new"):
            self.tmux(
                [
                    "bind-key",
                    key,
                    "display-popup",
                    "-E",
                    "-w",
                    new_popup_width,
                    "-h",
                    new_popup_height,
                    new_modal,
                ]
            )
        for action, kind in (
            ("agent", "agent"),
            ("options", "options"),
            ("card", "card"),
            ("help", "keys"),
            ("error", "error"),
        ):
            key = keys.get(action)
            if not key:
                continue
            popup = self._module(
                "popup",
                [
                    "--kind",
                    kind,
                    "--state-home",
                    str(self.store.home),
                    "--workspace-key",
                    self.store.workspace_key,
                    "--session-id",
                    "#{@hive_ide_session_id}",
                    "--tmux-socket",
                    self.socket,
                ],
            )
            self.tmux(["bind-key", key, "run-shell", "-b", popup])
        if key := keys.get("lease"):
            focus_lease = self._module("cli", [
                "--state-home", str(self.store.home),
                "--workspace-key", self.store.workspace_key,
                "pane-focus", "--session-id", "#{@hive_ide_session_id}",
                "--tmux-socket", self.socket,
            ])
            self.tmux(["bind-key", key, "run-shell", "-b", f"{focus_lease} >/dev/null 2>&1"])
        if key := keys.get("jump_plan"):
            focus = self._module(
                "cli",
                [
                    "--state-home",
                    str(self.store.home),
                    "--workspace-key",
                    self.store.workspace_key,
                    "plan",
                    "--session-id",
                    "#{@hive_ide_session_id}",
                    "--tmux-socket",
                    self.socket,
                    "--focus",
                ],
            )
            self.tmux(["bind-key", key, "run-shell", "-b", f"{focus} >/dev/null 2>&1"])
        if key := keys.get("scratchpad"):
            scratchpad = self._module(
                "cli",
                [
                    "--state-home",
                    str(self.store.home),
                    "--workspace-key",
                    self.store.workspace_key,
                    "--quiet",
                    "scratchpad",
                    "--session-id",
                    "#{@hive_ide_session_id}",
                    "--tmux-socket",
                    self.socket,
                ],
            )
            self.tmux(
                ["bind-key", key, "run-shell", "-b", f"{scratchpad} >/dev/null 2>&1"]
            )
        for action, direction in (("next", "next"), ("previous", "prev")):
            key = keys.get(action)
            if not key:
                continue
            command = self._module(
                "nav",
                [
                    "--state-home",
                    str(self.store.home),
                    "--workspace-key",
                    self.store.workspace_key,
                    "--session-id",
                    "#{@hive_ide_session_id}",
                    "--tmux-socket",
                    self.socket,
                    "--direction",
                    direction,
                ],
            )
            self.tmux(["bind-key", key, "run-shell", "-b", command])
        relayout = self._module(
            "relayout",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--tmux-socket",
                self.socket,
                "--mode",
                "snap",
            ],
        )
        relayout_window = self._module(
            "relayout",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--tmux-socket",
                self.socket,
                "--mode",
                "snap",
                "--client-width",
                "#{window_width}",
                "--client-height",
                "#{window_height}",
                "--window-id",
                "#{window_id}",
            ],
        )
        if key := keys.get("reset"):
            repair = self._module(
                "cli",
                [
                    "--state-home",
                    str(self.store.home),
                    "--workspace-key",
                    self.store.workspace_key,
                    "--quiet",
                    "repair",
                    "--session-id",
                    "#{@hive_ide_session_id}",
                    "--tmux-socket",
                    self.socket,
                ],
            )
            self.tmux(
                [
                    "bind-key",
                    key,
                    "run-shell",
                    "-b",
                    f"{repair} >/dev/null 2>&1; {relayout} >/dev/null 2>&1",
                ]
            )
        seen = self._module(
            "seen",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--session-id",
                "#{@hive_ide_session_id}",
            ],
        )
        self.tmux(
            [
                "set-hook",
                "-t",
                self.target,
                "session-window-changed",
                f"run-shell -b {shlex.quote(seen)}",
            ]
        )
        adopt = self._module(
            "relayout",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--tmux-socket",
                self.socket,
                "--mode",
                "adopt",
            ],
        )
        # The window tmux has just switched to only
        # starts painting its sidebar when its keep-alive shell next probes, up to a
        # second later, so until then it shows the frame it painted when you last left
        # it — with a stale order. `wake` paints the correct frame onto that pane's tty
        # immediately, drawing OVER the stale one. It deliberately does NOT respawn the
        # pane: respawning clears it, which replaced a 1.5s stale frame with a 401ms
        # blank one — worse to look at, and invisible to a test that only measured how
        # long the stale ORDER stayed readable.
        # Paint before layout adoption: competing interpreter starts and tmux
        # queries delayed this visible update on macOS. Keep the whole hook
        # asynchronous, but do layout work after the first frame is on screen.
        wake = self._module(
            "wake",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--session-id",
                "#{@hive_ide_session_id}",
                "--tmux-socket",
                self.socket,
            ],
        )
        self.tmux(
            [
                "set-hook",
                "-a",
                "-t",
                self.target,
                "session-window-changed",
                f"run-shell -b {shlex.quote(wake + '; ' + adopt)}",
            ]
        )
        self.tmux(
            [
                "set-hook",
                "-t",
                self.target,
                "client-resized",
                f"run-shell -b {shlex.quote(relayout_window)}",
            ]
        )
        # Mirroring: re-elect the controller whenever the set of clients changes.
        # Hooked rather than decided once in `open`, because a client can arrive
        # by a plain `tmux attach` and leave by its terminal closing, and neither
        # route passes through this process. On detach this promotes the most
        # recently active survivor, so the last screen standing regains its own
        # geometry instead of being stuck at the departed controller's size.
        elect = self._module(
            "clients",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--tmux-socket",
                self.socket,
            ],
        )
        # tmux names the triggering client to the hook, and nothing else can --
        # an election that starts afterwards has no way to work out which screen
        # the event was about, and during the second two screens attach in, every
        # other ordering key ties. Stamped as a session option BEFORE the
        # election starts, so two overlapping elections read the same fact rather
        # than each carrying its own (see `attention_client`). `-F` is what
        # expands the format; a plain `set-option` stores the literal text.
        #
        # NOT on `client-detached`: there the hook's client is the one leaving,
        # and preferring it would name a client that is already gone.
        stamp = (
            f"set-option -F -t {shlex.quote(self.target)} "
            f"{self.ATTENTION_OPTION} '#{{client_name}}'"
        )

        def attention_hook(command: str) -> str:
            return f"{stamp} ; run-shell -b {shlex.quote(command)}"

        # ONE hook, ordered: elect, THEN relayout. As two independent hooks,
        # relayout could read the departing client's 100x30 before the election
        # demoted it, resize the panes to that, and leave a layout nothing
        # afterwards corrects.
        self.tmux(
            [
                "set-hook",
                "-t",
                self.target,
                "client-attached",
                attention_hook(elect + "; " + relayout_window),
            ]
        )
        # Relayout after the detach election too, not just the attach one. A
        # departing narrow controller can leave the window it zoomed for mobile
        # still zoomed: tmux preserves a zoom across an automatic resize, so
        # promoting the wide survivor changes the geometry without restoring its
        # columns. The election has to run first either way — relayout reads the
        # controller's size.
        self.tmux(
            [
                "set-hook",
                "-t",
                self.target,
                "client-detached",
                f"run-shell -b {shlex.quote(elect + '; ' + relayout_window)}",
            ]
        )
        # A screen GAINING FOCUS elects too -- the client set is not the only way
        # the answer changes. Without this, a frame whose controller is a stale
        # narrow client stays pinned to it: coming back to the wide screen fires
        # neither `client-attached` (it never left) nor `client-resized` (its
        # terminal did not change size), so nothing re-decided and the window sat
        # at the narrow client's geometry -- mobile-zoomed and unusable
        # (2026-11-10).
        #
        # This hook ran relayout once before and was removed in 1.0.86 as a hook
        # storm: focus-in fires on every alt-tab, and a full relayout resizes
        # every window and pane. So it runs the ELECTION -- a handful of tmux
        # calls -- and relayout follows only when the controller actually
        # CHANGED. The storm came from doing the expensive thing
        # unconditionally, not from listening to focus.
        #
        # No lock-free shortcut for the settled case, deliberately: the election
        # self-corrects a stale read by re-reading under the workspace lock
        # (`elect_controller`), and an early return on the first read would
        # bypass exactly that. It would also optimize the wrong thing -- the
        # interpreter this hook starts costs more than the lock and the tmux
        # calls together.
        focus_elect = self._module(
            "clients",
            [
                "--state-home",
                str(self.store.home),
                "--workspace-key",
                self.store.workspace_key,
                "--tmux-socket",
                self.socket,
                "--relayout-on-change",
            ],
        )
        self.tmux(
            [
                "set-hook",
                "-t",
                self.target,
                "client-focus-in",
                attention_hook(focus_elect),
            ]
        )
        # `client-active` elects as well, because focus is not always observable:
        # tmux asks for focus events only from a terminal that supports them, so
        # a web terminal or a bare tty never fires `client-focus-in` and the
        # frame could still not be recovered there (Codex review, 2026-11-10).
        # Typing is the signal that survives when focus reporting does not.
        #
        # Safe because it is CHANGE-paced, not key-paced: tmux notifies
        # `client-active` from the same place it recalculates a `window-size
        # latest` window, and only when the window's latest client actually
        # changes. Measured rather than assumed -- 10 keystrokes across two
        # clients fired it twice, once per switch, and never for a repeat on the
        # client already in charge (`temp/scripts/probe-client-active.py`).
        self.tmux(
            [
                "set-hook",
                "-t",
                self.target,
                "client-active",
                attention_hook(focus_elect),
            ]
        )
        # ZOOM FOLLOWS FOCUS while the frame is mobile. Every other way of moving
        # focus -- a tap on a pane, `ide_nav`, a driver launch, a modal handing
        # focus back -- goes through plain `select-pane`, and tmux drops the zoom
        # on any of them. One drop was permanent: nothing re-zoomed, so the phone
        # sat in three crushed columns (sidebar 1 col, agent 27, plan 19) for the
        # rest of the session. The pane keys above carry the zoom themselves; this
        # covers every path that is not a key.
        #
        # This hook was UNSET here before, and a test asserted its absence, because
        # an older one ran a full relayout and stormed. This one runs `resize-pane
        # -Z` and nothing else, only while the window is under the mobile threshold
        # and only when it is not already zoomed -- `-Z` toggles, so without that
        # second clause the hook would unzoom what the ladder just zoomed. Zoom
        # raises no pane-selection event, so it cannot re-enter: measured at 40
        # selects, no extra server children (`temp/scripts/repro-focushook3.py`).
        self.tmux(
            [
                "set-hook",
                "-t",
                self.target,
                "after-select-pane",
                self.zoom_when_mobile(),
            ]
        )
        sidebar_key = keys.get("sidebar")
        if sidebar_key:
            self.tmux(
                [
                    "bind-key",
                    sidebar_key,
                    *self.select_pane_keeping_mobile_zoom("0"),
                ]
            )
        for action, index in (("chat", "1"), ("plan", "2")):
            key = keys.get(action)
            if not key:
                continue
            self.tmux(
                [
                    "bind-key",
                    key,
                    *self.select_pane_keeping_mobile_zoom(
                        index, unzoom_on_desktop=True
                    ),
                ]
            )
        bound = sorted({key for key in keys.values() if key})
        self._seed_mobile_flags()
        self.tmux(
            ["set-option", "-g", "@hive_ide_bound_keys", " ".join(bound)]
        )
        self.tmux(["set-option", "-g", "@hive_ide_bound_version", __version__])
        self.tmux(
            ["set-option", "-t", self.target, self.HOOKS_VERSION_OPTION, __version__]
        )

    def verify_user_config(self) -> list[str]:
        findings: list[str] = []
        for path in (Path.home() / name for name in self.USER_CONFS):
            if not path.exists():
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for option in self.DEPENDED_OPTIONS:
                hits = [
                    (index + 1, line.strip())
                    for index, line in enumerate(lines)
                    if re.match(rf"\s*set(-option)?\s+(-\w+\s+)*{option}\b", line)
                ]
                if len(hits) > 1:
                    positions = ", ".join(f"line {line}" for line, _ in hits)
                    findings.append(
                        f"WARN {path.name}: `{option}` set {len(hits)}x ({positions}); "
                        f"last wins: {hits[-1][1]!r}"
                    )
        return findings

    def _record_open_error(
        self, record: dict[str, Any], error: HiveIdeError
    ) -> dict[str, str]:
        detail = str(error)
        self.store.write(
            "errors",
            record["id"],
            {
                "schema_version": SCHEMA_VERSION,
                "workspace_key": self.store.workspace_key,
                "session_id": record["id"],
                "component": "frame:open",
                "summary": f"Could not open session {record['name']}",
                "detail": detail[:8192],
                "retryable": True,
                # Cause-agnostic on purpose: this text named the session directory
                # and the package source whatever the cause, so a held conversation
                # — the one failure that recurs — sent the reader looking at two
                # things that were fine. `detail` says what actually happened.
                "recovery": (
                    "Resolve the cause in `detail`, then run hive-ide open again."
                ),
                "observed_at": utc_now(),
            },
        )
        return {"session_id": record["id"], "name": record["name"], "error": detail}

    def _clear_open_error(self, record: dict[str, Any]) -> None:
        current = self.store.read("errors", record["id"])
        if current and current.get("component") == "frame:open":
            self.store.delete("errors", record["id"])

    #: Every tmux hook `bind_keys` installs on the frame's session.
    #:
    #: A tmux server keeps the hooks it was given when it started, so installing
    #: a newer hive-ide updates the CLI and leaves a RUNNING frame on the hooks
    #: of whatever version opened it -- `bind_keys` only runs from `open`. On
    #: 2026-11-10 that shipped a fix nobody could use: servers started by 1.0.113
    #: had neither election hook, so the frame could not re-elect and the user hit
    #: the bug the release had just fixed. `missing_frame_hooks` detects it and
    #: `reinstall_hooks` repairs it, without opening anything.
    #:
    #: Kept as data rather than read back out of `bind_keys` so the two can be
    #: compared: a test asserts every hook that method installs appears here, so a
    #: hook added later cannot go unnoticed by the check that exists to notice it.
    FRAME_HOOKS: tuple[str, ...] = (
        "session-window-changed",
        "client-resized",
        "client-attached",
        "client-detached",
        "client-focus-in",
        "client-active",
        # Zoom follows focus on a mobile frame. Listed here so a frame opened by
        # an older package — which left the three crushed columns behind on any
        # focus change — is reported stale and repaired without reopening.
        "after-select-pane",
    )

    @staticmethod
    def zoom_when_mobile() -> str:
        """Zoom the focused pane IF the window is mobile and not already zoomed.

        IDEMPOTENT on purpose: `resize-pane -Z` is a TOGGLE, and this command is
        issued from two places at once — the `after-select-pane` hook and the pane
        keys — so a bare toggle would have them undo each other. Applying this one
        three times running leaves the window zoomed (measured).

        The width is tested by the shell, which no tmux version can read as text;
        the zoom flag is tested by a FORMAT, which tmux evaluates synchronously in
        its own command queue, immediately before the resize. The shell's answer
        is necessarily stale by the time the subprocess returns — two overlapping
        selections can both see "not zoomed" — and the inner check is what closes
        that window (Codex review, 2026-11-17).
        """
        return (
            "if-shell -F '#{&&:"
            + IdeLayout.tmux_mobile_flag_format()
            + ",#{==:#{window_zoomed_flag},0}}' 'resize-pane -Z'"
        )

    @staticmethod
    def zoom_if_unzoomed() -> str:
        """`resize-pane -Z`, but only from unzoomed — the half that makes it idempotent.

        A bare toggle cannot be issued from two places, and this one is: the
        `after-select-pane` hook and the pane keys both ask for the same thing.
        Evaluated by tmux in its own command queue, so there is no yield between
        reading the flag and resizing, and nothing can slip in between — which is
        what a shell guard could not promise (Codex review, 2026-11-17).
        """
        return 'if-shell -F "#{==:#{window_zoomed_flag},0}" "resize-pane -Z"'

    @staticmethod
    def select_pane_keeping_mobile_zoom(
        index: str, *, unzoom_on_desktop: bool = False
    ) -> list[str]:
        """`if-shell` args for a pane key: select, and on a mobile window zoom too.

        The hook alone is not enough. tmux returns EARLY from `select-pane` when
        the target is already the active pane, and fires no `after-select-pane`
        with it — so after a manual `prefix z` on a mobile window, pressing the
        key for the pane you are already in left you unzoomed, where the binding
        this replaced would have zoomed it (Codex review, 2026-11-17). Pressing a
        pane's own key is exactly how someone asks for that pane.

        Safe beside the hook because the zoom half is idempotent: when the hook
        has already zoomed, the inner check sees it and does nothing.
        """
        desktop = (
            # Kept from the binding this replaced: on a WIDE screen the pane keys
            # are also how you leave a zoom, and tmux fires no `after-select-pane`
            # for the pane already active, so pressing `chat` on an already-zoomed
            # chat pane simply stayed zoomed with the other columns hidden (Codex
            # review, 2026-11-17). The sidebar key never did this and still does
            # not: it is how you reach the list, not how you toggle the layout.
            "if-shell -F '#{window_zoomed_flag}' "
            f"'resize-pane -Z ; select-pane -t .{index}' "
            f"'select-pane -t .{index}'"
            if unzoom_on_desktop
            else f"select-pane -t .{index}"
        )
        return [
            "if-shell",
            "-F",
            IdeLayout.tmux_mobile_flag_format(),
            f"select-pane -t .{index} ; {Frame.zoom_if_unzoomed()}",
            desktop,
        ]

    def installed_frame_hooks(self) -> set[str] | None:
        """Hook names the live server carries, or None when it could not be read.

        None and the empty set are DIFFERENT answers and the caller must not
        collapse them: "I could not ask" is unknown, while "I asked and it has
        none" is the stalest server there is -- the one that most needs
        repairing. Returning an empty set for both reported it as healthy
        (Codex review, 2026-11-11).
        """
        result = self.tmux(["show-hooks", "-t", self.target])
        if result.returncode != 0:
            return None
        return {
            line.split("[", 1)[0].strip()
            for line in result.stdout.splitlines()
            if line.strip() and not line.startswith(" ")
        }

    def missing_frame_hooks(self) -> list[str]:
        """Which of `FRAME_HOOKS` the running server does NOT have.

        Three states, not two (`unknown-is-not-a-verdict`). No frame running:
        absence of a server is not a stale server, and reporting one would make
        every machine without a frame open look broken. Unreadable: nothing is
        claimed either way. A server that answers and carries NO hooks: every
        one of them is missing, which is a real finding and the state most in
        need of `activate` -- not a quieter version of "could not tell".
        """
        if not self.exists():
            return []
        installed = self.installed_frame_hooks()
        if installed is None:
            return []
        return [hook for hook in self.FRAME_HOOKS if hook not in installed]

    def binding_version(self) -> str | None:
        """The package version that last wrote this server's hooks and bindings.

        `bind_keys` stamps `@hive_ide_bound_version` as its last act, so this is
        the only honest answer to "is this server running the current
        behaviour?". Hook NAMES cannot answer it: a version that changes what an
        existing hook runs — as 1.0.117 did, wrapping three of them in the
        attention stamp — leaves every name in place on a server that is
        thoroughly stale (Codex review, 2026-11-11).

        None when the option is unreadable or was never stamped. Neither is
        evidence of staleness, so neither produces a finding on its own.
        """
        result = self.tmux(
            ["show-option", "-qv", "-t", self.target, self.HOOKS_VERSION_OPTION]
        )
        session_stamp = result.stdout.strip() if result.returncode == 0 else ""
        legacy = self._attributable_legacy_stamp() if not session_stamp else ""
        # BOTH are consulted, worst-first. Returning as soon as the session stamp
        # exists stopped checking the server-wide one, and on a shared socket
        # another workspace on a different version can overwrite the global key
        # bindings while this session's hooks stay current. Whichever stamp
        # disagrees with this package is the answer; a matching one cannot vouch
        # for the other. A server carrying NEITHER is genuinely unknown — and
        # every server in the field today carries only the legacy one, so reading
        # the session option alone would report an outdated server as unknown and
        # drop its upgrade warning.
        return session_stamp or legacy or None

    def key_binding_version(self) -> str | None:
        """The version that last wrote this SERVER's key bindings, or None.

        A different question from `binding_version`, and they were conflated.
        tmux key bindings are server-wide, so on a shared socket another
        workspace on an older version can overwrite them while this session's
        hooks stay perfectly current — the frame then has current hooks and
        someone else's bindings, and one combined answer could report either
        while hiding the other.
        """
        result = self.tmux(["show-option", "-gvq", "@hive_ide_bound_version"])
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def _attributable_legacy_stamp(self) -> str:
        """The server-wide stamp, but only when it can be about THIS session.

        A session with no stamp of its own predates the per-session one, and for
        the overwhelmingly common case — one workspace, one socket, one session —
        the server-wide stamp is about it and is the only evidence there is.
        Ignoring it would report every server in the field as unknown and drop
        the upgrade warning they need.

        But the stamp is server-wide, so the moment a socket carries MORE than
        one session it is unattributable: a sibling refreshed by this version
        sets it, and an un-refreshed session would then read as current on
        someone else's evidence — which is the cross-session bug the per-session
        stamp exists to close, walked back in through the migration door. Found
        by a real two-session probe; a mocked one cannot see it, because the mock
        decides the answer.

        So: exactly one session means attributable, anything else means unknown,
        and an unknown session is still caught by its MISSING HOOK NAMES.
        """
        listed = self.tmux(["list-sessions", "-F", "#{session_name}"])
        if listed.returncode != 0:
            return ""
        names = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
        if len(names) != 1:
            return ""
        result = self.tmux(["show-option", "-gvq", "@hive_ide_bound_version"])
        return result.stdout.strip() if result.returncode == 0 else ""

    def stale_bindings(self) -> dict[str, Any]:
        """Why this running server is behind, if it is.

        Two independent signals, because each catches what the other cannot. A
        MISSING HOOK is a server older than the hook itself. A stamp that does
        not match this package is a server whose hooks are all named correctly
        and run the wrong thing.
        """
        if not self.exists():
            # Every key the running branch returns, so a caller reading the
            # result cannot crash on a frame that simply is not up.
            return {
                "running": False,
                "missing_hooks": [],
                "bound_version": None,
                "key_binding_version": None,
                "stale": False,
            }
        missing = self.missing_frame_hooks()
        hooks = self.binding_version()
        keys = self.key_binding_version()
        # Three independent signals, because each catches what the others cannot:
        # a missing hook NAME is a server older than the hook itself; a hooks
        # stamp that disagrees is a session whose hooks are all named correctly
        # and run the wrong thing; a key-binding stamp that disagrees is a server
        # whose BINDINGS were last written by a different version, which on a
        # shared socket can be another workspace entirely.
        #
        # An unknown stamp is never a mismatch — a server predating either option
        # reports None, and calling that stale would flag it forever with a
        # remedy that cannot clear it.
        #
        # Residual and accepted: a session with no stamp of its own, on a socket
        # shared with others, whose hooks are old but whose hook NAMES are
        # unchanged, reads as current. There is no per-session evidence to use,
        # and the cost is a missed suggestion rather than a wrong action —
        # `activate` is idempotent and can simply be run.
        return {
            "running": True,
            "missing_hooks": missing,
            "bound_version": hooks,
            "key_binding_version": keys,
            "stale": (
                bool(missing)
                or (hooks is not None and hooks != __version__)
                or (keys is not None and keys != __version__)
            ),
        }

    def reinstall_hooks(self) -> dict[str, Any]:
        """Put this package's hooks on a frame that is ALREADY running.

        Hooks, key bindings and options only: `bind_keys` builds no window,
        respawns no pane and kills nothing, which is what makes this safe to run
        against a frame somebody is working in. It is the activation half of an
        upgrade -- the CLI path is live the moment a host installs, and this is
        what the panes' own server needs.
        """
        before = self.stale_bindings()
        self.bind_keys()
        after = self.stale_bindings()
        return {
            "missing_before": before["missing_hooks"],
            "missing_after": after["missing_hooks"],
            "version_before": before["bound_version"],
            "version_after": after["bound_version"],
            "was_stale": before["stale"],
            "still_stale": after["stale"],
        }

    #: Session option naming the version that last wrote THIS SESSION's hooks.
    #:
    #: Separate from the server-global `@hive_ide_bound_version`, which tracks
    #: the KEY BINDINGS, because tmux keeps the two at different scopes: bindings
    #: are server-wide, hooks are per session. One stamp covering both meant that
    #: on a socket carrying two workspaces, one session's `bind_keys` updated the
    #: global version and the other session's stale hooks then read as current
    #: whenever their names happened to be unchanged.
    HOOKS_VERSION_OPTION = "@hive_ide_hooks_version"

    #: Session option naming the client that most recently attached, gained
    #: focus, or started being typed into -- stamped by the hooks that know, and
    #: the top-ranking fact about which screen is in use. See `attached_clients`.
    ATTENTION_OPTION = "@hive_ide_attention"

    def attention_client(self) -> str:
        """The client tmux last told us the human turned to, or `""`.

        Read from a session option rather than passed in, so that two elections
        running at once see the SAME answer: the hooks stamp it before either of
        them starts, which is what keeps `_intended_controller` pure.
        """
        result = self.tmux(
            ["show-options", "-qv", "-t", self.target, self.ATTENTION_OPTION]
        )
        return result.stdout.strip() if result.returncode == 0 else ""

    def attached_clients(self) -> list[dict[str, Any]]:
        """Clients attached to this frame, the one in USE first.

        `controller` is the one client whose size the frame obeys. The rest are
        MIRRORS: `ignore-size` clients that render the same windows, truncated to
        their own terminal, without a vote on geometry. See `elect_controller`.

        Ranked `focused`, then activity, then creation, then pid. Until 1.0.117
        this ranked by CREATION alone, which made the newest ATTACH the
        controller forever: a narrow screen that attached later owned the frame
        even after hours of disuse, and returning to the wide one promoted
        nothing, because the only elections ran on attach and detach. Found
        2026-11-10 — a 49x44 client idle 4.3h held a 203x68 one hostage, so the
        window sat at 49 columns, below the mobile threshold, zoomed to a single
        unusable pane.

        So creation is no longer the question — "which screen is the human at?"
        is. ATTENTION answers it outright: tmux names the triggering client to
        the hook that fires, and those hooks stamp it (`attention_client`). The
        rest are fallbacks for an election no attention event triggered, such as
        a detach: `focused`, because a screen can be read without being typed
        into; then activity; then creation; then `client_pid`, a process started
        later holding the higher one.

        Attention is not a refinement of activity, it REPLACES it as the primary
        key, because activity cannot answer during the second that matters.
        `client_activity` is whole seconds, so for the whole second in which two
        screens attach, every remaining key ties -- and `client-active` fires
        exactly once, on the first keystroke, right inside that second (measured:
        `temp/scripts/probe-client-active.py`). Ranked without attention the one
        election that runs lands on the tie, picks by pid, and nothing re-runs.

        Every key is read from tmux, none from the caller, so this stays PURE:
        see `_intended_controller`.
        """
        attention = self.attention_client()
        result = self.tmux(
            [
                "list-clients",
                "-t",
                self.target,
                "-F",
                "#{client_name}\t#{client_width}\t#{client_height}"
                "\t#{client_activity}\t#{client_flags}"
                "\t#{client_created}\t#{client_pid}",
            ]
        )
        if result.returncode != 0:
            return []
        clients: list[dict[str, Any]] = []
        for line in result.stdout.splitlines():
            name, width, height, activity, flags, created, pid = (
                line.split("\t") + [""] * 7
            )[:7]
            if not name:
                continue
            clients.append(
                {
                    "client": name,
                    "size": f"{width}x{height}",
                    "last_active_epoch": int(activity) if activity.isdigit() else None,
                    "created_epoch": int(created) if created.isdigit() else None,
                    "pid": int(pid) if pid.isdigit() else None,
                    "attention": bool(attention) and name == attention,
                    "focused": "focused" in flags.split(","),
                    "controller": "ignore-size" not in flags.split(","),
                }
            )
        clients.sort(key=Frame._client_rank, reverse=True)
        return clients

    @staticmethod
    def _client_rank(client: dict[str, Any]) -> tuple[int, int, int, int, int]:
        """Rank one client for `attached_clients` — see its docstring.

        Tolerates a client dict without `attention` or `focused`: both keys are
        newer than the callers that build these by hand.
        """
        return (
            1 if client.get("attention") else 0,
            1 if client.get("focused") else 0,
            client.get("last_active_epoch") or 0,
            client.get("created_epoch") or 0,
            client.get("pid") or 0,
        )

    #: A stale election re-reads and corrects itself rather than locking. Three
    #: attempts: concurrent elections agree on the answer (see
    #: `_intended_controller`), so this only has to outlast clients arriving
    #: mid-election, never a disagreement.
    ELECTION_ATTEMPTS = 3

    @staticmethod
    def _intended_controller(clients: list[dict[str, Any]]) -> str | None:
        """Who should be sizing the frame, given this client list.

        The screen the human is at, full stop — `attached_clients` is ordered
        for exactly this. PURE, and that is the point: every concurrent
        election derives the same answer from the same facts, so two overlapping
        elections cannot disagree, only arrive at the same place twice.

        It is also an invariant that can be CHECKED without trusting the flags,
        which is what lets an election verify its own work below.
        """
        return clients[0]["client"] if clients else None

    def elect_controller(self) -> str | None:
        """Give the newest screen sole say over the frame's geometry.

        MIRRORING. One controller, N mirrors: every other client is flagged
        `ignore-size`, so tmux stops counting it when it sizes the window. A
        mirror still shows the same windows live, in its own terminal, at
        whatever size the controller dictates -- tmux truncates the view when the
        mirror is smaller, and `refresh-client -U/-D/-L/-R` pans it.

        This replaces attaching with `-d`. Until 2026-11-07 a second `open`
        DETACHED whoever was already there, because two clients of different
        sizes made `window-size latest` flip the window's geometry between them
        and reflow every pane -- which is what people reported as the frame
        freezing (1.0.93/1.0.94). Eviction treated the symptom. `ignore-size`
        removes the cause: a client with no vote cannot flip anything, so a
        stale 126x33 beside a live 203x70 is now inert rather than destructive,
        and the second screen no longer has to be thrown off to keep the first
        one stable.

        Elections run from asynchronous `run-shell -b` hooks, so several can
        overlap, and an earlier one can hold a client list from before the newest
        client existed. Writing that stale answer would leave TWO controllers and
        restore the competing votes -- so the election re-reads afterwards and
        retries until what it sees is what `_intended_controller` would choose.
        Read-then-write cannot be made atomic here, but it can be made
        self-correcting, which needs no lock and cannot deadlock a frame.

        Retrying alone was not enough: with three stale attempts each losing its
        race, the election could still exit leaving two controllers and nothing
        scheduled to repair them. So elections are SERIALIZED on the workspace
        lock -- the same cross-process lock state mutations take -- and the
        retry loop stays only as a backstop for a client arriving mid-election.
        Elections are a handful of tmux calls and run from a background hook, so
        waiting for the lock costs nothing anyone can see.

        Returns the elected client, or None when nothing is attached.
        """
        with self.store.mutation_lock():
            return self._elect_controller_locked()

    def _elect_controller_locked(self) -> str | None:
        """`elect_controller`'s body, with the workspace lock already held."""
        controller: str | None = None
        for _ in range(self.ELECTION_ATTEMPTS):
            clients = self.attached_clients()
            if not clients:
                return None
            controller = self._intended_controller(clients)
            for client in clients:
                if client["client"] == controller:
                    continue
                self.tmux(["refresh-client", "-t", client["client"], "-f", "ignore-size"])
            # A leading `!` clears a flag on an already-attached client.
            self.tmux(["refresh-client", "-t", controller, "-f", "!ignore-size"])

            after = self.attached_clients()
            if not after:
                return None
            holding = [c["client"] for c in after if c["controller"]]
            if holding == [self._intended_controller(after)]:
                return holding[0]
        return controller

    def plan_launch_stagger(
        self, sessions: list[dict[str, Any]] | None = None
    ) -> dict[str, float]:
        """Decide this open's launch order NOW, before anything builds a window.

        `open` is not the only thing that builds windows: the CLI repairs first,
        and repair builds any window that is missing. Deciding the order inside
        `open` therefore decided nothing — by the time it ran, every window
        already existed, the schedule was empty, and a cold start still launched
        the whole frame in one burst. So the caller plans first and every `build`
        that follows honours the plan, whichever of them does the building.
        """
        sessions = self.store.list("sessions") if sessions is None else sessions
        self._launch_plan = self._launch_schedule(sessions, self.current_window())
        return self._launch_plan

    def current_window(self) -> str | None:
        """The window this frame is displaying, or None if there is no frame."""
        if not self.exists():
            return None
        return self.tmux(
            ["display-message", "-p", "-t", self.target, "#{window_id}"]
        ).stdout.strip() or None

    def _launch_schedule(
        self, sessions: list[dict[str, Any]], current_window: str | None
    ) -> dict[str, float]:
        """How long each session's driver launch waits, keyed by session id.

        The session whose window this `open` will land on gets nothing to wait
        for — that is the whole point, and it is why the schedule is decided here
        rather than inside `build`, which sees one session at a time and cannot
        know which one the user is about to look at.

        Only launches this `open` actually STARTS are staggered: a session that
        already has a window is not rebuilt, and a sleeping one starts no driver,
        so neither belongs in the queue. Counting them would leave real launches
        waiting out slots that nothing occupies.
        """
        existing = self.windows()
        selected = next(
            (
                record["id"]
                for record in sessions
                if current_window and existing.get(record["id"]) == current_window
            ),
            None,
        )
        if selected is None:
            # No frame yet, or its current window is gone: `open` selects the
            # first session that gets a window, and the list is ordered by
            # activity, so that is the one most recently worked in.
            selected = next(
                (record["id"] for record in sessions if record["id"] not in existing),
                None,
            )
        queue = [
            record["id"]
            for record in sessions
            if record["id"] not in existing
            and record["id"] != selected
            and not self._is_sleeping(record)
            # A terminal session's "agent" is a shell: it costs nothing to start,
            # so staggering it buys no time and would put a queue notice in front
            # of a pane the user expects to be a prompt.
            and (record.get("driver") or {}).get("id") != "term"
            # A session carrying a handoff or a launch prompt has a ONE-SHOT
            # instruction, and `_finish_build` drops it from the record as soon as
            # the pane holds it — so while a gate waits, the queued process is the
            # only copy left, and killing that pane loses the instruction. It is
            # also a session someone has just set up, which is the last one to
            # make wait.
            and not record.get("handoff")
            and not record.get("launch_prompt")
        ]
        return {
            session_id: (index // self.LAUNCH_BATCH) * self.LAUNCH_BATCH_SECONDS
            for index, session_id in enumerate(queue)
        }

    def open(self, *, no_attach: bool = False) -> dict[str, Any]:
        self.require_tmux()
        sessions = self.store.list("sessions")
        if not sessions:
            raise UsageError("This workspace has no sessions. Run hive-ide create first.")
        current_window = self.current_window()
        if self._launch_plan is None:
            # Called directly rather than through the CLI, so nothing has planned
            # this open's launch order; plan it here, where no window has been
            # built yet either.
            self.plan_launch_stagger(sessions)
        built: list[str] = []
        built_sleeping: list[str] = []
        built_driverless: list[str] = []
        failed: list[dict[str, str]] = []
        for record in sessions:
            try:
                if self.ensure(record):
                    if self._is_sleeping(record):
                        built_sleeping.append(record["id"])
                    else:
                        built.append(record["id"])
            except HeldConversationError as exc:
                # One session's collision must not cost the frame. The window still
                # goes up — without a driver — so the session stays reachable: its
                # sidebar row marks the error, the error key shows this text, and
                # `hive-ide chat` can start a fresh conversation from there. The
                # failed build already killed its half-built window, so this starts
                # clean. Recorded as failed either way, and deliberately NOT cleared.
                failed.append(self._record_open_error(record, exc))
                try:
                    self.build(record, no_driver=str(exc))
                    built_driverless.append(record["id"])
                except HiveIdeError:
                    pass
                continue
            except HiveIdeError as exc:
                failed.append(self._record_open_error(record, exc))
                continue
        windows = self.windows()
        if not windows:
            # The reasons are already in hand, and this is the only place the user
            # ever sees. Pointing at `verify` and dropping them stranded a machine
            # for three days: the per-session detail was computed, written to the
            # error store, and then discarded from the output.
            reasons = "; ".join(
                f"{failure['name']}: {failure['error']}" for failure in failed
            )
            # tmux's "missing or unsuitable terminal" is a property of the
            # ENVIRONMENT, not of these sessions. Listing it once per session
            # reads as "my sessions are broken" and sends the reader to the
            # session store, which is why a terminal problem cost three days
            # once already. Name the real cause, once.
            if "unsuitable terminal" in reasons:
                raise UsageError(
                    "No session windows could be opened: tmux will not run with "
                    f"TERM={os.environ.get('TERM') or '<unset>'} on this host, so "
                    f"none of the {len(failed)} session(s) could start. This is the "
                    "terminal, not the sessions — install a terminfo entry for it, "
                    "or set TERM to one this host has. tmux said: " + reasons
                )
            raise UsageError(
                f"No session windows could be opened; {len(failed)} session(s) "
                f"failed. {reasons or 'No reason was recorded.'}"
            )
        self.bind_keys()
        selected_window = (
            current_window
            if current_window in windows.values()
            else next(
                (
                    windows.get(record["id"])
                    for record in sessions
                    if windows.get(record["id"])
                ),
                None,
            )
        )
        if selected_window and selected_window != current_window:
            self.tmux(["select-window", "-t", selected_window])
        if not no_attach:
            # MIRRORING, not eviction. This used to attach with `-d`, detaching
            # whoever was already here (2026-10-13): two clients of different
            # sizes made `window-size latest` flip the window's geometry between
            # them and reflow every pane, which is what people reported as the
            # frame freezing. The damage came from the extra VOTE, not the extra
            # client, so the incumbents stay attached as `ignore-size` mirrors
            # and keep watching — same frame, live, truncated to their terminal.
            #
            # Nothing is demoted HERE, deliberately. `execvp` replaces this
            # process, so a demotion made now cannot be undone if the attach
            # then fails (no terminal, for instance): tmux never fires
            # `client-attached`, no election runs, and every client is left a
            # mirror with the window frozen at a departed screen's size. It is
            # also unnecessary — the client this attach creates is the newest,
            # and `_intended_controller` picks the newest, so it takes control
            # through the ordinary `client-attached` election.
            # The pinned socket directory has to reach THIS call as well. `tmux()`
            # passes it per subprocess, but `execvp` inherits the ambient
            # environment, so a pinned frame could be built successfully and then
            # attach to nothing — or to a different server that happens to share
            # the name. Set it in our own environment first, since `execvp`
            # replaces the process and there is nothing to restore.
            if self.socket_tmpdir:
                os.environ["TMUX_TMPDIR"] = self.socket_tmpdir
            os.execvp("tmux", ["tmux", "-L", self.socket, "attach", "-t", self.target])
        return {
            "tmux_socket": self.socket,
            "tmux_session": self.target,
            "built": built,
            "built_sleeping": built_sleeping,
            "built_driverless": built_driverless,
            "failed": failed,
            "windows": len(windows),
        }
