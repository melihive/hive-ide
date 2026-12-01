#!/usr/bin/env python3
"""Measure a LIVE hive-ide frame: switch latency, key latency, and `git` cost.

The IDE runs from the INSTALLED package, so a harness measuring the worktree
answers about code the user is not running. Everything here drives the real tmux
frame on its real socket, runs the exact commands the real key bindings run, and
reads what the real panes draw.

    tools/framelab.py switch-latency --label=landed --interpreter=<dev python>
    tools/framelab.py key-latency --window=3
    tools/framelab.py cache-sample --seconds=60
    tools/framelab.py switch-git --module=wake
    tools/framelab.py tick-git
    tools/framelab.py hooks save | swap | restore | show

Why one file: these were six scripts in `temp/scripts/`, each with its own copy of
`tmux()`, the pane-role lookup, the settle poll and the socket/session/state-home
constants -- including a literal session id and workspace hash, so none of them
ran anywhere but one machine against one workspace. The scaffolding is the shared
part and the measurement is not, exactly as with `mutate.py` and its mutant sets.

### Two hazards these instruments exist to avoid

`python -m` puts the CURRENT DIRECTORY on `sys.path`. Running the *installed*
interpreter from the worktree therefore imports the WORKTREE's `hive_ide` and
measures the branch against itself. It cost two wrong answers in both directions
(a paint path reported as costing 0 `git`, and a `wake` that appeared to fork
none) before every subprocess was given `cwd=NEUTRAL` and `prove_interpreters()`
was made to refuse to report until each interpreter is shown to be the code its
column is labelled as.

The sidebar orders by each session's last agent ACTIVITY, not by which window has
focus. Arriving at a window does not reorder it, so a switch does not cost a
re-sort -- it costs the ARRIVING pane's own first paint. An early version of this
timed the wrong thing entirely.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / "logs"

def frame_icons(state_home: Path, workspace_key: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(row prefixes, checkout icons) as THIS frame draws them.

    Both were hardcoded to two driver glyphs and four checkout glyphs. Codex
    established that a Codex or Antigravity row then matched no prefix, so
    `own_row_has_icon` returned None for it -- and None means "no such row", so
    those arrivals silently contributed ZERO blank frames to the very census that
    exists to count them. The package's defaults plus this frame's own config
    overrides are the only honest source.
    """
    from hive_ide.config import DEFAULT_SIDEBAR
    from hive_ide.paths import workspace_hash
    from hive_ide.sidebar_plugins import CheckoutProvider

    icons = json.loads(json.dumps(DEFAULT_SIDEBAR["icons"]))
    try:
        configured = json.loads(
            (state_home / "workspaces" / workspace_hash(workspace_key) / "config.json")
            .read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError, TypeError):
        configured = {}
    for region, values in (configured.get("sidebar") or {}).get("icons", {}).items():
        if isinstance(values, dict):
            icons.setdefault(region, {})
            icons[region].update(values)

    prefixes = tuple(sorted({
        glyph for name, glyph in (icons.get("drivers") or {}).items()
        if name != "default" and glyph
    }))
    checkout = dict(CheckoutProvider.default_icons)
    checkout.update((icons.get("providers") or {}).get("checkout") or {})
    return prefixes, tuple(sorted({glyph for glyph in checkout.values() if glyph}))

#: `python -m` from the worktree would import the worktree. Every measured
#: subprocess runs from here instead.
NEUTRAL = "/"


# --------------------------------------------------------------------------
# the frame under measurement
# --------------------------------------------------------------------------


