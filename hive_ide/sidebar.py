#!/usr/bin/env python3
"""Live, interactive sidebar for the `ide` tmux frame — one instance per window.

Run as a bare process in each window's left pane (plan D4/D20):

    python3 -m hive_ide.sidebar --state-home <state> --workspace-key <repo>

Stdlib only — it must NOT boot the foreground CLI runtime (a dozen panes doing so
would waste memory). It re-reads the per-workspace registry via `StateIO`,
repaints a Zed-style list, and — when its pane is focused — lets you move a
selection with **↑/↓**, **Enter to switch** to that session's window, and **→ to
go back to the chat pane** leaving the selection untouched:

    <agent-icon>  <name>        ← name ORANGE for the current window;
                  <rel-time>       filled bar for the browse selection

Rendering: every line is hard-truncated with an ellipsis, cleared to end-of-line,
and auto-wrap is off — so a narrow pane never reflows and a shorter redraw never
leaves stale characters. Input uses cbreak mode (signals still work) + `select`,
so it also refreshes on a timer while idle.
"""
from __future__ import annotations

import os
import argparse
import re
import select
import subprocess
import sys
import time
from dataclasses import dataclass
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path

from . import PROTOCOL_VERSION, __version__

try:                       # POSIX only (tmux is Unix); keep importable elsewhere
    import termios
    import tty
except ImportError:
    termios = None
    tty = None

from .config import _sidebar_config
from .layout import IdeLayout
from .python_cmd import PythonCommand
from .tmux_cmd import TmuxCommand
from .sidebar_grid import SidebarGrid
from .checkout_cache import CheckoutRefresher
from .sidebar_plugins import SidebarProviderRegistry
from .state_compat import StateIO

_DEFAULT_PROVIDERS = SidebarProviderRegistry()
_DEFAULT_SIDEBAR = _sidebar_config({}, _DEFAULT_PROVIDERS)


@dataclass
class SidebarCursorState:
    cursor: int = -1
    session_id: str = ""
    focused: bool = False

    def reconcile(
        self,
        session_ids: list[str],
        *,
        free: bool,
        archive_mode: bool,
        current_session_id: str,
    ) -> "SidebarCursorState":
        if not session_ids:
            return SidebarCursorState(0, "", self.focused)
        cursor = self.cursor
        if self.session_id in session_ids and (self.focused or archive_mode or free):
            cursor = session_ids.index(self.session_id)
        elif not self.focused or (not free and (cursor < 0 or cursor >= len(session_ids))):
            cursor = (
                session_ids.index(current_session_id)
                if current_session_id in session_ids
                else 0
            )
        else:
            cursor = max(0, min(cursor, len(session_ids) - 1))
        return SidebarCursorState(cursor, session_ids[cursor], self.focused)

    def activate_chat(self, session_ids: list[str]) -> "SidebarCursorState":
        session_id = (
            session_ids[self.cursor]
            if 0 <= self.cursor < len(session_ids)
            else ""
        )
        return SidebarCursorState(self.cursor, session_id, False)