class Frame:
    """The one live frame this run measures, with nothing about it hardcoded.

    The socket name is built by the Hive skill wrapper, not by the package, so it
    cannot be imported. It is DISCOVERED from the running tmux servers instead and
    only then checked against the workspace hash -- a guess at the naming
    convention would be a silent wrong answer on any other machine, which is the
    class of bug the rest of this file is built to avoid.
    """

    PREFIX = "hive-ide-next-"

    def __init__(self, socket: str, path: Path | None, session: str,
                 state_home: Path, workspace_key: str):
        self.socket = socket
        #: The socket's absolute path. Every tmux call and every measured child is
        #: addressed through it, so the tool and the code it measures can never end
        #: up talking to two different servers of the same name.
        self.path = path
        self.session = session
        self.state_home = state_home
        self.workspace_key = workspace_key

    @classmethod
    def resolve(cls, args: argparse.Namespace) -> "Frame":
        sys.path.insert(0, str(ROOT))
        from hive_ide.paths import state_home, workspace_hash, workspace_key

        home = Path(args.state_home) if args.state_home else state_home()
        found = cls._live_sockets(home)
        paths = dict(found)
        sockets = [name for name, _ in found]
        key = workspace_key(args.workspace) if args.workspace else None
        expected = cls.PREFIX + workspace_hash(key)[:8] if key is not None else None

        if args.socket:
            socket = args.socket
        elif expected is not None:
            # A named workspace SELECTS its frame rather than merely validating
            # one; on this machine two hive-ide frames run at once.
            if expected not in sockets:
                raise SystemExit(
                    f"--workspace {args.workspace} is frame {expected}, which is not "
                    f"running ({', '.join(sockets) or 'no frame is'})"
                )
            socket = expected
        elif len(sockets) == 1:
            socket = sockets[0]
        elif not sockets:
            raise SystemExit(
                "no running hive-ide tmux server found -- open a frame first, "
                "or name its socket with --socket"
            )
        else:
            raise SystemExit(
                f"{len(sockets)} hive-ide servers are running ({', '.join(sockets)}); "
                "name one with --socket, or --workspace to pick by directory"
            )

        if expected is not None and expected != socket:
            raise SystemExit(
                f"--workspace {args.workspace} is frame {expected}, but --socket says "
                f"{socket}. One of the two is not the frame you meant; nothing was measured."
            )
        path = paths.get(socket)
        session = args.session or cls._only_session(socket, path)
        suffix = socket[len(cls.PREFIX):]
        if key is None:
            key = cls._workspace_of(home, suffix) or ""
        if not key:
            raise SystemExit(
                f"cannot tell which workspace {socket} belongs to -- name it with "
                "--workspace. Measuring with an empty workspace key would read the "
                "wrong cache and report about the wrong frame."
            )
        return cls(socket, path, session, home, key)

    @classmethod
    def _socket_dir(cls, state_home: Path | None = None) -> Path | None:
        """Where this machine's hive-ide sockets are.

        NOT `/tmp/tmux-<uid>`: the package deliberately moves them under the state
        home (`durable_socket_tmpdir`), because `/tmp` is age-cleaned and a frame
        untouched for ten days could lose its socket from under a running server.
        tmux then appends its own `tmux-<uid>` inside `TMUX_TMPDIR`, which is the
        level the sockets actually sit at.
        """
        uid = os.getuid()
        candidates = []
        if os.environ.get("TMUX_TMPDIR"):
            base = Path(os.environ["TMUX_TMPDIR"])
            candidates += [base / f"tmux-{uid}", base]
        # The package's default durable directory, which an ordinary shell with
        # TMUX_TMPDIR unset would otherwise never be looked in -- so the tool
        # reported "no frame" while one was running. Found by Codex.
        if state_home is not None:
            candidates += [state_home / "sockets" / f"tmux-{uid}", state_home / "sockets"]
        candidates.append(Path(f"/tmp/tmux-{uid}"))
        for directory in candidates:
            if directory.is_dir() and any(
                path.name.startswith(cls.PREFIX) for path in directory.iterdir()
            ):
                return directory
        return None

    @classmethod
    def _live_sockets(cls, state_home: Path | None = None) -> list[tuple[str, Path]]:
        """Only the sockets a server actually ANSWERS on.

        A socket file outlives its server -- that is what the orphan sweeper is
        for -- so the file existing is not evidence of a frame. Each candidate is
        asked, and a silent one is not offered as a frame to measure.
        """
        directory = cls._socket_dir(state_home)
        if directory is None:
            return []
        live = []
        for path in sorted(directory.iterdir()):
            if not (path.name.startswith(cls.PREFIX) and path.is_socket()):
                continue
            answered = subprocess.run(
                ["tmux", "-S", str(path), "list-sessions"],
                capture_output=True, text=True,
            )
            if answered.returncode == 0:
                # The PATH travels with the name. Probing with `-S <path>` and then
                # addressing with `-L <name>` can resolve two different servers when
                # TMUX_TMPDIR does not match the directory the socket was found in.
                live.append((path.name, path))
        return live

    @classmethod
    def _only_session(cls, socket: str, path: Path | None) -> str:
        raw = subprocess.run(
            ["tmux", *cls._address(socket, path), "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True,
        )
        names = [line.strip() for line in raw.stdout.splitlines() if line.strip()]
        if len(names) != 1:
            raise SystemExit(
                f"socket {socket} has {len(names)} sessions ({', '.join(names) or 'none'}); "
                "name one with --session"
            )
        return names[0]

    @staticmethod
    def _workspace_of(state_home: Path, suffix: str) -> str | None:
        """The workspace this socket belongs to, read from the frame's own state.

        Derived rather than assumed: the socket suffix is the first 8 characters
        of the workspace hash, and `config.json` in that workspace records the key
        it was hashed from. Reading it back means the key is never inferred from
        the suffix, which is one way round only.
        """
        for directory in sorted((state_home / "workspaces").glob(f"{suffix}*")):
            marker = directory / "config.json"
            if not marker.exists():
                continue
            try:
                return json.loads(marker.read_text(encoding="utf-8")).get("workspace_key")
            except (OSError, json.JSONDecodeError):
                return None
        return None

    @property
    def cache(self) -> Path:
        from hive_ide.paths import workspace_hash

        return (
            self.state_home / "workspaces" / workspace_hash(self.workspace_key)
            / "checkout-cache-v1.json"
        )

    # --- tmux ---------------------------------------------------------------

    @staticmethod
    def _address(socket: str, path: Path | None) -> list[str]:
        """`-S <path>` when the path is known, `-L <name>` only as a fallback."""
        return ["-S", str(path)] if path is not None else ["-L", socket]

    def tmux(self, args: list[str], check: bool = True) -> str:
        out = subprocess.run(
            ["tmux", *self._address(self.socket, self.path), *args],
            capture_output=True, text=True,
        )
        if check and out.returncode != 0:
            raise SystemExit(f"tmux {args}: {out.stderr.strip()}")
        return out.stdout

    def current_window(self) -> tuple[str, str]:
        raw = self.tmux(
            ["display-message", "-p", "-t", self.session, "#{window_index}\t#{window_name}"]
        ).strip()
        index, _, name = raw.partition("\t")
        return index, name

    def windows(self) -> list[str]:
        return self.tmux(["list-windows", "-t", self.session, "-F", "#{window_index}"]).split()

    def panes_by_role(self, window: str) -> dict[str, str]:
        found: dict[str, str] = {}
        for line in self.tmux(
            ["list-panes", "-t", f"{self.session}:{window}",
             "-F", "#{pane_id}\t#{@hive_ide_pane}"]
        ).splitlines():
            pane, _, role = line.partition("\t")
            if role.strip():
                found[role.strip()] = pane.strip()
        return found

    def sidebar_pane(self, window: str) -> str:
        pane = self.panes_by_role(window).get("sidebar")
        if not pane:
            raise SystemExit(f"window {window} has no sidebar pane")
        return pane

    def session_id_of(self, window: str) -> str:
        raw = self.tmux(
            ["list-panes", "-t", f"{self.session}:{window}", "-F", "#{@hive_ide_session_id}"]
        )
        for line in raw.splitlines():
            if line.strip():
                return line.strip()
        raise SystemExit(f"window {window} has no session id")

    def body(self, pane: str, colour: bool = False) -> str:
        args = ["capture-pane", "-p"] + (["-e"] if colour else []) + ["-t", pane]
        return self.tmux(args)


def child_env(frame: Frame, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment a measured child needs to find the SAME tmux server.

    The package's `--tmux-socket` takes a NAME and resolves it with `-L`, i.e.
    inside `TMUX_TMPDIR`. If this tool found the socket in the state home while
    the child's environment points at `/tmp`, the child addresses a different
    server of the same name -- and the measurement is of nothing.
    """
    environment = dict(os.environ)
    if frame.path is not None:
        # tmux appends its own `tmux-<uid>`, so TMUX_TMPDIR is the level above.
        environment["TMUX_TMPDIR"] = str(frame.path.parent.parent)
    environment.update(extra or {})
    return environment


def report(lines: list[str], log_name: str) -> int:
    text = "\n".join(lines)
    print(text)
    LOGS.mkdir(parents=True, exist_ok=True)
    path = LOGS / log_name
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text + "\n")
    print(f"log: {path}")
    return 0


def stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _ms(value: float | None) -> str:
    return "    n/a" if value is None else f"{value:7.1f}ms"


def spread(label: str, values: list[float]) -> str:
    ordered = sorted(values)
    return (
        f"{label} min={ordered[0]:.1f} median={ordered[len(ordered) // 2]:.1f} "
        f"max={ordered[-1]:.1f} (n={len(ordered)})"
    )


# --------------------------------------------------------------------------
# cache-sample
# --------------------------------------------------------------------------


class CacheWatch:
    """Sample the live checkout cache while something else happens to the frame.

    A blank checkout column can only come from a miss or an expired entry, so the
    honest way to explain one is to READ the file at the moment it is drawn, not to
    reason about what it should hold. Runs as a daemon thread in the measuring
    process: a detached sampler dies with its shell and leaves nothing to read.
    """

    def __init__(self, cache: Path, cutoff: float = 5.0, period: float = 0.05) -> None:
        self.cache = cache
        self.cutoff = cutoff
        self.period = period
        self.samples = 0
        self.unreadable = 0
        self.oldest: list[float] = []
        self.expired_samples = 0
        self.worst_expired = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            try:
                document = json.loads(self.cache.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                # A mid-write read is not a missing cache. Counted, never treated
                # as evidence of an empty one.
                self.unreadable += 1
                self._stop.wait(self.period)
                continue
            ages = [
                now - record.get("at", 0)
                for record in document.get("checkouts", {}).values()
            ]
            self.samples += 1
            if ages:
                self.oldest.append(max(ages))
                stale = sum(1 for age in ages if age > self.cutoff)
                if stale:
                    self.expired_samples += 1
                    self.worst_expired = max(self.worst_expired, stale)
            self._stop.wait(self.period)

    def start(self) -> None:
        self._thread.start()

    def report(self) -> str:
        self._stop.set()
        self._thread.join(timeout=2.0)
        if not self.oldest:
            return f"    cache: no readable sample ({self.unreadable} unreadable)"
        ordered = sorted(self.oldest)
        return (
            "    cache: samples={} unreadable={} oldest_entry_age min={:.2f}s p50={:.2f}s"
            " p90={:.2f}s max={:.2f}s | samples with an entry past the {:.0f}s cutoff={}"
            " (worst {} at once)".format(
                self.samples, self.unreadable, ordered[0],
                ordered[len(ordered) // 2], ordered[int(len(ordered) * 0.9)], ordered[-1],
                self.cutoff, self.expired_samples, self.worst_expired,
            )
        )


def cmd_cache_sample(frame: Frame, args: argparse.Namespace) -> int:
    end = time.monotonic() + args.seconds
    lines = [f"=== {stamp()} cache-sample {args.seconds:.0f}s cutoff={args.cutoff:.0f}s "
             f"cache={frame.cache}"]
    expired_rows = []
    count = 0
    while time.monotonic() < end:
        now = time.time()
        try:
            document = json.loads(frame.cache.read_text(encoding="utf-8"))
        except FileNotFoundError:
            lines.append(f"{time.strftime('%H:%M:%S')} MISSING")
            time.sleep(0.1)
            continue
        except json.JSONDecodeError:
            lines.append(f"{time.strftime('%H:%M:%S')} mid-write")
            time.sleep(0.1)
            continue
        ages = sorted(
            now - record.get("at", 0) for record in document.get("checkouts", {}).values()
        )
        expired = [age for age in ages if age > args.cutoff]
        row = (
            f"{time.strftime('%H:%M:%S')}.{int((now % 1) * 1000):03d} n={len(ages):2d} "
            f"oldest={ages[-1] if ages else -1:6.2f}s newest={ages[0] if ages else -1:5.2f}s "
            f"expired={len(expired)}"
        )
        count += 1
        lines.append(row)
        if expired:
            expired_rows.append(row)
        time.sleep(0.1)
    lines.append(f"--- {count} samples, {len(expired_rows)} with an entry past the cutoff")
    lines.extend(f"    {row}" for row in expired_rows[:12])
    return report(lines, "cache-samples.log")


# --------------------------------------------------------------------------
# switch-latency
# --------------------------------------------------------------------------


def own_row_has_icon(body: str, name: str, prefixes: tuple[str, ...],
                     checkout: tuple[str, ...]) -> bool | None:
    """Does the destination's own row carry a checkout icon? None = no such row.

    None is NOT "no icon" -- a row that is not on screen says nothing about
    whether its checkout was drawn, and counting it as a blank would invent the
    very defect this measures.
    """
    lines = [line.rstrip() for line in body.splitlines()]
    for position, line in enumerate(lines):
        if name and name in line and line.startswith(prefixes):
            detail = lines[position + 1] if position + 1 < len(lines) else ""
            return any(icon in detail for icon in checkout)
    return None


def hop(frame: Frame, interpreter: str, prefixes: tuple[str, ...],
        checkout: tuple[str, ...], observe: float = 2.5) -> dict:
    """One switch, driven by the command the `prefix n` binding itself runs."""
    origin_index, origin_name = frame.current_window()
    origin_session = frame.session_id_of(origin_index)
    before = {index: frame.body(frame.sidebar_pane(index)) for index in frame.windows()}
    # Popen, not run: `nav` PREPAINTS, selects the window and selects the pane
    # before it exits, so waiting for it to finish means the whole prepaint and
    # any transient blank inside it happen before the first observation. A nav
    # that used the entire budget left the poll loop never running at all, and the
    # switch still looked clean. Found by Codex.
    start = time.monotonic()
    child = subprocess.Popen(
        [interpreter, "-m", "hive_ide.nav",
         "--state-home", str(frame.state_home),
         "--workspace-key", frame.workspace_key,
         "--session-id", origin_session,
         "--tmux-socket", frame.socket,
         "--direction", "next"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=NEUTRAL,
        env=child_env(frame),
    )
    select_ms = paint_ms = settle_ms = None
    destination = pane = latest = None
    icon_frames: list[bool | None] = []
    while time.monotonic() - start < observe:
        if destination is None:
            index, name = frame.current_window()
            if index == origin_index:
                time.sleep(0.003)
                continue
            select_ms = (time.monotonic() - start) * 1000.0
            destination = (index, name)
            pane = frame.sidebar_pane(index)
            latest = before.get(index, "")
            continue
        body = frame.body(pane)
        if body != latest:
            now = (time.monotonic() - start) * 1000.0
            if paint_ms is None:
                paint_ms = now
            settle_ms = now
            latest = body
            icon_frames.append(own_row_has_icon(body, destination[1], prefixes, checkout))
    status = child.poll()
    if status is None:
        child.terminate()
        child.wait(timeout=5)
        status = "ran past the observation window"
    final_icon = own_row_has_icon(latest or "", destination[1] if destination else "",
                                 prefixes, checkout)
    return {
        "from": origin_name,
        "to": destination[1] if destination else None,
        "nav_exit": status,
        "select_ms": select_ms,
        "paint_ms": paint_ms,
        "settle_ms": settle_ms,
        "repaints": len(icon_frames),
        # Only count a blank against a frame that DID settle with an icon --
        # otherwise a session with no checkout at all reads as a blank every time.
        "blanks": sum(1 for seen in icon_frames if seen is False) if final_icon else 0,
        "icon_settled": final_icon,
    }


def cmd_switch_latency(frame: Frame, args: argparse.Namespace) -> int:
    home_index, home_name = frame.current_window()
    lines = [
        f"=== {stamp()} switch-latency label={args.label} interpreter={args.interpreter} "
        f"hops={args.hops} socket={frame.socket}",
        f"    started on window {home_index} ({home_name})",
    ]
    prefixes, checkout = frame_icons(frame.state_home, frame.workspace_key)
    lines.append(f"    row prefixes={len(prefixes)} checkout icons={len(checkout)} "
                 "(from this frame's config, not hardcoded)")
    watch = CacheWatch(frame.cache) if args.sample else None
    if watch is not None:
        watch.start()
    results = []
    try:
        for _ in range(args.hops):
            result = hop(frame, args.interpreter, prefixes, checkout)
            results.append(result)
            lines.append(
                "    {from!r:>18} -> {to!r:<18} select={select} paint={paint} settle={settle}"
                " repaints={repaints} blanks={blanks} icon={icon_settled}"
                " nav={nav_exit}".format(
                    select=_ms(result["select_ms"]),
                    paint=_ms(result["paint_ms"]),
                    settle=_ms(result["settle_ms"]),
                    **result,
                )
            )
            time.sleep(args.settle)
    finally:
        frame.tmux(["select-window", "-t", f"{frame.session}:{home_index}"], check=False)
        lines.append(f"    restored window {home_index} ({home_name})")

    done = [r for r in results if r["paint_ms"] is not None]
    if done:
        lines.append("    " + spread("paint_ms ", [r["paint_ms"] for r in done]))
        lines.append("    " + spread("settle_ms", [r["settle_ms"] for r in done]))
    if watch is not None:
        lines.append(watch.report())
    lines.append(
        "    blank-icon frames total={}   arrivals settled with an icon={}/{}".format(
            sum(r["blanks"] for r in results),
            sum(1 for r in results if r["icon_settled"]),
            len(results),
        )
    )
    return report(lines, "switch-latency.log")


# --------------------------------------------------------------------------
# key-latency
# --------------------------------------------------------------------------


def wait_for_quiet(frame: Frame, pane: str, quiet: float = 0.6, limit: float = 8.0) -> str:
    """The pane's content once it has STOPPED changing."""
    deadline = time.monotonic() + limit
    last = frame.body(pane, colour=True)
    settled = time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(0.05)
        current = frame.body(pane, colour=True)
        if current != last:
            last, settled = current, time.monotonic()
        elif time.monotonic() - settled >= quiet:
            return last
    return last


def send_and_time(frame: Frame, pane: str, baseline: str, key: str = "Down",
                  limit: float = 5.0) -> float | None:
    """Time one keypress to the pane's first visible change.

    `Down` by default, not `Up`: the sidebar clamps its cursor with
    `max(0, cursor - 1)`, so on an arriving pane -- whose cursor starts at the top
    -- `Up` is a no-op and a perfectly responsive sidebar reported the full
    five-second NO RESPONSE. Found by Codex. Both are pure cursor movement in the
    pane's own local state: no store write and no session action, and an unfocused
    pane resets its cursor on its next tick anyway.
    """
    started = time.monotonic()
    frame.tmux(["send-keys", "-t", pane, key])
    while time.monotonic() - started < limit:
        if frame.body(pane, colour=True) != baseline:
            return (time.monotonic() - started) * 1000.0
        time.sleep(0.004)
    return None


def cmd_key_latency(frame: Frame, args: argparse.Namespace) -> int:
    """Keypress to first handled key, in the live frame.

    The worry this came from: a probe inside the render loop would delay a
    keystroke by the length of a `git status`, because the tick draws before it
    reads keys.

    Both numbers are measured AFTER the pane settles. That is deliberate and it is
    not keypress-to-ready: a content diff cannot tell the key's effect apart from
    the repaint the arrival itself causes, so waiting first is the only way the
    number means one thing. Keypress-to-ready is composed from its measured parts
    in the plan instead, and labelled there as composed.

    Only a cursor key is sent (`Down` by default -- see `send_and_time` for why not
    `Up`): pure movement in the pane's own local state, no store write and no
    session action. `Right` would focus an agent and `Enter` would pick; neither is
    used.
    """
    home_window = frame.current_window()[0]
    roles = frame.panes_by_role(args.window)
    sidebar = roles.get("sidebar")
    if not sidebar:
        raise SystemExit(f"window {args.window} has no sidebar pane")
    # The departure window has to be a DIFFERENT one. When --window was already
    # current, the trial selected it twice and nothing arrived, so the number was
    # steady state wearing the arrival label. Found by Codex.
    others = [index for index in frame.windows() if index != args.window]
    if not others:
        raise SystemExit("only one window in this frame -- there is no arrival to time")
    depart = home_window if home_window != args.window else others[0]
    home_pane = frame.tmux(
        ["display-message", "-p", "-t", f"{frame.session}:{args.window}", "#{pane_id}"]
    ).strip()

    lines = [f"=== {stamp()} key-latency window={args.window} sidebar={sidebar} "
             f"depart_from={depart} key={args.key} trials={args.trials}"]
    arriving: list[float | None] = []
    steady: list[float | None] = []
    try:
        for _ in range(args.trials):
            # Leave, so arriving again costs what arriving costs.
            frame.tmux(["select-window", "-t", f"{frame.session}:{depart}"])
            time.sleep(0.8)
            frame.tmux(["select-window", "-t", f"{frame.session}:{args.window}"])
            frame.tmux(["select-pane", "-t", sidebar])
            arriving.append(
                send_and_time(frame, sidebar, wait_for_quiet(frame, sidebar), args.key)
            )
            steady.append(
                send_and_time(frame, sidebar, wait_for_quiet(frame, sidebar), args.key)
            )
            time.sleep(0.3)
    finally:
        agent = roles.get("agent") or home_pane
        if agent:
            frame.tmux(["select-pane", "-t", agent], check=False)
        frame.tmux(["select-window", "-t", f"{frame.session}:{home_window}"], check=False)
        lines.append(f"    restored: window {home_window}, active pane handed back")

    for label, series in (("settled, after arriving", arriving), ("settled, second key", steady)):
        got = [value for value in series if value is not None]
        missed = len(series) - len(got)
        if got:
            lines.append(
                f"    {label:<24} " + spread("", got).strip()
                + (f"   NO RESPONSE in {missed}" if missed else "")
            )
        else:
            lines.append(f"    {label:<24} no measurement -- the key never moved the pane")
    return report(lines, "key-latency.log")


# --------------------------------------------------------------------------
# switch-git and tick-git -- the `git` cost of a paint
# --------------------------------------------------------------------------


def build_shim(shim: Path, sleep_seconds: float = 0.0) -> Path:
    """A counting `git` first on PATH. Neither strace nor perf is installed here,
    so the count is taken the way a paint itself would see it."""
    shim.mkdir(parents=True, exist_ok=True)
    calls = shim / "calls.log"
    calls.write_text("", encoding="utf-8")
    script = shim / "git"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {calls}\n'
        + (f"sleep {sleep_seconds}\n" if sleep_seconds else "")
        + 'exec /usr/bin/git "$@"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return calls


def count_calls(calls: Path) -> int:
    return len([line for line in calls.read_text().splitlines() if line.strip()])


def prove_interpreters(installed: str, landed: str, marker: str) -> str:
    """Refuse to report until each column is shown to be the code it is labelled as.

    The instrument's own guard, and the reason it exists: the first version of this
    ran the installed interpreter from the worktree, so `python -m` put the
    worktree on `sys.path` and it measured the branch against itself -- reporting
    `git=0` for a release that forks 37 times per paint path.
    """
    def imports(interpreter: str, module: str) -> subprocess.CompletedProcess:
        return subprocess.run([interpreter, "-c", f"import {module}"],
                              capture_output=True, text=True, cwd=NEUTRAL)

    # The package itself must import under BOTH, FIRST. Checking only the marker
    # accepted an interpreter with no `hive_ide` at all as "the older release":
    # every paint under it would fail instantly and be recorded as a fast,
    # zero-git paint. Found by Codex reviewing this file.
    for name, interpreter in (("installed", installed), ("landed", landed)):
        package = imports(interpreter, "hive_ide")
        if package.returncode != 0:
            raise SystemExit(
                f"the {name!r} interpreter ({interpreter}) cannot import hive_ide at all: "
                f"{package.stderr.strip().splitlines()[-1] if package.stderr.strip() else '?'}"
                " -- it is not a build of this package, so nothing measured under it "
                "would mean anything"
            )
    if imports(installed, marker).returncode == 0:
        raise SystemExit(
            f"the 'installed' interpreter can already import {marker} -- it is not the "
            "older release, so the comparison would be the branch against itself"
        )
    landed_marker = imports(landed, marker)
    if landed_marker.returncode != 0:
        raise SystemExit(f"the 'landed' interpreter cannot import {marker}: "
                         f"{landed_marker.stderr.strip()}")
    return (f"    interpreters proven: both import hive_ide; {installed} lacks {marker}, "
            f"{landed} has it")


def set_cache(cache: Path, arm: str, saved: dict | None) -> None:
    """Set the arm deliberately: `cold` and `expired` are exactly the states a warm
    live frame never shows you, so they are written rather than waited for."""
    if arm == "cold":
        cache.unlink(missing_ok=True)
        return
    if saved is None:
        raise SystemExit(f"arm {arm!r} needs a cache to rewrite and none was saved")
    document = json.loads(json.dumps(saved))
    offset = 0.0 if arm == "warm" else 3600.0
    now = time.time()
    for record in document.get("checkouts", {}).values():
        record["at"] = now - offset
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(document), encoding="utf-8")


def cmd_switch_git(frame: Frame, args: argparse.Namespace) -> int:
    """`git` invocations per switch PAINT, per arm, under both interpreters.

    The two real paint paths are `hive_ide.wake`, which the
    `session-window-changed` hook runs and which paints a whole frame in its own
    process, and `hive_ide.nav`, which the `prefix n` binding runs before
    `select-window`. The shim can also SLEEP: the stalled-checkout arm, where a
    probe that never returns must not be able to delay a paint.
    """
    # Per RUN, not per module: two runs sharing one shim cleared each other's call
    # log and one's cleanup removed the other's shim, and a shared backup file let
    # one run restore its cache over another workspace's. Found by Codex.
    scratch = ROOT / "temp" / f"framelab-{os.getpid()}"
    shim = scratch / f"gitshim-{args.module}"
    cache = frame.cache
    saved = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else None
    backup = None
    if cache.exists():
        backup = scratch / "checkout-cache-backup.json"
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cache, backup)

    proof = prove_interpreters(args.installed, args.landed, args.marker)
    session_id = frame.session_id_of(frame.current_window()[0])
    lines = [
        f"=== {stamp()} switch-git module={args.module} repeats={args.repeats} "
        f"session={session_id}",
        proof,
    ]
    failures: list[str] = []
    try:
        for arm, sleep_seconds in (("warm", 0.0), ("cold", 0.0), ("expired", 0.0),
                                   ("cold", args.stall)):
            calls = build_shim(shim, sleep_seconds)
            label = arm if not sleep_seconds else f"{arm}+git sleeps {sleep_seconds:.0f}s"
            for name, interpreter in (("installed", args.installed), ("landed", args.landed)):
                times, counts = [], []
                for _ in range(args.repeats):
                    set_cache(cache, arm, saved)
                    argv = [
                        interpreter, "-m", f"hive_ide.{args.module}",
                        "--state-home", str(frame.state_home),
                        "--workspace-key", frame.workspace_key,
                        "--session-id", session_id,
                    ]
                    if args.module in {"wake", "nav"}:
                        argv += ["--tmux-socket", frame.socket]
                    if args.module == "nav":
                        argv += ["--direction", "next"]
                    calls.write_text("", encoding="utf-8")
                    started = time.monotonic()
                    done = subprocess.run(
                        argv, capture_output=True, text=True, timeout=300, cwd=NEUTRAL,
                        env=child_env(frame, {"PATH": f"{shim}:{os.environ['PATH']}"}),
                    )
                    elapsed = (time.monotonic() - started) * 1000.0
                    if done.returncode != 0:
                        # A paint that FAILED is fast and forks no git. Recording it
                        # as a measurement is how an instrument reports an
                        # improvement it never made. Found by Codex.
                        failures.append(
                            f"    {label:<24} {name:<10} PAINT FAILED exit="
                            f"{done.returncode}: "
                            + ((done.stderr or done.stdout).strip().splitlines() or ["?"])[-1]
                        )
                        continue
                    times.append(elapsed)
                    counts.append(count_calls(calls))
                    time.sleep(0.3)
                if not times:
                    lines.append(f"    {label:<24} {name:<10} no measurement -- "
                                 "every paint failed")
                    continue
                lines.append(
                    f"    {label:<24} {name:<10} "
                    f"paint={min(times):7.1f}/{sorted(times)[len(times) // 2]:7.1f}/"
                    f"{max(times):8.1f} ms (min/med/max)  git={counts}"
                    + (f"   ({args.repeats - len(times)} FAILED)"
                       if len(times) != args.repeats else "")
                )
    finally:
        if backup is not None and backup.exists():
            shutil.copy2(backup, cache)
            lines.append("    cache restored from backup")
        elif saved is None:
            cache.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)
    lines.extend(failures)
    return report(lines, "switch-git-cost.log")


TICK_BODY = '''
import sys, time
from pathlib import Path
from hive_ide.sidebar import IdeSidebar

calls = Path(sys.argv[1])
state_home, repo, session_id = Path(sys.argv[2]), sys.argv[3], sys.argv[4]


def count():
    return len([line for line in calls.read_text().splitlines() if line.strip()])


calls.write_text("")
started = time.monotonic()
IdeSidebar.canonical_frame(state_home, repo, session_id, 20, 66)
first_ms = (time.monotonic() - started) * 1000.0
first_git = count()
started = time.monotonic()
IdeSidebar.canonical_frame(state_home, repo, session_id, 20, 66)
second_ms = (time.monotonic() - started) * 1000.0
second_git = count() - first_git
print(f"{first_ms:.1f} {second_ms:.1f} {first_git} {second_git}")
'''


def cmd_tick_git(frame: Frame, args: argparse.Namespace) -> int:
    """The THIRD paint of a switch: the destination pane's own first tick.

    `nav`'s prepaint and the hook's `wake` are separate processes; the tick is
    `canonical_frame` inside the renderer, so it is measured in-process. Also
    reports the SECOND call in the same process, which is what the old per-instance
    provider cache used to make cheap and what no cross-pane paint could ever reach.
    """
    scratch = ROOT / "temp" / f"framelab-{os.getpid()}"
    shim = scratch / "gitshim-tick"
    calls = build_shim(shim)
    session_id = args.session_id or frame.session_id_of(frame.current_window()[0])
    lines = [f"=== {stamp()} tick-git (canonical_frame) session={session_id}",
             prove_interpreters(args.installed, args.landed, args.marker)]
    environment = child_env(frame, {"PATH": f"{shim}:{os.environ['PATH']}"})
    try:
        for name, interpreter in (("installed", args.installed), ("landed", args.landed)):
            result = subprocess.run(
                [interpreter, "-c", TICK_BODY, str(calls), str(frame.state_home),
                 frame.workspace_key, session_id],
                capture_output=True, text=True, env=environment, cwd=NEUTRAL, timeout=300,
            )
            if result.returncode != 0:
                tail = (result.stderr or result.stdout).strip().splitlines()
                lines.append(f"    {name:<10} FAILED: {tail[-1] if tail else '(no output)'}")
                continue
            first_ms, second_ms, first_git, second_git = result.stdout.split()
            lines.append(
                f"    {name:<10} first={float(first_ms):7.1f} ms git={first_git:>3}"
                f"   second in the SAME process={float(second_ms):7.1f} ms git={second_git:>3}"
            )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return report(lines, "switch-git-cost.log")