@dataclass
class SidebarCommandRunner:
    state_home: Path
    workspace_key: str
    python: str = sys.executable

    def cli(self, args: list[str]) -> bool:
        """Run one public CLI mutation in response to a deliberate user action."""
        try:
            r = subprocess.run(
                PythonCommand.cli_argv(
                    [
                        "--state-home",
                        str(self.state_home),
                        "--workspace-key",
                        self.workspace_key,
                        *args,
                    ],
                    python=self.python,
                ),
                cwd=self.workspace_key,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return r.returncode == 0

    def window_id(self, session_id: str) -> str | None:
        listing = TmuxCommand.query(
            ["list-windows", "-a", "-F", "#{window_id}\t#{@hive_ide_session_id}"]
        )
        if listing is None:
            return None
        return next(
            (
                line.split("\t", 1)[0]
                for line in listing.splitlines()
                if line.endswith(f"\t{session_id}")
            ),
            None,
        )

    def is_sleeping(self, session_id: str) -> bool:
        try:
            found = StateIO.find_by_id(self.state_home, self.workspace_key, session_id)
        except Exception:
            return False
        if found is None:
            return False
        record = found[2]
        return (record.get("sleep") or {}).get("state") == "sleeping"

    def switch(self, session_id: str) -> bool:
        """Select a session window and focus its agent/chat pane.

        Returns true only when the chat pane was deliberately activated. Sleeping
        sessions may be selected for inspection, but sidebar selection is not a
        wake action; `hive-ide chat` owns that path.
        """
        sleeping = self.is_sleeping(session_id)
        target = self.window_id(session_id)
        if target is None:
            if sleeping:
                return False
            args = ["repair", f"--session-id={session_id}"]
            if socket := os.environ.get("HIVE_IDE_TMUX_SOCKET"):
                args.append(f"--tmux-socket={socket}")
            if not self.cli(args):
                return False
            target = self.window_id(session_id)
        if target is None:
            return False
        window = TmuxCommand.fire(["select-window", "-t", target])
        pane = TmuxCommand.fire(
            ["select-pane", "-t", f"{target}.0" if sleeping else f"{target}.1"]
        )
        if window == 0 and pane == 0:
            self.wake_sidebar(target)
        return window == 0 and pane == 0 and not sleeping

    @staticmethod
    def wake_sidebar(window_id: str) -> None:
        """Wake the target window's sidebar so the active row repaints immediately.

        Each IDE window owns a sidebar process. When a click selects another window, tmux
        switches the chat pane at once, but the newly visible sidebar may be blocked in
        its idle select() wait until the next refresh tick. Sending a focus-out report to
        that sidebar pane is harmless input: it marks the sidebar unfocused and forces a
        prompt redraw without stealing focus from the chat pane.
        """
        TmuxCommand.fire(["send-keys", "-t", f"{window_id}.0", "-l", "\x1b[O"])

    def focus_agent(self, session_id: str) -> None:
        target = self.window_id(session_id)
        if target is None:
            return
        # A server that never answers leaves the window as it is, which is the
        # inert outcome: an unzoom nothing asked for is worse than no unzoom.
        zoomed = TmuxCommand.query(
            ["display-message", "-p", "-t", target, "#{window_zoomed_flag}"]
        )
        if (zoomed or "").strip() == "1":
            TmuxCommand.fire(["resize-pane", "-Z", "-t", target])
        TmuxCommand.fire(["select-pane", "-t", f"{target}.1"])

    def resume(self, session_id: str) -> bool:
        """Resume an archived session, repair its window, and focus chat."""
        if not session_id:
            return False
        args = [
            "resume",
            f"--session-id={session_id}",
            *(
                [f"--tmux-socket={socket}"]
                if (socket := os.environ.get("HIVE_IDE_TMUX_SOCKET"))
                else []
            ),
        ]
        if not self.cli(args):
            return False
        self.focus_agent(session_id)
        return True


class IdeSidebar:
    """Interactive render loop for one window's sidebar pane."""

    TICK_SECONDS = 0.5
    HIDDEN_TICK_SECONDS = 5.0
    NO_WRAP, HOME, EL, CLEAR_BELOW, RESET = "\x1b[?7l", "\x1b[H", "\x1b[K", "\x1b[J", "\x1b[0m"
    CLEAR_SCREEN = "\x1b[2J"
    # The alternate screen: tmux never reflows it on a width change. Entering it is a
    # no-op once the pane is already there, so every frame can carry it.
    ALT_SCREEN = "\x1b[?1049h"
    # Selection uses a REAL background colour, not reverse-video (SGR 7): erase-to-EOL
    # fills with the background colour, and reverse is only an attribute — so a
    # reverse-video bar stops at the text instead of reaching the pane edge.
    # Browse selection keeps the legacy IDE's high-contrast palette: green for the
    # current window, teal for any other selected row.
    SEL_CUR = "\x1b[48;5;46m\x1b[38;5;16m"
    SEL_ALT = "\x1b[48;5;51m\x1b[38;5;16m"
    # The window you are actually IN, when it is NOT the browse selection: a subtle dark
    # fill so "you are here" is visible even while you type in the agent pane — deliberately
    # far quieter than the cyan selection bar. Tune the 238 (→ darker/lighter) to taste.
    CUR_BG = "\x1b[48;5;238m"
    # The current window's NAME sits on CUR_BG — in ORANGE (the 214 the inline name prompt
    # used before the modal superseded it). History: it was bright cyan (competing with the
    # selection teal), then a quiet light-grey — but grey left the fill doing ALL the work,
    # so "you are here" read as a background tint and nothing more. Orange is unclaimed by
    # any status here, so the current session's TEXT now says it too.
    # Selection still wins on focus: a selected row paints SEL_CUR/SEL_ALT over this.
    CUR_FG = "\x1b[1;38;5;214m"
    # Reset intensity + fg to default but KEEP the background — used inside a CUR_BG row so
    # an inline colour change doesn't punch a hole in the fill (a full RESET would clear the
    # bg, and the erase-to-EOL only re-fills to the RIGHT of the cursor, not behind it).
    KEEP_BG = "\x1b[22;39m"
    FOCUS_ON, FOCUS_OFF = "\x1b[?1004h", "\x1b[?1004l"   # ask tmux to report focus in/out
    MOUSE_ON, MOUSE_OFF = "\x1b[?1000h\x1b[?1006h", "\x1b[?1006l\x1b[?1000l"   # SGR mouse
    MOUSE_RE = re.compile(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
    ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    # A read can end mid-report, so the unterminated head of one (ESC through the
    # coordinates, no M/m yet) is carried to the next read instead of discarded.
    MOUSE_PARTIAL_RE = re.compile(rb"\x1b(\[(<\d*(;\d*(;\d*)?)?)?)?\Z")
    MOUSE_PARTIAL_MAX = 32        # longer than any real report → malformed, drop it
    # `ESC [ <` can only ever begin an SGR mouse report — no key produces it. So a tail
    # starting with it is never flushed as keystrokes, unlike a bare `ESC`/`ESC [`, which
    # might be a real Escape and must still fire.
    MOUSE_HEAD = b"\x1b[<"
    NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_ ")   # valid filter input
    # ESC-tail wait for a carried arrow/escape prefix (`\x1b`, `\x1b[`, `\x1bO`): if the
    # `[A` tail of an arrow arrives a beat after the ESC, too short a wait flushes the ESC
    # as a lone key and the arrow is lost. Matches the new-modal's ESC_PEEK_SECONDS.
    # NOTE: this is slow-link robustness only — it was NOT the cause of "arrows dead over
    # SSH". That was tmux: a wheel scroll under `mouse on` dropped the pane into copy-mode,
    # whose own Up/Down bindings ate the keys before the sidebar ever saw them. Claiming
    # the wheel (see _wheel_delta) is what actually keeps the pane out of copy-mode.
    PARTIAL_SECONDS = 0.4         # was 0.05 — too short for network latency
    # Row layout, must match render_lines: ENTRY_ROWS per entry in active mode; archive
    # mode has its own banner rows. ENTRY_ROWS is the FULL layout and a MAXIMUM, not a
    # constant: `_entry_rows` drops the spacer (→2) and then the sub-line (→1) when the
    # list would outgrow the pane. Whatever it returns MUST be used by both `render_lines`
    # and `_click_index` — if they disagree, clicks land on the wrong session.
    # Aliases of the single owner — NOT independent definitions. See ide_layout.py.
    HEADER_ROWS, HEADER_ROWS_ARCHIVE = IdeLayout.HEADER_ROWS, IdeLayout.HEADER_ROWS_ARCHIVE
    ENTRY_ROWS = IdeLayout.ENTRY_ROWS
    FOOTER_ROWS, FOOTER_ROWS_ARCHIVE = IdeLayout.FOOTER_ROWS, IdeLayout.FOOTER_ROWS_ARCHIVE
    WHEEL_UP, WHEEL_DOWN = 64, 65             # SGR mouse buttons for the scroll wheel
    # Sentinel for "the click landed on create". A negative int can never collide
    # with a real session index, so `_click_index` keeps one return type.
    PLUS_HIT = -1
    ARCHIVE_HIT = -2
    CREATE_FOOTER_HIT = -3
    FILTER_HIT = -4
    OPTIONS_HIT_BASE = -10000
    HEADER = "\x1b[1;38;5;250m"   # bold light grey
    ACTIVE = "\x1b[1;38;5;51m"    # bold bright cyan — the current window
    INACTIVE = "\x1b[38;5;252m"
    DIM = "\x1b[38;5;244m"        # relative time
    # Status dots (written by the agent hooks). Idle/unknown shows nothing, so a
    # dot always MEANS something — Zed-style.
    # The two dots share one column, so the comparison that matters is waiting-vs-working,
    # not either against the text: cyan/yellow reads as "needs you / in progress" at a
    # glance. Working was amber 214 until the current session's NAME took that orange
    # (`CUR_FG`) — a status dot and an identity colour must not be the same value.
    STATUS_DOT = {"waiting": ("●", "\x1b[1;38;5;51m"),    # bright cyan — needs you
                  "working": ("●", "\x1b[38;5;220m"),
                  "sleeping": ("💤", "\x1b[38;5;245m"),
                  "error": ("!", "\x1b[1;38;5;203m")}
    STALE_WORKING_SECONDS = 900   # past this, "working" is no longer first-hand news
    # Muted amber: still the working glyph, deliberately dimmer. A turn that outlives
    # STALE_WORKING_SECONDS is unremarkable — a long test suite, a slow deploy, a
    # hung command — and the agent writes `working` only at the turn BOUNDARY, so
    # there is no second write to refresh it mid-turn however alive it is.
    STALE_WORKING_COLOR = "\x1b[38;5;136m"
    PLUS = "+"                    # footer button — click to create an ide session
    # Green, deliberately NOT the cyan of ACTIVE/SEL_CUR: cyan means "the current
    # window" everywhere else in this list, so a cyan `+` read as a status rather than
    # a button. Green is unused here and says "create".
    PLUS_COLOR = "\x1b[1;38;5;46m"          # bright green — an affordance, not a status
    ARCHIVE_HEADER = "\x1b[1;38;5;245m"     # grey banner — you are browsing the archive

    @staticmethod
    def _rel_time(iso: str | None) -> str:
        if not iso:
            return ""
        try:
            t = datetime.fromisoformat(iso)
        except (ValueError, TypeError):
            return ""
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        secs = max(0, int((datetime.now(timezone.utc) - t).total_seconds()))
        if secs < 60:
            return ""
        mins = secs // 60
        if mins < 60:
            return f"{mins}m"
        hrs = mins // 60
        if hrs < 24:
            return f"{hrs}h"
        days = hrs // 24
        if days < 7:
            return f"{days}d"
        return f"{days // 7}w"

    @staticmethod
    def _age_seconds(iso: str | None) -> float:
        if not iso:
            return float("inf")
        try:
            t = datetime.fromisoformat(iso)
        except (ValueError, TypeError):
            return float("inf")
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - t).total_seconds())

    @staticmethod
    def _provider_mark(
        state_home: Path,
        session: dict,
        provider_id: str | None,
        sidebar: dict,
        providers: SidebarProviderRegistry,
    ) -> str:
        if not provider_id:
            return ""
        try:
            value = providers.get(provider_id).value(state_home, session)
        except (OSError, RuntimeError, ValueError):
            return ""
        icons = ((sidebar.get("icons") or {}).get("providers") or {}).get(
            provider_id, {}
        )
        if isinstance(value, str) and value.startswith("count:"):
            count = value.partition(":")[2]
            return count[:2] if count.isdigit() else ""
        return icons.get(value, icons.get("default", "")) if value else ""

    @staticmethod
    def _status_dot(
        skill_dir: Path,
        s: dict,
        current: bool = False,
        sidebar: dict | None = None,
    ) -> tuple[str, str]:
        """(glyph, color) for this session's agent status — ('','') when idle/unknown.

        `current` = this row IS the window you're in. Current rows still render the
        same status glyph as inactive rows; the highlight only changes the background.
        """
        settings = sidebar or _DEFAULT_SIDEBAR
        status_icons = (settings.get("icons") or {}).get("status") or {}
        if StateIO.read_error(skill_dir, s):
            return status_icons.get("error", "!"), IdeSidebar.STATUS_DOT["error"][1]
        st = StateIO.read_session_status(skill_dir, s)
        if not st:
            return "", ""
        state = st.get("state")
        _, color = IdeSidebar.STATUS_DOT.get(state, ("", ""))
        if state == "working" and IdeSidebar._age_seconds(st.get("ts")) > IdeSidebar.STALE_WORKING_SECONDS:
            # Do NOT blank it. The hook writes `working` once, at the start of the
            # turn, and does not write again until the turn ends — so the mark ages
            # at exactly the rate the agent is busy. Blanking it meant every turn
            # longer than the ceiling rendered as nothing at all, which is the glyph
            # an IDLE session shows: a session grinding through a 25-minute test run
            # looked identical to one doing nothing, and to one whose agent had died.
            # That is "unknown" being reported as a confident negative. Dim it
            # instead and let the row's relative time say how long — `● 25m` reads as
            # "working, 25 minutes in", and a crashed agent reads as `● 3d`, which is
            # obviously wrong rather than invisible.
            return status_icons.get(state, ""), IdeSidebar.STALE_WORKING_COLOR
        return status_icons.get(state, ""), color

    @staticmethod
    def _strip_ansi(text: str) -> str:
        return IdeSidebar.ANSI_RE.sub("", text)

    @staticmethod
    def _tmux_alerts() -> dict[str, str]:
        """Live tmux bell/activity markers keyed by IDE session id."""
        try:
            result = subprocess.run(
                [
                    "tmux",
                    "list-windows",
                    "-a",
                    "-F",
                    "#{@hive_ide_session_id}\t#{window_bell_flag}\t#{window_activity_flag}\t#{window_flags}",
                ],
                capture_output=True,
                text=True,
                timeout=1,
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        if result.returncode != 0:
            return {}
        alerts: dict[str, str] = {}
        for line in result.stdout.splitlines():
            session_id, bell, activity, flags = (line.split("\t") + ["", "", "", ""])[:4]
            if not session_id:
                continue
            if bell == "1" or "!" in flags:
                alerts[session_id] = "🔔"
            elif activity == "1" or "#" in flags:
                alerts[session_id] = "•"
        return alerts

    @staticmethod
    def _width() -> int:
        try:
            return max(8, os.get_terminal_size(sys.stdout.fileno()).columns)
        except OSError:
            return 24

    @staticmethod
    def _height() -> int:
        try:
            return max(4, os.get_terminal_size(sys.stdout.fileno()).lines)
        except OSError:
            return 24

    @staticmethod
    def _entry_rows(n_sessions: int, height: int, archive_mode: bool = False) -> int:
        """How many rows each session gets so the list FITS the pane.

        Full layout is 3 (name · sub-line · blank spacer). When the sessions would outgrow
        the pane the spacer goes first (→2), then the sub-line (→1) — losing decoration
        before losing sessions. Returns the densest-needed layout, never below 1.

        This is the fix for two bugs at once: the wasted blank rows on a short pane, AND
        clicks selecting the WRONG session — the click math divides by exactly this number,
        so a render that silently used a different row count mis-mapped every click.
        """
        return IdeLayout.entry_rows(n_sessions, height, archive_mode)

    @staticmethod
    def _viewport(
        sessions: list[dict],
        cursor: int,
        height: int,
        entry_rows: int,
        archive_mode: bool = False,
    ) -> tuple[list[dict], int, int]:
        """Visible session slice, plus cursor and start offset.

        The sidebar must never print more rows than its pane height. When a workspace has
        more sessions than one-row density can fit, keep the full cursor over the full
        list but render only the slice around it.
        """
        capacity = IdeLayout.session_capacity(height, entry_rows, archive_mode)
        if capacity <= 0 or not sessions:
            return [], 0, 0
        if len(sessions) <= capacity:
            return sessions, cursor, 0
        cursor = max(0, min(cursor, len(sessions) - 1))
        start = min(max(0, cursor - capacity // 2), len(sessions) - capacity)
        end = start + capacity
        return sessions[start:end], cursor - start, start

    @staticmethod
    def _wheel_delta(m: "re.Match[bytes]") -> int:
        """Cursor movement for one SGR mouse report: +1 wheel-up, -1 wheel-down, else 0.

        Direction is NATURAL/content-style, matching how the pane actually feels to use:
        the wheel moves the LIST under a fixed cursor, so pushing the wheel up walks the
        selection DOWN the list. (The opposite — wheel-up moving the selection up — read
        backwards in practice.)

        Claiming the wheel is not just a feature — it is what keeps tmux from treating the
        scroll as a scrollback gesture and dropping the pane into copy-mode, whose Up/Down
        bindings then swallow the arrow keys (the "arrows dead over SSH" report).
        """
        button, kind = int(m.group(1)), m.group(4)
        if kind != b"M":
            return 0
        if button == IdeSidebar.WHEEL_UP:
            return 1
        if button == IdeSidebar.WHEEL_DOWN:
            return -1
        return 0

    @staticmethod
    def _fit(text: str, width: int) -> str:
        return SidebarGrid.fit(text, width)

    @staticmethod
    def _row(content: str, highlight: bool = False, base: str = "") -> str:
        """One rendered line: erase the row FIRST, then draw over it.

        `\\x1b[K` erases from the cursor to the end of the line using the ACTIVE
        background colour (BCE), so `{base}{EL}` paints the whole row in the selection
        colour and the text then lands on top of it. The bar reaches the pane edge with
        no width arithmetic, exact regardless of emoji cell width — `base` must set a
        real bg (SEL_*); reverse-video would not fill.

        The erase used to TRAIL the content, which silently ate any glyph in the LAST
        column: with auto-wrap off (NO_WRAP) the cursor does not advance past the final
        cell, so the erase began ON it rather than after it. Everything further left
        rendered, which is what made it look like a data problem — the header `+` and a
        right-flush presence icon or status dot just never appeared.
        """
        return f"{base}{IdeSidebar.EL}{content}{IdeSidebar.RESET}"

    @staticmethod
    def _paint(lines: list[str], height: int | None = None) -> str:
        """Full-pane repaint for sidebar loops.

        Sidebar panes are long-running processes that survive resizes, source reloads, and
        occasional failed draws. Clearing only below the last rendered row can leave stale
        rows visible when the previous frame had more rows or when terminal scrollback text
        landed in the pane. A full visible-screen clear before each draw is cheap for a
        narrow sidebar and keeps old paths/error text from being mistaken for sessions.

        A frame must also survive a RESIZE with nobody left to repaint it. A hidden
        window's sidebar has exited, yet every window switch (`relayout --mode adopt`)
        and client resize (`snap`) resizes every window, hidden ones included — late,
        under load, often after the frame was painted. On the normal screen tmux keeps
        the BOTTOM of a full-height frame and the sessions at the top are lost:

        - narrower: tmux reflows, and every row that fills the full width (the
          current session's background fill, the right-aligned footer `+`) splits
          in two. The extra rows push the top rows into history.
        - shorter: tmux drops rows below the cursor first, then from the top. A
          frame that ends with the cursor on its last row loses its top rows.

        So each frame is drawn on the alternate screen, which tmux never reflows, and
        ends with the cursor parked at home. A shrink then trims the bottom: padding,
        and the footer only when the shrink is larger than the padding. The session
        rows survive. A focused loop re-parks the cursor on its input row afterwards;
        that pane has a live painter.
        """
        if height is not None and len(lines) < height:
            lines = [*lines, *(IdeSidebar._row("") for _ in range(height - len(lines)))]
        return (
            IdeSidebar.ALT_SCREEN
            + IdeSidebar.NO_WRAP
            + IdeSidebar.HOME
            + IdeSidebar.CLEAR_SCREEN
            + IdeSidebar.HOME
            + "\n".join(lines)
            + IdeSidebar.CLEAR_BELOW
            + IdeSidebar.HOME
        )

    @staticmethod
    def _pin_footer(lines: list[str], height: int, footer_rows: int) -> list[str]:
        """Keep footer controls at the bottom when the session list is shorter than pane."""
        if footer_rows <= 0 or len(lines) >= height:
            return lines
        split = max(0, len(lines) - footer_rows)
        pad = max(0, height - len(lines))
        if IdeSidebar._cursor_rc is not None and IdeSidebar._cursor_rc[0] > split:
            row, col = IdeSidebar._cursor_rc
            IdeSidebar._cursor_rc = (row + pad, col)
        return [*lines[:split], *(IdeSidebar._row("") for _ in range(pad)), *lines[split:]]

    @staticmethod
    def _footer_create_col(width: int, sidebar_settings: dict | None = None) -> int:
        """0-based column where the footer create hitbox starts.

        The footer `+` is drawn inside the same right status track as dots/triangles.
        Click math must reserve that whole track, not just the glyph width, or a click on
        the visible plus can be interpreted as `show archive`.
        """
        settings = sidebar_settings or _DEFAULT_SIDEBAR
        icons = settings.get("icons") or {}
        controls = icons.get("controls") or {}
        status_icons = icons.get("status") or {}
        create_width = SidebarGrid.cell_width(controls.get("create", IdeSidebar.PLUS))
        status_width = max(
            [2, create_width, *(SidebarGrid.cell_width(str(v)) for v in status_icons.values())]
        )
        return max(0, width - status_width)

    @staticmethod
    def _pane_visibility() -> tuple[bool, bool]:
        """Return (visible_window, focused_sidebar_pane) for this sidebar pane.

        `#{pane_active}` is true for the selected pane in every tmux window, including
        hidden windows. A hidden sidebar must not treat that as focus or it will keep
        polling/redrawing while the user is resizing a different visible window.
        """
        pane = os.environ.get("TMUX_PANE")
        if not pane:
            return False, False
        try:
            r = subprocess.run(
                [
                    "tmux",
                    "display-message",
                    "-p",
                    "-t",
                    pane,
                    "#{window_active}\t#{pane_active}",
                ],
                capture_output=True,
                text=True,
                timeout=0.25,
            )
        except (OSError, subprocess.SubprocessError):
            return False, False
        window_active, pane_active = (r.stdout.strip().split("\t") + ["", ""])[:2]
        visible = window_active == "1"
        return visible, visible and pane_active == "1"

    @staticmethod
    def _pane_active() -> bool:
        """Authoritative tmux focus state for this sidebar pane.

        Terminal focus events are lossy around window switches: the newly visible
        window's sidebar can keep an old local browse cursor even though tmux has
        already focused the chat pane. Polling the pane state before each draw keeps
        the visual selection tied to the real active pane, not stale process memory.
        """
        return IdeSidebar._pane_visibility()[1]

    @staticmethod
    def _key(data: bytes) -> str | None:
        """Control keys only — anything else is filter text (so no j/k binding)."""
        if data == b"\x1b[I":
            return "focus_in"
        if data == b"\x1b[O":
            return "focus_out"
        if data in (b"\x1b[A", b"\x1bOA"):
            return "up"
        if data in (b"\x1b[B", b"\x1bOB"):
            return "down"
        if data in (b"\x1b[C", b"\x1bOC"):
            return "right"
        if data in (b"\x1b[D", b"\x1bOD"):
            return "left"
        if data in (b"\r", b"\n"):
            return "enter"
        if data in (b"\x7f", b"\b"):
            return "backspace"
        if data == b"\x15":          # Ctrl-U — kill the line, as in any shell
            return "clear"
        if data == b"\x1b":
            return "escape"
        return None

    @staticmethod
    def _cli(skill_dir: Path, args: list[str]) -> bool:
        return SidebarCommandRunner(skill_dir, IdeSidebar._repo_hint).cli(args)

    @staticmethod
    def _switch(session_id: str, skill_dir: Path | None = None) -> bool:
        """Switch to an IDE session's window and focus its agent/chat pane.
        Running inside `tmux -L ide`, $TMUX routes these to the ide server.

        The sidebar lists RECORDS, but this can only select a WINDOW — and a record
        whose window doesn't exist used to make the click a silent no-op, because the
        exit code was discarded. So a miss is now escalated to `repair`, which builds
        the window and selects it. Costs nothing in the common case (the window exists,
        `select-window` succeeds, no runtime boot).
        """
        return SidebarCommandRunner(skill_dir or Path("."), IdeSidebar._repo_hint).switch(
            session_id
        )

    @staticmethod
    def _current_session_id(this_session_id: str) -> str:
        """The current row is process-local: every IDE window owns its sidebar."""
        return this_session_id

    @staticmethod
    def _focus_agent(session_id: str) -> None:
        """Right arrow — hand focus back to THIS window's agent/chat pane.

        Deliberately NOT a switch: browsing the list with the arrows moves a cursor, and
        Right leaves that cursor exactly where it is without selecting it. So Right is the
        "never mind, back to work" exit — the counterpart to Enter, which commits the
        browse. The unfocus at the loop top then restores the canonical view, so the
        abandoned cursor never persists.

        Targets the agent pane by INDEX (`.1`) rather than geometrically (`select-pane -R`,
        what Alt+Right does): from the sidebar both land on the chat pane, but the index is
        stable no matter how the columns are laid out or which pane the user last touched.

        Unzooms first, mirroring the `c` binding: on a narrow window `l` zooms the sidebar
        full-screen, and selecting another pane while zoomed leaves the zoom on a pane you
        can no longer see.
        """
        SidebarCommandRunner(Path("."), IdeSidebar._repo_hint).focus_agent(session_id)

    @staticmethod
    def _reconcile_cursor(
        session_ids: list[str],
        cursor: int,
        *,
        focused: bool,
        free: bool,
        archive_mode: bool,
        current_session_id: str,
        cursor_session_id: str,
    ) -> tuple[int, str]:
        state = SidebarCursorState(cursor, cursor_session_id, focused).reconcile(
            session_ids,
            free=free,
            archive_mode=archive_mode,
            current_session_id=current_session_id,
        )
        return state.cursor, state.session_id

    @staticmethod
    def _after_activation(session_ids: list[str], cursor: int) -> tuple[bool, str]:
        """A successful activation moves focus to chat; sidebar browse selection ends."""
        state = SidebarCursorState(cursor, "", True).activate_chat(session_ids)
        return state.focused, state.session_id

    @staticmethod
    def _click_index(
        m: re.Match[bytes],
        entry_rows: int = ENTRY_ROWS,
        *,
        filter_row: int | None = None,
        archive_row: int | None = None,
        create_col: int | None = None,
        archive_mode: bool = False,
    ) -> int | None:
        """What one SGR mouse report hit: a session index, footer action, or None.

        `entry_rows` MUST be the value the current draw used (`_entry_rows`), or clicks
        map to the wrong session on a pane too short for the full 3-row layout.

        None unless it's a left-click or right-click. The active list has no body
        header; archive mode reserves its banner rows.
        A right-click on a session row returns an encoded options hit for that index.
        """
        button, kind = int(m.group(1)), m.group(4)
        if button not in {0, 2} or kind != b"M":   # press only (ignore wheel/drag/release)
            return None
        row = int(m.group(3)) - 1                              # 1-based row → 0-based
        col = int(m.group(2)) - 1                              # 1-based col → 0-based
        if button == 2:
            index = IdeLayout.session_at_row(row, entry_rows, archive_mode=archive_mode)
            return (
                IdeSidebar.OPTIONS_HIT_BASE - index
                if index is not None
                else None
            )
        if filter_row is not None and row == filter_row:
            return IdeSidebar.FILTER_HIT
        if archive_row is not None and row == archive_row:
            if create_col is not None and col >= create_col:
                return IdeSidebar.CREATE_FOOTER_HIT
            return IdeSidebar.ARCHIVE_HIT
        # Delegated to the geometry owner, which also computes the row the renderer
        # DRAWS each session on. Same arithmetic, both directions, one place — so the
        # wrong-session bug cannot come back by the two drifting apart.
        return IdeLayout.session_at_row(row, entry_rows, archive_mode=archive_mode)

    @staticmethod
    def _drain(
        buf: bytes,
        entry_rows: int = ENTRY_ROWS,
        *,
        filter_row: int | None = None,
        archive_row: int | None = None,
        create_col: int | None = None,
        archive_mode: bool = False,
    ) -> tuple[int | None, int, bytes, bytes]:
        """Split an input buffer into (last left-click, net wheel delta, key bytes, tail).

        One read can coalesce several reports (a wheel or drag landing just before a
        click), so EVERY complete one is consumed — a lone `search` would stop at the
        first and drop the click behind it. Mouse bytes are stripped out rather than
        swallowing the buffer, so keys sharing the read still reach `_key`.

        Wheel reports are ACCUMULATED (a fast flick arrives as several in one read) rather
        than discarded, so the sidebar scrolls instead of tmux hijacking it into copy-mode.
        """
        click, wheel, keys, end = None, 0, bytearray(), 0
        for m in IdeSidebar.MOUSE_RE.finditer(buf):
            keys += buf[end:m.start()]
            end = m.end()
            idx = IdeSidebar._click_index(
                m,
                entry_rows,
                filter_row=filter_row,
                archive_row=archive_row,
                create_col=create_col,
                archive_mode=archive_mode,
            )
            if idx is not None:
                click = idx
            else:
                wheel += IdeSidebar._wheel_delta(m)
        rest = buf[end:]
        partial = IdeSidebar.MOUSE_PARTIAL_RE.search(rest)
        if not partial or len(rest) - partial.start() > IdeSidebar.MOUSE_PARTIAL_MAX:
            return click, wheel, bytes(keys) + rest, b""
        keys += rest[: partial.start()]
        return click, wheel, bytes(keys), rest[partial.start():]

    @staticmethod
    def _printable(data: bytes) -> str:
        """Filter/name text only. Accepts just the characters a session name can hold,
        which also keeps stray report bytes (`;`, `M`) out of the query if one ever
        escapes the mouse parser."""
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return ""
        return text if text and all(ch in IdeSidebar.NAME_CHARS for ch in text.lower()) else ""

    @staticmethod
    def _launch_new_modal(skill_dir: Path, repo: str) -> None:
        """Open the guided new-session modal (name → type → create + switch) in a centered
        popup — the `+` action. A create always walks the modal now, instead of the old
        inline name+Tab prompt. Non-blocking: the popup runs in the tmux server, so this
        returns at once and the sidebar keeps repainting underneath until the modal creates
        the session and switches focus to it."""
        command = PythonCommand.module_command(
            "newmodal",
            [
                "--state-home",
                str(skill_dir),
                "--workspace-key",
                repo,
                "--tmux-socket",
                os.environ.get("HIVE_IDE_TMUX_SOCKET", "hive-ide"),
            ],
            python=sys.executable,
        )
        # timeout=None: a popup lives as long as the person keeps it open.
        TmuxCommand.fire(
            ["display-popup", "-E", "-w", "52%", "-h", "42%", command], timeout=None
        )

    @staticmethod
    def _options_index(value: int) -> int | None:
        if value <= IdeSidebar.OPTIONS_HIT_BASE:
            return IdeSidebar.OPTIONS_HIT_BASE - value
        return None

    @staticmethod
    def _launch_options_modal(skill_dir: Path, repo: str, session_id: str) -> None:
        # Imported here, not at module scope: `popup` reaches the modals, and
        # the modals reach back to this module's rendering helpers.
        from .popup import resolve_size as resolve_popup_size

        command = PythonCommand.module_command(
            "optionsmodal",
            [
                "--state-home",
                str(skill_dir),
                "--workspace-key",
                repo,
                "--session-id",
                session_id,
                "--tmux-socket",
                os.environ.get("HIVE_IDE_TMUX_SOCKET", "hive-ide"),
            ],
            python=sys.executable,
        )
        # Sized the way the keybinding path sizes it, rather than by a flat
        # percentage. 58% of a 30-row client is 17 rows for a menu that wants
        # more than 20, and the modal's fit drops the MIDDLE of the list - so
        # the Maintenance group, which is where a flagged session's `read error`
        # row lives, went off a screen the whole menu would have fitted on. This
        # right-click is the entry point that row exists for.
        #
        # Still `display-popup` here, not `run-shell -b` as the key binding
        # uses: this call blocks the sidebar's loop for as long as the popup is
        # open, and that is the behaviour the click path already had.
        width, height = resolve_popup_size(
            "options",
            SimpleNamespace(
                state_home=str(skill_dir),
                workspace_key=repo,
                session_id=session_id,
            ),
            os.environ.get("HIVE_IDE_TMUX_SOCKET", ""),
        )
        # timeout=None: a popup lives as long as the person keeps it open.
        TmuxCommand.fire(
            ["display-popup", "-E", "-w", width, "-h", height, command], timeout=None
        )

    @staticmethod
    def _resume(skill_dir: Path, session_id: str) -> bool:
        """Resume an archived session (the archive view's Enter). Shells out to `ide
        resume`, which restores it to active, re-homes to the repo root, and rebuilds its
        window; then focus its agent pane so you can type. Returns True on success."""
        return SidebarCommandRunner(skill_dir, IdeSidebar._repo_hint).resume(session_id)

    _repo_hint: str = ""

    @staticmethod
    def _repo_of(skill_dir: Path) -> str:
        """The repo this sidebar renders — captured from argv at startup (the sidebar is
        launched per repo), so no git call on the input path."""
        return IdeSidebar._repo_hint

    @staticmethod
    def _filter(sessions: list[dict], query: str) -> list[dict]:
        if not query:
            return sessions
        q = query.lower()
        return [s for s in sessions if q in (s.get("name") or "").lower()]

    @staticmethod
    def render_lines(skill_dir: Path, sessions: list[dict], repo: str, this_session_id: str,
                     cursor: int, width: int, query: str = "", focused: bool = True,
                     on_plus: bool = False,
                     on_filter: bool = False, on_archive: bool = False,
                     archive_mode: bool = False,
                     entry_rows: int = ENTRY_ROWS,
                     sidebar: dict | None = None,
                     providers: SidebarProviderRegistry | None = None,
                     tmux_alerts: dict[str, str] | None = None) -> list[str]:
        row = IdeSidebar._row
        # Where the terminal cursor should PARK after this draw: the filter/name input row,
        # so the block sits where you'd type instead of at the end of the last line drawn.
        # `main()` reads this and emits a cursor-position escape. Reset every call.
        IdeSidebar._cursor_rc = None
        settings = sidebar or _DEFAULT_SIDEBAR
        provider_registry = providers or _DEFAULT_PROVIDERS
        icons = settings.get("icons") or {}
        driver_icons = icons.get("drivers") or {}
        status_icons = icons.get("status") or {}
        provider_icons = icons.get("providers") or {}
        controls = icons.get("controls") or {}
        state_provider = settings.get("state")
        slot_providers = settings.get("slots") or []

        def track_width(values: dict, fallback: int = 1) -> int:
            return max(
                [fallback, *(SidebarGrid.cell_width(value) for value in values.values())]
            )

        state_width = track_width(provider_icons.get(state_provider, {}), 1)
        driver_width = track_width(driver_icons, 1)
        leading_width = max(state_width, driver_width)
        slot_widths = tuple(
            track_width(provider_icons.get(provider_id, {}), 1)
            for provider_id in slot_providers
        )
        status_width = max(track_width(status_icons, 1), 2)
        grid = SidebarGrid(
            width=max(1, width),
            entry_rows=entry_rows,
            leading_cells=leading_width,
            status_cells=status_width,
            slot_cells=slot_widths,
        )
        if archive_mode:
            # Archive VIEW header: no `+`, an unmistakable "you're browsing the archive"
            # banner. ESC leaves it (footer hint).
            workspace_label = Path(repo).name or repo
            banner = grid.fit(f"{workspace_label} · archived", width)
            lines = [row(f"{IdeSidebar.ARCHIVE_HEADER}{banner}{IdeSidebar.RESET}"), row("")]
        else:
            # The workspace name now lives in the tmux pane title; the active list starts
            # immediately at the first row.
            lines = []
        if not sessions:
            msg = ("(no match)" if query else
                   "(no archived sessions)" if archive_mode else "(no ide sessions)")
            lines.append(row(f"{IdeSidebar.DIM}{IdeSidebar._fit(msg, width)}{IdeSidebar.RESET}"))
        for i, s in enumerate(sessions):
            raw = s.get("name") or "?"
            # In the archive view nothing is "current" (these are dormant), and the cursor
            # is always free to select; in the active view the header/footer spots suppress
            # the row highlight so two things aren't lit at once.
            current = s.get("id") == this_session_id and not archive_mode
            selected = focused and i == cursor and (
                archive_mode or not (on_plus or on_filter or on_archive))
            agent = (
                (s.get("driver") or {}).get("id")
                or (s.get("agents") or {}).get("active")
                or "claude"
            )
            icon = driver_icons.get(agent, driver_icons.get("default", "•"))
            namew = grid.name_width
            base = IdeSidebar.ACTIVE if current else IdeSidebar.INACTIVE
            text = grid.fit(raw, namew)
            pad = " " * max(0, namew - grid.cell_width(text))
            # `current`, NOT `selected`: the dot clears when you ACTIVATE the session
            # (switch to its window), not when the browse cursor merely passes over it.
            glyph, gcolor = IdeSidebar._status_dot(
                skill_dir, s, current, settings
            )
            rel = IdeSidebar._rel_time(s.get("last_active")) or ""
            state = IdeSidebar._provider_mark(
                skill_dir, s, state_provider, settings, provider_registry
            )
            slot_marks = [
                IdeSidebar._provider_mark(
                    skill_dir, s, provider_id, settings, provider_registry
                )
                for provider_id in slot_providers
            ]
            subagent_mark = IdeSidebar._provider_mark(
                skill_dir, s, "subagents", settings, provider_registry
            )
            alert_mark = (tmux_alerts or {}).get(s.get("id") or "", "")
            right_mark = subagent_mark or alert_mark
            # At one-row density the metadata row is gone. Preserve transient state by
            # borrowing the leading driver track until the activity clears.
            leading_mark = state if entry_rows == 1 and state else icon
            driver_mark = grid.pad(leading_mark, grid.leading_cells)
            # `entry_rows` (from `_entry_rows`) decides how much of each entry is drawn:
            # 3 = name + sub-line + spacer, 2 = drop the spacer, 1 = name only. The click
            # math divides by the SAME number, so the two can never disagree.
            show_sub = entry_rows >= 2
            show_gap = entry_rows >= IdeSidebar.ENTRY_ROWS
            inline_right = right_mark if not show_sub else ""
            inline_right_width = grid.cell_width(inline_right)

            def append_inline_subagent(content: str) -> str:
                if not inline_right:
                    return content
                spacer = " " * max(
                    1,
                    width - grid.cell_width(IdeSidebar._strip_ansi(content)) - inline_right_width,
                )
                return f"{content}{spacer}{inline_right}"

            if selected:
                # Full 2-line box: icon + name + time. The real bg colour means the
                # erase-to-EOL paints BOTH rows out to the pane edge (see _row).
                sel = IdeSidebar.SEL_CUR if current else IdeSidebar.SEL_ALT
                dot_text = grid.pad(glyph, grid.status_cells)
                lines.append(
                    row(
                        append_inline_subagent(
                            f"{driver_mark} {text}{pad} {dot_text}"
                        ),
                        True,
                        sel,
                    )
                )
                if show_sub:
                    lines.append(
                        row(
                            grid.metadata_row(
                                state=state,
                                slots=slot_marks,
                                age=rel,
                                right_status=right_mark,
                            ),
                            True,
                            sel,
                        )
                    )
            elif current:
                # The window you're IN but not browsing: fill both rows with the subtle
                # CUR_BG. Inside the fill, KEEP_BG (not RESET) ends each colour so the
                # background survives to the pane edge.
                keep = IdeSidebar.KEEP_BG
                dot_text = grid.pad(glyph, grid.status_cells)
                dot = f"{gcolor}{dot_text}{keep}" if glyph else dot_text
                lines.append(
                    row(
                        append_inline_subagent(
                            f"{driver_mark} {IdeSidebar.CUR_FG}{text}{keep}{pad} {dot}"
                        ),
                        True,
                        IdeSidebar.CUR_BG,
                    )
                )
                if show_sub:
                    lines.append(
                        row(
                            grid.metadata_row(
                                state=state,
                                slots=slot_marks,
                                age=rel,
                                age_style=IdeSidebar.DIM,
                                reset=keep,
                                right_status=right_mark,
                            ),
                            True,
                            IdeSidebar.CUR_BG,
                        )
                    )
            else:
                dot_text = grid.pad(glyph, grid.status_cells)
                dot = f"{gcolor}{dot_text}{IdeSidebar.RESET}" if glyph else dot_text
                lines.append(
                    row(
                        append_inline_subagent(
                            f"{driver_mark}{IdeSidebar.RESET} {base}{text}{IdeSidebar.RESET}{pad} {dot}"
                        )
                    )
                )
                if show_sub:
                    lines.append(
                        row(
                            grid.metadata_row(
                                state=state,
                                slots=slot_marks,
                                age=rel,
                                age_style=IdeSidebar.DIM,
                                reset=IdeSidebar.RESET,
                                right_status=right_mark,
                            )
                        )
                    )
            if show_gap:
                lines.append(row(""))
        # The per-entry trailing blank is the ONE gap. Below it goes the cursor's own
        # line: the query if you've typed (cursor lands right after your text), else
        # an empty line for the cursor to park on — otherwise it sits *on* the gap and
        # reads as no gap at all. A bare prompt char is never drawn (reads as a glitch).
        if not sessions:
            lines.append(row(""))   # no per-entry blank to lean on
        if archive_mode:
            # Archive view footer: the filter input, then an ESC-to-return hint.
            fg = IdeSidebar.SEL_ALT if (on_filter and focused) else IdeSidebar.DIM
            filter_row = len(lines)
            lines.append(row(f"{fg}{IdeSidebar._fit('filter: ' + query if query else 'filter…', width)}"
                             f"{IdeSidebar.RESET}"))
            lines.append(row(f"{IdeSidebar.DIM}{IdeSidebar._fit('esc ← back · enter = resume', width)}"
                             f"{IdeSidebar.RESET}"))
            IdeSidebar._cursor_rc = (filter_row + 1, (len('filter: ') + len(query) + 1) if query else 1)
        else:
            # Active view footer: filter, then action row, then one blank safety row.
            # Some terminal/tmux status combinations visually steal the last content row;
            # leaving it blank keeps both controls visible and preserves the expected
            # order: filter ABOVE `show archive`.
            fsel = (on_filter and focused)
            ftext = (query or "filter…")
            asel = (on_archive and focused)
            archive_icon = controls.get("archive", "▾")
            create_icon = controls.get("create", IdeSidebar.PLUS)
            label_text = f"{archive_icon} show archive"
            create_width = grid.cell_width(create_icon)
            create_track = max(grid.status_cells, create_width)
            label = grid.fit(label_text, max(1, width - create_track - 1))
            gap = " " * max(1, width - grid.cell_width(label) - create_track)
            create = (
                f"{IdeSidebar.SEL_CUR}{grid.pad(create_icon, create_track)}{IdeSidebar.RESET}"
                if on_plus and focused
                else f"{IdeSidebar.PLUS_COLOR}{grid.pad(create_icon, create_track)}{IdeSidebar.RESET}"
            )
            filter_row = len(lines)
            if fsel:
                lines.append(row(f"{IdeSidebar._fit(ftext, width)}", True, IdeSidebar.SEL_ALT))
            else:
                lines.append(row(f"{IdeSidebar.ACTIVE if query else IdeSidebar.DIM}"
                                 f"{IdeSidebar._fit(ftext, width)}{IdeSidebar.RESET}"))
            if asel:
                lines.append(row(f"{IdeSidebar.SEL_ALT}{label}{gap}{IdeSidebar.RESET}{create}"))
            else:
                lines.append(row(f"{IdeSidebar.DIM}{label}{IdeSidebar.RESET}{gap}{create}"))
            lines.append(row(""))
            # Park the cursor in the filter field (after any typed query), NOT at the end of
            # the `show archive` line — so the block sits where you'd type (Phase 15 bug).
            IdeSidebar._cursor_rc = (filter_row + 1, (len(query) + 1) if query else 1)
        return lines

    @staticmethod
    def _checkout_targets(
        settings: dict, rows: list[dict], entry_rows: int = ENTRY_ROWS
    ) -> list[str]:
        """The checkouts worth probing for THIS frame, or nothing at all.

        Nothing when the configuration draws no checkout decoration: removing the
        slot used to remove its probes with it, and a thread forking `git` for a
        column nobody renders is worse than the cost it replaced. Otherwise the
        rows the frame DRAWS — a nine-row viewport in a forty-session workspace
        must not queue thirty-one probes for rows nobody can see, which is also
        what the provider used to probe, since `render_lines` is handed the
        viewport rather than the full list.

        DENSITY counts too. Slots live on the metadata row, which `render_lines`
        drops at one-row density (`show_sub = entry_rows >= 2`) — so a pane short
        enough to lose that row draws no checkout icon, and probing for it is pure
        waste. The `state` track survives at every density, so a checkout
        configured THERE is still worth probing.
        """
        as_state = settings.get("state") == "checkout"
        as_slot = "checkout" in (settings.get("slots") or [])
        if not as_state and not (as_slot and entry_rows >= 2):
            return []
        return [
            str(directory)
            for directory in (row.get("working_dir") or row.get("cwd") for row in rows)
            if directory
        ]

    @staticmethod
    def _reload_watch() -> dict:
        """Package identity plus module mtimes: the render loop exits to reload when it changes."""
        module_dir = Path(__file__).resolve().parent
        watched = (
            module_dir / name
            for name in (
                "sidebar.py",
                "sidebar_grid.py",
                "sidebar_plugins.py",
                "state_compat.py",
                "git_status.py",
                "checkout_cache.py",
                "config.py",
            )
        )
        return {
            "protocol_version": PROTOCOL_VERSION,
            "package_version": __version__,
            "expected_version": os.environ.get("HIVE_IDE_VERSION"),
            "source": os.environ.get("HIVE_IDE_SOURCE"),
            "modules": {
                str(path): path.stat().st_mtime_ns
                for path in watched
                if path.exists()
            },
        }

    @staticmethod
    def _version_error() -> str | None:
        protocol = os.environ.get("HIVE_IDE_PROTOCOL_VERSION")
        if protocol and protocol != str(PROTOCOL_VERSION):
            return f"protocol {protocol} is incompatible with {PROTOCOL_VERSION}"
        return None

    @classmethod
    def canonical_frame(
        cls, skill_dir: Path, repo: str, this_session_id: str, width: int, height: int
    ) -> str:
        """The frame an UNFOCUSED sidebar paints, rendered without a sidebar process.

        A sidebar that is not being browsed always shows the canonical view — no
        filter, no archive browsing, cursor on the session whose window it belongs to.
        That is exactly what the interactive loop resets to at the top of every tick
        when `focused` is false, so the frame is reproducible from the store alone.
        The window-switch painter uses it to put the right frame on screen without
        starting, or restarting, anything inside the pane.
        """
        cls._repo_hint = repo
        snapshot = StateIO.read_config_snapshot(skill_dir, repo) or {}
        sidebar_settings = snapshot.get("sidebar") or _DEFAULT_SIDEBAR
        providers = SidebarProviderRegistry.from_snapshot(
            sidebar_settings.get("providers") or _DEFAULT_SIDEBAR["providers"]
        )
        sessions = cls._filter(StateIO.list_sessions(skill_dir, repo), "")
        session_ids = [s.get("id") or "" for s in sessions]
        active_session_id = cls._current_session_id(this_session_id)
        cursor, _ = cls._reconcile_cursor(
            session_ids,
            -1,
            focused=False,
            free=False,
            archive_mode=False,
            current_session_id=active_session_id,
            cursor_session_id="",
        )
        entry_rows = cls._entry_rows(len(sessions), height, False)
        visible_sessions, visible_cursor, _ = cls._viewport(
            sessions, cursor, height, entry_rows, False
        )
        lines = cls.render_lines(
            skill_dir,
            visible_sessions,
            repo,
            active_session_id,
            visible_cursor,
            width,
            "",
            False,
            False,
            False,
            False,
            False,
            entry_rows,
            sidebar_settings,
            providers,
            cls._tmux_alerts(),
        )
        lines = cls._pin_footer(lines, height, cls.FOOTER_ROWS)[:height]
        return cls._paint(lines, height)

    @classmethod
    def paint_fd(cls, skill_dir: Path, repo: str, session_id: str, fd: int) -> bool:
        """Paint one session's canonical frame onto an ALREADY-OPEN pane tty.

        The caller opens the descriptor so it can re-verify, while holding it, that the
        tty still belongs to the pane it meant — see `IdeWake.wake`. Reopening after a
        check would just move the race.

        One `_paint` is one complete frame (home, clear screen, rows) in a single write.
        On Linux the tty layer serialises a whole write against other writers, so the
        pane's own sidebar starting a moment later repaints the same bytes rather than
        landing inside this frame; the last complete frame wins, which is correct here
        because every frame is rendered from the same store.

        The descriptor is expected to be non-blocking: a pty whose reader has stopped
        consuming would otherwise block this call indefinitely, and this runs inside a
        tmux hook on every window switch. A write that cannot complete is reported as a
        failure and left for the pane's own next repaint — never retried in a loop, and
        never reported as a paint that did not happen.
        """
        try:
            size = os.get_terminal_size(fd)
            width, height = max(8, size.columns), max(4, size.lines)
        except OSError:
            # Same fallback as `_width`/`_height`: a pane we cannot measure still gets
            # a readable frame rather than no frame at all.
            width, height = 24, 24
        payload = cls.canonical_frame(skill_dir, repo, session_id, width, height).encode()
        try:
            written = os.write(fd, payload)
        except BlockingIOError:
            return False
        # A short write leaves a half-drawn frame. Say so: the caller is fail-open and
        # logs nothing, so returning True here would be indistinguishable from success.
        return written == len(payload)

    @classmethod
    def paint_tty(cls, skill_dir: Path, repo: str, session_id: str, tty: str) -> bool:
        """Open a pane's tty and paint it. Convenience for callers with nothing to
        re-verify; `IdeWake` opens its own descriptor so it can."""
        fd = os.open(tty, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            return cls.paint_fd(skill_dir, repo, session_id, fd)
        finally:
            os.close(fd)

    @staticmethod
    def main(argv: list[str] | None = None) -> int:
        args = argv if argv is not None else sys.argv[1:]
        if "--state-home" in args:
            parser = argparse.ArgumentParser(prog="python -m hive_ide.sidebar")
            parser.add_argument("--state-home", required=True)
            parser.add_argument("--workspace-key", required=True)
            parser.add_argument("--session-id", required=True)
            parser.add_argument("--tmux-socket", required=True)
            parsed = parser.parse_args(args)
            skill_dir, repo = Path(parsed.state_home), parsed.workspace_key
            found = StateIO.find_by_id(skill_dir, repo, parsed.session_id)
            if found is None:
                sys.stderr.write(f"hive-ide sidebar: no session {parsed.session_id}\n")
                return 1
            this_session_id = parsed.session_id
            os.environ["HIVE_IDE_TMUX_SOCKET"] = parsed.tmux_socket
        else:
            if len(args) < 3:
                sys.stderr.write("usage: ide_sidebar.py <state_home> <workspace> <window>\n")
                return 2
            skill_dir, repo, display_name = Path(args[0]), args[1], args[2]
            found = StateIO.find_by_identity(skill_dir, repo, display_name)
            if found is None or not found[2].get("id"):
                sys.stderr.write(f"hive-ide sidebar: no session {display_name}\n")
                return 1
            this_session_id = found[2]["id"]
        if mismatch := IdeSidebar._version_error():
            sys.stderr.write(f"hive-ide sidebar: {mismatch}\n")
            return 1
        IdeSidebar._repo_hint = repo
        snapshot = StateIO.read_config_snapshot(skill_dir, repo) or {}
        sidebar_settings = snapshot.get("sidebar") or _DEFAULT_SIDEBAR
        provider_registry = SidebarProviderRegistry.from_snapshot(
            sidebar_settings.get("providers") or _DEFAULT_SIDEBAR["providers"]
        )
        reload_baseline = IdeSidebar._reload_watch()   # exit-and-reload when source changes
        fd = sys.stdin.fileno()
        interactive = bool(termios) and sys.stdin.isatty()
        saved = termios.tcgetattr(fd) if interactive else None
        visible, focused = IdeSidebar._pane_visibility()
        if not visible:
            return 0
        if interactive:
            tty.setcbreak(fd)     # unbuffered, no echo; Ctrl-C still raises KeyboardInterrupt
            sys.stdout.write(IdeSidebar.FOCUS_ON + IdeSidebar.MOUSE_ON)
        cursor, cursor_session_id, query, buf, on_plus = -1, "", "", b"", False
        # Downward focus chain below the list: the filter line, then a hidden "show
        # archive" affordance. `archive_mode` swaps the whole list for the repo's archive.
        on_filter = on_archive = archive_mode = False
        # The ONLY thing in this package that probes a checkout, and it runs in a
        # thread of its own: a paint that forks `git` costs a switch 116 ms three
        # times over, and a probe in this loop would delay a keystroke by the length
        # of a `git status` — the loop draws BEFORE it reads keys. Started here
        # because a hidden window has already returned above, stopped in `finally`
        # so going hidden or exiting to reload ends the probing with the frame.
        refresher = CheckoutRefresher(skill_dir, repo)
        try:
            # INSIDE the try, because the terminal is already in cbreak with mouse
            # reporting on: a `Thread.start()` that raises out here would leave the
            # pane unusable, having skipped the `finally` below. And a cache worker
            # that cannot start must not cost the user their sidebar — the frame
            # paints from whatever the file already holds.
            try:
                refresher.start()
            except RuntimeError:
                pass
            while True:
                # Running stale code? A ship/merge rewrote this module or `ide_state` since
                # we started — exit so the keep-alive wrapper restarts us on fresh code,
                # instead of forever rendering the old registry (the Phase-35 ghost). Cheap
                # (two stats) and checked before drawing, so no stale frame is painted.
                if IdeSidebar._reload_watch() != reload_baseline:
                    return 0
                visible, focused = IdeSidebar._pane_visibility()
                # Every window runs its OWN sidebar, so cursor/query are per-process. Left
                # alone they drift apart and arriving at a window shows a cursor parked
                # where you last left it — reading as an out-of-sync bug. So a sidebar that
                # isn't being browsed always shows the canonical view: no filter, cursor on
                # the session you're actually in. Only one window is current at a time, so
                # every sidebar then agrees without any shared state.
                if not focused:
                    # Leaving the pane abandons a half-typed filter, header focus, and any
                    # archive browsing — an unfocused sidebar always shows the canonical
                    # active view centred on the window you're in.
                    query, on_plus = "", False
                    on_filter = on_archive = archive_mode = False
                if not visible:
                    return 0
                if archive_mode:
                    sessions = IdeSidebar._filter(StateIO.list_archived(skill_dir, repo), query)
                else:
                    sessions = IdeSidebar._filter(StateIO.list_sessions(skill_dir, repo), query)
                names = [s.get("name") or "?" for s in sessions]
                session_ids = [s.get("id") or "" for s in sessions]
                # This sidebar belongs to exactly one IDE session window. That window's
                # session is the current row immediately; querying tmux for a global
                # active session makes per-window sidebars lag and briefly highlight the
                # previously selected session after every switch.
                active_session_id = IdeSidebar._current_session_id(this_session_id)
                # In archive mode / on a below-list spot, the cursor is the user's; don't
                # snap it back to this_window (which isn't in the archive list anyway).
                free = on_filter or on_archive or archive_mode
                cursor, cursor_session_id = IdeSidebar._reconcile_cursor(
                    session_ids,
                    cursor,
                    focused=focused,
                    free=free,
                    archive_mode=archive_mode,
                    current_session_id=active_session_id,
                    cursor_session_id=cursor_session_id,
                )
                width = IdeSidebar._width()
                height = IdeSidebar._height()
                # Density for THIS draw — and the divisor the click math must reuse, so a
                # short pane can't desync rendering from hit-testing.
                entry_rows = IdeSidebar._entry_rows(len(names), height, archive_mode)
                visible_sessions, visible_cursor, visible_start = IdeSidebar._viewport(
                    sessions, cursor, height, entry_rows, archive_mode
                )
                visible_session_ids = [s.get("id") or "" for s in visible_sessions]
                # The rows this frame DRAWS — after the viewport, not the whole
                # filtered list. A nine-row viewport in a forty-session workspace
                # must not queue thirty-one probes for rows nobody can see, which
                # is also what the provider used to probe: `render_lines` is given
                # the viewport, never the full list.
                refresher.note_directories(
                    IdeSidebar._checkout_targets(
                        sidebar_settings, visible_sessions, entry_rows
                    )
                )
                lines = IdeSidebar.render_lines(
                    skill_dir,
                    visible_sessions,
                    repo,
                    active_session_id,
                    visible_cursor,
                    width,
                    query,
                    focused,
                    on_plus,
                    on_filter,
                    on_archive,
                    archive_mode,
                    entry_rows,
                    sidebar_settings,
                    provider_registry,
                    IdeSidebar._tmux_alerts(),
                )
                footer_rows = (
                    IdeSidebar.FOOTER_ROWS_ARCHIVE
                    if archive_mode
                    else IdeSidebar.FOOTER_ROWS
                )
                lines = IdeSidebar._pin_footer(lines, height, footer_rows)[:height]
                # Each line carries its own erase-to-EOL (see _row), and the frame paint
                # clears the pane first so stale rows from prior layouts cannot survive.
                sys.stdout.write(IdeSidebar._paint(lines, height))
                # Park the terminal cursor on the input row (filter/name) when focused, so
                # the block sits where you'd type instead of at the end of the last line
                # drawn (Phase 15). `render_lines` set `_cursor_rc` for this draw.
                rc = IdeSidebar._cursor_rc
                if interactive and focused and rc is not None:
                    sys.stdout.write(f"\x1b[{rc[0]};{rc[1]}H")
                sys.stdout.flush()
                if not interactive:
                    time.sleep(IdeSidebar.TICK_SECONDS)
                    continue
                # A carried tail waits only an ESC-timeout: the rest of a split report
                # lands within microseconds, so a tail that outlives it was never a
                # mouse report — it's a real key (a lone ESC) and must still fire.
                mouse_tail = buf.startswith(IdeSidebar.MOUSE_HEAD)
                wait = (IdeSidebar.TICK_SECONDS if not buf or mouse_tail
                        else IdeSidebar.PARTIAL_SECONDS)
                ready, _, _ = select.select([fd], [], [], wait)
                if ready:
                    filter_row = None if archive_mode else max(0, len(lines) - 3)
                    archive_row = None if archive_mode else max(0, len(lines) - 2)
                    click, wheel, data, buf = IdeSidebar._drain(
                        buf + os.read(fd, 64),
                        entry_rows,
                        filter_row=filter_row,
                        archive_row=archive_row,
                        create_col=(
                            IdeSidebar._footer_create_col(width, sidebar_settings)
                            if archive_row is not None and not archive_mode
                            else None
                        ),
                        archive_mode=archive_mode,
                    )
                    if wheel:
                        # The sidebar OWNS the wheel: move the browse cursor. Handling it
                        # here (instead of letting it fall through to tmux) is what stops
                        # the pane dropping into copy-mode and eating the arrow keys.
                        focused = True
                        if names:
                            cursor = max(0, min(cursor + wheel, len(names) - 1))
                            cursor_session_id = session_ids[cursor]
                        continue
                elif buf and mouse_tail:
                    # An unfinished report is NOT keys — drop it. Flushing it would end the
                    # carry, so the rest of that report ("4;14;27M") would arrive headless,
                    # look printable, and land in the filter.
                    click, data, buf = None, b"", b""
                elif buf:
                    click, data, buf = None, buf, b""   # ambiguous ESC → a real key
                else:
                    continue
                if click is not None:
                    # A click IS proof tmux focused this pane — and the focus-in event
                    # that says so often rides in the same read, then gets dropped by the
                    # `continue` below. Without setting it here, the next loop top hits
                    # `if not focused:` and wipes the header focus a click just set.
                    focused = True
                    options_index = IdeSidebar._options_index(click)
                    if options_index is not None:
                        if (
                            not archive_mode
                            and 0 <= options_index < len(visible_session_ids)
                        ):
                            IdeSidebar._launch_options_modal(
                                skill_dir,
                                IdeSidebar._repo_of(skill_dir),
                                visible_session_ids[options_index],
                            )
                        continue
                    if archive_mode:
                        if 0 <= click < len(visible_session_ids) and IdeSidebar._resume(
                            skill_dir, visible_session_ids[click]
                        ):
                            archive_mode, query, cursor = False, "", 0   # resumed → back to active
                            cursor_session_id = ""
                    elif click in {IdeSidebar.PLUS_HIT, IdeSidebar.CREATE_FOOTER_HIT}:
                        # Same action as Enter/Space on the focused `+` and as <prefix>+:
                        # the guided modal. This branch used to open the OLD inline name
                        # prompt — the modal commit rewired the keyboard paths and the key
                        # binding but missed the click, so clicking `+` silently landed you
                        # in a superseded UI while every other route showed the modal.
                        on_plus, on_filter, on_archive, query, cursor = False, False, False, "", 0
                        IdeSidebar._launch_new_modal(skill_dir, IdeSidebar._repo_of(skill_dir))
                    elif click == IdeSidebar.ARCHIVE_HIT:
                        archive_mode, on_archive, on_filter, query, cursor = True, False, False, "", 0
                        cursor_session_id = ""
                    elif click == IdeSidebar.FILTER_HIT:
                        on_plus, on_filter, on_archive = False, True, False
                    elif 0 <= click < len(visible_session_ids):
                        cursor = visible_start + click
                        on_plus, on_filter, on_archive, query = False, False, False, ""
                        cursor_session_id = session_ids[cursor]
                        if IdeSidebar._switch(session_ids[cursor], skill_dir):
                            focused, cursor_session_id = IdeSidebar._after_activation(
                                session_ids, cursor
                            )
                    continue
                key = IdeSidebar._key(data)
                # Any key input means THIS pane is focused — tmux only routes input to the
                # ACTIVE pane. This is the fallback for terminals that never send focus-events
                # (mobile clients like Termius): without it `focused` stays False, the cursor
                # snaps back to the current window every render, and the ARROW KEYS look dead.
                if key != "focus_out":
                    focused = True
                if key == "focus_in":
                    focused = True
                elif key == "focus_out":
                    focused = False
                elif key == "up":
                    # Vertical chain (active mode): sessions · [filter] · [show archive].
                    # The footer `+` is a horizontal action on the archive row.
                    # In archive mode it's just the archived list.
                    if archive_mode:
                        cursor = max(0, cursor - 1)
                    elif on_plus:
                        on_plus, on_archive = False, True
                    elif on_archive:
                        on_archive, on_filter = False, True
                    elif on_filter:
                        on_filter = False
                        cursor = len(names) - 1 if names else 0
                    else:
                        cursor = max(0, cursor - 1)
                elif key == "down":
                    if archive_mode:
                        cursor = min(len(names) - 1, cursor + 1) if names else 0
                    elif on_plus:
                        on_plus, on_archive = False, True
                    elif on_filter:
                        on_filter, on_archive = False, True
                    elif on_archive:
                        pass
                    elif not names or cursor >= len(names) - 1:
                        on_filter, cursor = True, cursor   # off the last session → the filter line
                    else:
                        cursor += 1
                elif key == "right":
                    if on_archive:
                        on_archive, on_plus = False, True
                        continue
                    if on_plus:
                        on_plus, on_archive = False, True
                        continue
                    # Leave the browse cursor alone — Right is "back to chat", not a pick.
                    IdeSidebar._focus_agent(active_session_id)
                elif key == "left":
                    if on_plus:
                        on_plus, on_archive = False, True
                elif key == "backspace":
                    query, cursor = query[:-1], 0
                elif key in ("clear", "escape"):
                    # Esc is the universal back/cancel: archive view → active list; else
                    # clear the filter and any header/footer focus.
                    if archive_mode:
                        archive_mode, query, cursor = False, "", 0
                    else:
                        query, cursor, on_plus, on_filter, on_archive = "", 0, False, False, False
                elif key is None:
                    # Space ON the focused `+` presses it (a button's natural key); Space on
                    # `show archive` opens it. Any other printable is filter text — typing
                    # always drops you into the list (or the archive list) and filters it.
                    if on_plus and data == b" ":
                        IdeSidebar._launch_new_modal(skill_dir, IdeSidebar._repo_of(skill_dir))
                        on_plus, query = False, ""
                    elif on_archive and data == b" ":
                        archive_mode, on_archive, on_filter, query, cursor = True, False, False, "", 0
                    else:
                        text = IdeSidebar._printable(data)
                        if text:
                            query, cursor = query + text, 0
                            if not archive_mode:
                                on_plus = on_filter = on_archive = False
                elif key == "enter":
                    if archive_mode:
                        if session_ids and IdeSidebar._resume(
                            skill_dir, session_ids[cursor]
                        ):
                            archive_mode, query, cursor = False, "", 0
                    elif on_plus:
                        # press the `+` → the guided new-session modal
                        IdeSidebar._launch_new_modal(skill_dir, IdeSidebar._repo_of(skill_dir))
                        on_plus, query = False, ""
                    elif on_archive:
                        archive_mode, on_archive, query, cursor = True, False, "", 0   # open the archive
                    elif on_filter:
                        pass   # the filter line: typing filters; Enter does nothing here
                    elif session_ids:
                        if IdeSidebar._switch(session_ids[cursor], skill_dir):
                            focused, cursor_session_id = IdeSidebar._after_activation(
                                session_ids, cursor
                            )
                if 0 <= cursor < len(session_ids):
                    cursor_session_id = session_ids[cursor]
                else:
                    cursor_session_id = ""
        except KeyboardInterrupt:
            return 0
        finally:
            refresher.stop()
            if interactive:
                # HOME: the frame left behind outlives this process, so leave it in the
                # resize-safe state `_paint` describes even if the last paint parked the
                # cursor on the (focused) input row.
                sys.stdout.write(IdeSidebar.MOUSE_OFF + IdeSidebar.FOCUS_OFF + IdeSidebar.HOME)
                sys.stdout.flush()
                if saved is not None:
                    termios.tcsetattr(fd, termios.TCSADRAIN, saved)


if __name__ == "__main__":
    raise SystemExit(IdeSidebar.main())