# --------------------------------------------------------------------------
# hooks -- point the frame's hooks at one interpreter, reversibly
# --------------------------------------------------------------------------


HOOK = "session-window-changed"


def cmd_hooks(frame: Frame, args: argparse.Namespace) -> int:
    """Measuring new code honestly means the hook's process has to BE that code.

    The hook that fires on a window switch runs `hive_ide.wake`, which paints a
    whole frame in its own process -- and the hooks and key bindings the frame was
    BUILT with name the installed interpreter outright. `save` writes the live hook
    strings verbatim, `swap` substitutes the interpreter in the saved strings, and
    `restore` puts the saved strings back byte for byte, verifying it. Nothing else
    about the frame is touched.
    """
    # Keyed on socket AND session: `save`/`swap`/`restore` all target one session,
    # so a socket-only name let saving session B overwrite A's backup, and
    # restoring A then installed B's hooks and verified them against B's own text --
    # reporting success for the wrong frame. Found by Codex.
    saved_path = ROOT / "temp" / f"hooks-saved-{frame.socket}-{frame.session}.json"

    def live() -> dict[str, str]:
        found: dict[str, str] = {}
        for line in frame.tmux(["show-hooks", "-t", frame.session]).splitlines():
            if not line.startswith(f"{HOOK}["):
                continue
            name, _, command = line.partition(" ")
            found[name] = command
        return found

    if args.action == "save":
        hooks = live()
        if not hooks:
            raise SystemExit(f"no {HOOK} hooks found -- refusing to save nothing")
        saved_path.parent.mkdir(parents=True, exist_ok=True)
        saved_path.write_text(
            json.dumps({"socket": frame.socket, "session": frame.session, "hooks": hooks},
                       indent=1),
            encoding="utf-8",
        )
        print(f"saved {len(hooks)} hook(s) to {saved_path}")
        for name in hooks:
            print(f"  {name}")
        return 0

    def load() -> dict[str, str]:
        document = json.loads(saved_path.read_text(encoding="utf-8"))
        if document.get("socket") != frame.socket or document.get("session") != frame.session:
            raise SystemExit(
                f"{saved_path.name} holds hooks for {document.get('socket')}/"
                f"{document.get('session')}, not {frame.socket}/{frame.session} -- "
                "applying them would install another frame's hooks"
            )
        return document["hooks"]

    if args.action == "swap":
        hooks = load()
        for name, command in hooks.items():
            if args.installed not in command:
                print(f"  {name}: no installed interpreter in it, left alone")
                continue
            frame.tmux(["set-hook", "-t", frame.session, name,
                        command.replace(args.installed, args.landed)])
            print(f"  {name}: -> landed")
        return 0

    if args.action == "restore":
        hooks = load()
        for name, command in hooks.items():
            frame.tmux(["set-hook", "-t", frame.session, name, command])
            print(f"  {name}: restored")
        after = live()
        ok = all(after.get(name) == command for name, command in hooks.items())
        print("verified byte-for-byte:", ok)
        return 0 if ok else 1

    # `--landed` defaults to this interpreter, which on a machine where the
    # package is installed system-wide is the SAME path as `--installed`. Then the
    # flavour column cannot distinguish them, and labelling anyway would report
    # every hook as landed -- which it did, the first time this ran.
    same = args.installed == args.landed
    if same:
        print(f"NOTE: --installed and --landed are both {args.installed}; the flavour "
              "column cannot tell them apart. Pass --landed=<the branch's python>.")
    for name, command in live().items():
        if same:
            flavour = "installed" if args.installed in command else "?"
        else:
            flavour = ("landed" if args.landed in command
                       else "installed" if args.installed in command else "?")
        print(f"{name} [{flavour}] {command[:110]}")
    return 0


# --------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--socket", default="", help="tmux socket (default: the only live one)")
    parser.add_argument("--session", default="", help="tmux session (default: the only one)")
    parser.add_argument("--state-home", default="", help="override hive_ide's state home")
    parser.add_argument("--workspace", default="",
                        help="workspace directory; checked AGAINST the socket, never assumed")
    parser.add_argument("--installed", default="/usr/bin/python3",
                        help="the interpreter running the released package")
    parser.add_argument("--landed", default=sys.executable,
                        help="the interpreter running the branch")
    parser.add_argument("--marker", default="hive_ide.checkout_cache",
                        help="a module the branch has and the release does not")
    sub = parser.add_subparsers(dest="command", required=True)

    one = sub.add_parser("switch-latency", help="a real switch, end to end")
    one.add_argument("--label", required=True, help="which build this is, for the log")
    one.add_argument("--interpreter", default="/usr/bin/python3")
    one.add_argument("--hops", type=int, default=6)
    one.add_argument("--settle", type=float, default=1.5)
    one.add_argument("--sample", action="store_true", help="watch the cache file too")
    one.set_defaults(run=cmd_switch_latency)

    two = sub.add_parser("key-latency", help="keypress to first handled key")
    two.add_argument("--window", required=True)
    two.add_argument("--trials", type=int, default=5)
    two.add_argument("--key", default="Down",
                     help="the key to time; must be able to move THIS pane's cursor")
    two.set_defaults(run=cmd_key_latency)

    three = sub.add_parser("cache-sample", help="sample the live checkout cache")
    three.add_argument("--seconds", type=float, default=60.0)
    three.add_argument("--cutoff", type=float, default=5.0)
    three.set_defaults(run=cmd_cache_sample)

    four = sub.add_parser("switch-git", help="git invocations per switch paint")
    four.add_argument("--module", default="wake", choices=["wake", "nav"])
    four.add_argument("--repeats", type=int, default=3)
    four.add_argument("--stall", type=float, default=10.0,
                      help="seconds the git shim sleeps in the stalled-checkout arm")
    four.set_defaults(run=cmd_switch_git)

    five = sub.add_parser("tick-git", help="the destination pane's own first tick")
    five.add_argument("--session-id", default="")
    five.set_defaults(run=cmd_tick_git)

    six = sub.add_parser("hooks", help="repoint the frame's hooks at one interpreter")
    six.add_argument("action", choices=["show", "save", "swap", "restore"], default="show",
                     nargs="?")
    six.set_defaults(run=cmd_hooks)

    args = parser.parse_args(argv)
    return args.run(Frame.resolve(args), args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
