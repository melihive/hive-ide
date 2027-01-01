"""Workspace-serialized pane ownership and crash recovery (PLAN in protocol v1)."""

from __future__ import annotations

from functools import wraps
import hmac
import json
import os
import secrets
import shlex
import signal
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from .errors import HiveIdeError, UsageError
from .python_cmd import PythonCommand
from .store import StateStore, utc_now


def serialized(method):
    """Serialize frame checks and their mutations with acquisition/restoration."""

    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.store.mutation_lock():
            return method(self, *args, **kwargs)

    return locked


class LeaseError(HiveIdeError):
    def __init__(self, error: str, *, status: int = 409, **detail: Any):
        self.payload = {"error": error, **detail}
        if error != "pane_leased":
            self.payload["status"] = status
        super().__init__(error)


def _proc_stat(pid: int | None) -> list[str] | None:
    """`/proc/<pid>/stat` after the comm field, or None where there is no procfs.

    The comm field is a parenthesized, user-controlled name that can itself
    contain spaces and brackets, so the split is on the LAST `)`.
    """
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError, UnicodeDecodeError):
        # The comm is bytes the process chose, so it need not be valid UTF-8, and
        # `read_text` decodes the WHOLE record before the split gets near the
        # numbers. An undecodable name is an unreadable probe like any other -
        # never an exception thrown out of a read-only reader, which in the hook
        # is swallowed and silently costs the event its status write.
        return None


def _ps_process(pid: int | None) -> tuple[str, str] | None:
    """`(state, start time)` from `ps`, for the platforms with no procfs.

    macOS and the BSDs have no `/proc`, which is how both readers below used to
    fail OPEN there: `process_start` returned None for every pid, every identity
    guard written as `not lease.get("pid_start") or ...` was therefore vacuous,
    and a zombie answered `kill(pid, 0)` and so read as alive. A lease whose
    holder had died and whose pid was reused read as live, and `repair`
    preserved a lease nobody held.

    `lstart` is an absolute wall-clock start time, not an elapsed count, so it
    stays comparable across later reads. Its resolution is one second: a pid
    recycled inside the same second is not distinguished, which is a far smaller
    window than the none this had before.

    It is rendered in the CALLER's time zone and locale, and the process that
    records it is not the one that reads it back - a lease written under
    `TZ=UTC` and read under `TZ=Asia/Tokyo` would not match itself, and a lease
    that does not match itself is read as dead and its live pane taken away.
    Both are pinned here so the string is canonical wherever it is produced.

    Each column is its own `-o`: FreeBSD's `ps` reads everything after the first
    `=` as that column's header, so `stat=,lstart=` asks for one column with an
    odd header and no start time at all.
    """
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        result = subprocess.run(
            ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    line = result.stdout.strip()
    if result.returncode != 0 or not line:
        return None
    state, _, start = line.partition(" ")
    start = start.strip()
    if not state or not start:
        return None
    return state, start


def kill_process_group(pid: int | None) -> None:
    """SIGKILL the process group led by `pid`, tolerating a group already gone.

    Linux answers that with ESRCH and macOS with EPERM. The group being gone is
    the outcome the caller wanted, and the unhandled EPERM escaped through the
    lease `restore()` that called it.

    EPERM also means a group that is still there and simply not ours, which is
    not cleanup and must not be reported as cleanup: a lease cleared while its
    child runs on leaves the pane owned by a process nothing is tracking. The
    two are told apart by asking whether the leader is still alive, which is the
    one question `ps` can answer on either platform.
    """
    if not pid:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if process_alive(pid):
            raise


def process_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # kill(pid, 0) also succeeds for zombies, which cannot restore a pane.
    stat = _proc_stat(pid)
    if stat is not None:
        return stat[0] != "Z"
    reported = _ps_process(pid)
    if reported is None:
        # The process answered a signal probe a moment ago and `ps` cannot say
        # what it is. Alive is the answer that does nothing: a lease read as
        # live is preserved, and preserving one too long is recoverable where
        # tearing down a live pane is not.
        return True
    return not reported[0].startswith("Z")


def process_start(pid: int | None) -> str | None:
    stat = _proc_stat(pid)
    if stat is not None:
        try:
            return stat[19]
        except IndexError:
            return None
    reported = _ps_process(pid)
    return reported[1] if reported else None


def process_parent(pid: int | None) -> int | None:
    """The parent of `pid`, or None when it cannot be read.

    Same two readings as the liveness probes above, for the same reason: procfs
    where there is one, `ps` where there is not. `ppid` is the fourth field of
    `/proc/<pid>/stat`, which is index 1 once the parenthesized comm has been
    split off.

    None is "cannot read", never "has no parent". A walk up the tree must treat
    it as the end of what it can see and draw no conclusion from stopping there -
    an unreadable parent is exactly the case where claiming to know the ancestry
    would be a guess.
    """
    stat = _proc_stat(pid)
    if stat is not None:
        try:
            return int(stat[1])
        except (IndexError, ValueError):
            return None
    try:
        result = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    reported = result.stdout.strip()
    try:
        return int(reported)
    except ValueError:
        return None


def process_is_ancestor(candidate: int | None, descendant: int | None) -> bool | None:
    """Does `candidate` appear among `descendant`'s ancestors?

    True proven, False proven absent after reaching the top of the tree, None when
    the walk could not be completed - an unreadable parent, or a chain longer than
    any real one, which means something is wrong with what is being read rather
    than that the answer is no.
    """
    if not candidate or not descendant:
        return None
    current: int | None = descendant
    # A process tree is tens deep, not hundreds. The bound is here so a reading
    # that somehow cycles ends as "cannot tell" instead of spinning.
    for _hop in range(64):
        if current is None:
            # An unreadable parent ends what can be SEEN, not the tree. Saying
            # "not an ancestor" here would be a guess about the part above it.
            return None
        if current == candidate:
            return True
        if current <= 1:
            # The top, reached and read the whole way: proven absent. Checked
            # after the match, because pid 1 is a legitimate candidate and is
            # every process's ancestor.
            return False
        current = process_parent(current)
    return None


def remain_on_exit_restore_args(pane: str, previous: dict) -> list[str]:
    # Older records did not track inheritance; preserve their saved value.
    if previous.get("remain_on_exit_local", True):
        return [
            "set-option",
            "-p",
            "-t",
            pane,
            "remain-on-exit",
            previous.get("remain_on_exit", "off"),
        ]
    return ["set-option", "-p", "-u", "-t", pane, "remain-on-exit"]


class LeaseStore:
    def __init__(self, store: StateStore):
        self.store = store

    def path(self, session_id: str, role: str = "plan") -> Path:
        if (
            role != "plan"
            or not session_id
            or Path(session_id).name != session_id
            or session_id in {".", ".."}
        ):
            raise UsageError(
                "Invalid pane lease session or role (v1 supports plan only)."
            )
        return (
            self.store.workspace_dir
            / "sessions"
            / session_id
            / "panes"
            / f"{role}.lease.json"
        )

    def read(self, session_id: str, role: str = "plan") -> dict | None:
        return self.store.read_path(self.path(session_id, role))

    def write(self, lease: dict) -> None:
        with self.store.mutation_lock():
            self.store.write_path(self.path(lease["session_id"], lease["role"]), lease)

    def clear(self, lease: dict) -> None:
        with self.store.mutation_lock():
            current = self.read(lease["session_id"], lease["role"])
            if current and current["lease_id"] == lease["lease_id"]:
                self.path(lease["session_id"], lease["role"]).unlink(missing_ok=True)

    @staticmethod
    def alive(lease: dict) -> bool:
        """Whether the lease's holder is still the process it recorded.

        A start time we cannot read does not REFUTE the record. `process_alive`
        already treats an uninspectable process as alive; this comparison used
        to turn the same unknown into a verdict, because `None != recorded`, and
        that verdict tears down the pane of a session someone is working in. A
        `ps` that timed out is not evidence the holder died.
        """
        pid = lease.get("pid")
        if not process_alive(pid):
            return False
        recorded = lease.get("pid_start")
        current = process_start(pid)
        return not recorded or current is None or current == recorded

    def live(self, session_id: str, role: str = "plan") -> dict | None:
        if role != "plan":
            return None
        lease = self.read(session_id, role)
        return lease if lease and self.alive(lease) else None

    @staticmethod
    def summary(lease: dict) -> dict:
        return {key: value for key, value in lease.items() if key != "token"}

    @staticmethod
    def refusal(lease: dict, *, force_option: bool = True) -> str:
        """Why the plan pane is held, and what to DO about it.

        `pane_leased` alone reads as "the IDE is busy", so a caller concluded the
        session was in use and gave up. The commonest holder by far is a monitor
        whose run has ALREADY FINISHED — a board nobody is watching. The payload
        has always carried enough to say so (`owner.label`, the pid, the lease
        id); it simply never said it, so the one fact that would have resolved it
        was the one fact the reader never got.

        The remedy is derived ONLY from a label shape this code recognises —
        `hive-monitor:<skill>:<run-id>`, which is what the Hive's monitor writes.
        An unrecognised label gets the generic remedy instead of an invented
        command: a confidently wrong remedy is worse than none, because the
        caller runs it. Same reason the holder's liveness is reported as what was
        observed rather than assumed.

        No launcher prefix on the suggested command: this package runs on Windows
        too, where `./hive` is not how the Hive is invoked.

        `force_option` says whether the COMMAND THAT REFUSED accepts `--force`.
        Most do; `pane-lease` does not, and it reaches this same refusal through
        `PaneLeases.check`. Advising `--force` there sends the caller to
        `unrecognized arguments: --force`, which is worse than silence: it reads
        as a supported recovery and leaves the lease exactly where it was.
        """
        owner = lease.get("owner") or {}
        label = str(owner.get("label") or "")
        pid = owner.get("pid")
        where = f"`{label}`" if label else (f"pid {pid}" if pid else "another holder")
        detail = f" (pid {pid})" if label and pid else ""
        parts = [f"The plan pane is leased to {where}{detail}."]

        bits = label.split(":")
        if len(bits) >= 3 and bits[0] == "hive-monitor" and bits[1]:
            skill, run = bits[1], ":".join(bits[2:])
            parts.append(
                f"That is a {skill} monitor watching run {run}. If the run has "
                f"already finished, this is a leftover board holding the pane for "
                f"nothing — close it with `{skill} monitor --close`."
            )
        else:
            parts.append("Ask its owner to release it.")
        if force_option:
            parts.append(
                "Otherwise re-run with --force, which revokes the lease and "
                "restores the pane."
            )
        else:
            parts.append(
                "This command cannot revoke an existing lease — close the holder "
                "first, then ask again."
            )
        return " ".join(parts)

    def list(self, session_id: str | None = None) -> list[dict]:
        paths = (
            [self.path(session_id)]
            if session_id
            else sorted(
                (self.store.workspace_dir / "sessions").glob("*/panes/*.lease.json")
            )
        )
        return [lease for path in paths if (lease := self.store.read_path(path))]

    def find(self, lease_id: str) -> dict:
        for lease in self.list():
            if lease["lease_id"] == lease_id:
                return lease
        raise LeaseError("lease_not_found", status=404, lease_id=lease_id)


class PaneLeases:
    def __init__(self, frame):
        self.frame = frame
        self.store = frame.store
        self.leases = LeaseStore(self.store)

    def check(
        self, session_id: str, role: str = "plan", *, force: bool = False,
        force_option: bool = True,
    ) -> None:
        """`force_option` is whether the CALLING command accepts `--force`, which
        decides the remedy the refusal names — see `LeaseStore.refusal`. It is not
        `force`: that is whether this caller asked to revoke."""
        if role != "plan":
            return
        with self.store.mutation_lock():
            lease = self.leases.read(session_id, role)
            if lease:
                if self.leases.alive(lease) and not force:
                    raise LeaseError(
                        "pane_leased",
                        lease=self.leases.summary(lease),
                        message=LeaseStore.refusal(lease, force_option=force_option),
                    )
                # Reap dead leases before allowing ordinary pane mutations.
                # Force is still subject to the ordinary caller guard.
                self.restore(lease, force=force, force_option=force_option)

    def _pane(self, lease: dict) -> str | None:
        roles = self.frame.role_panes(lease["session_id"])
        if roles is None:
            raise LeaseError(
                "pane_unobservable",
                status=503,
                message="Could not observe role panes; lease preserved.",
            )
        return roles.get(lease["role"])

    def _guard(self, pane: str) -> None:
        if self.frame.pane_is_caller(pane) is not False:
            raise LeaseError(
                "caller_pane",
                message=(
                    "The target may be this command's own pane; run from another pane "
                    "or a terminal outside the session. The caller-pane guard is never bypassed."
                ),
            )

    @staticmethod
    def kill_child(lease: dict) -> None:
        """SIGKILL the child's process group, and only if it is still the child.

        The child is its own group leader (`_foreground_child` calls `setpgid`),
        so the group id is the child pid - but a pid outlives nothing and is
        reused, which is what `child_start` is recorded for. A caller that
        cannot supply it is refused rather than allowed to signal a group it
        cannot vouch for. This is for a pid read back out of a lease FILE, which
        may have been written by a process that is long gone; a caller still
        holding the child's own handle has no such doubt and kills it directly.
        """
        pid = lease.get("child_pid")
        recorded = lease.get("child_start")
        if not pid or not recorded or process_start(pid) != recorded:
            return
        kill_process_group(pid)

    @serialized
    def restore(self, lease: dict, *, force: bool = False,
                force_option: bool = True) -> None:
        """Restore a dead/forcibly revoked lease under the mutation lock.

        `force_option` is carried through from `check` so the race below — the
        lease came back to life between the read and here — names the same remedy
        the direct refusal would have."""
        current = self.leases.read(lease["session_id"], lease["role"])
        if not current or current["lease_id"] != lease["lease_id"]:
            return
        if self.leases.alive(current) and not force:
            raise LeaseError(
                "pane_leased",
                lease=self.leases.summary(current),
                message=LeaseStore.refusal(current, force_option=force_option),
            )
        pane = self._pane(current)
        if pane:
            self._guard(pane)
        if self.leases.alive(current):
            os.kill(current["pid"], signal.SIGKILL)
        self.kill_child(current)
        record = self.store.find_session(current["session_id"])
        # Clear only after restoration succeeds; failures remain repairable.
        if record and pane:
            if not self.frame.respawn_role_pane(
                record, current["role"], pane, _lease_restore=True
            ):
                raise LeaseError(
                    "restore_failed", message="Could not restore the leased pane."
                )
            result = self.frame.tmux(
                remain_on_exit_restore_args(pane, current["previous"])
            )
            if result.returncode:
                raise LeaseError(
                    "restore_failed",
                    message=result.stderr.strip() or "Could not restore pane options.",
                )
        elif record:
            # A destroyed window/pane is reconstructed through the usual frame path.
            self.leases.clear(current)
            try:
                if not self.frame.ensure(record):
                    self.frame.restore_missing_panes(record, (current["role"],))
            except Exception:
                self.leases.write(current)
                raise
        self.leases.clear(current)

    def acquire(
        self,
        record: dict,
        *,
        role: str,
        title: str,
        argv: list[str],
        cwd: str | None = None,
        owner_label: str | None = None,
    ) -> dict:
        if not argv:
            raise UsageError("pane-lease requires a command after --.")
        working_dir = (
            str(Path(cwd).expanduser().resolve())
            if cwd
            else self.frame.safe_working_dir(record)
        )
        if not Path(working_dir).is_dir():
            raise UsageError(f"Lease working directory does not exist: {working_dir}")
        with self.store.mutation_lock():
            self.leases.path(record["id"], role)  # Validate the requested lease role.
            # `pane-lease` has no `--force` flag, so the refusal must not offer it.
            self.check(record["id"], role, force_option=False)
            pane = (self.frame.role_panes(record["id"]) or {}).get(role)
            if not pane:
                raise LeaseError(
                    "pane_not_found", status=404, session_id=record["id"], role=role
                )
            self._guard(pane)
            # A pinned interpreter may predate this feature, regardless of metadata.
            try:
                probe = subprocess.run(
                    PythonCommand.cli_argv(
                        ["capabilities"], python=self.frame._record_python(record)
                    ),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                capabilities = json.loads(probe.stdout) if probe.returncode == 0 else {}
                supported = isinstance(
                    capabilities, dict
                ) and "pane-lease" in capabilities.get("features", [])
            except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
                supported = False
            if not supported:
                raise LeaseError(
                    "capability_unavailable",
                    message="The session's pinned interpreter does not support pane-lease.",
                )
            previous_title = self.frame.tmux(
                ["display-message", "-p", "-t", pane, "#{@hive_ide_title}"]
            ).stdout.strip()
            local_remain = self.frame.tmux(
                ["show-options", "-p", "-v", "-t", pane, "remain-on-exit"]
            ).stdout.strip()
            previous_remain = self.frame.tmux(
                ["show-options", "-p", "-v", "-A", "-t", pane, "remain-on-exit"]
            ).stdout.strip()
            lease = {
                "schema_version": 1,
                "lease_id": uuid.uuid4().hex,
                "token": "t" + secrets.token_urlsafe(32),
                "session_id": record["id"],
                "role": role,
                "pid": None,
                "child_pid": None,
                "argv": argv,
                "title": title,
                "owner": {"pid": os.getppid(), "label": owner_label},
                "acquired_at": utc_now(),
                "previous": {
                    "title": previous_title,
                    "remain_on_exit": previous_remain,
                    "remain_on_exit_local": bool(local_remain),
                },
            }
            self.leases.write(lease)
            try:
                self.frame.tmux(
                    ["set-option", "-p", "-t", pane, "remain-on-exit", "on"]
                )
                result = self.frame.tmux(
                    [
                        "respawn-pane",
                        "-k",
                        "-t",
                        pane,
                        "-c",
                        working_dir,
                        *self.frame._environment(record, role=role),
                        "-e",
                        f"HIVE_IDE_PANE_LEASE={lease['lease_id']}",
                        shlex.join(
                            PythonCommand.module_argv(
                                "pane_supervisor",
                                [
                                    "--lease",
                                    lease["lease_id"],
                                    "--role",
                                    role,
                                    "--",
                                    *argv,
                                ],
                                python=self.frame._record_python(record),
                            )
                        ),
                    ]
                )
                if result.returncode:
                    raise HiveIdeError(
                        result.stderr.strip() or "Could not start pane supervisor."
                    )
                lease["pid"] = self.frame.pane_pid(pane)
                lease["pid_start"] = process_start(lease["pid"])
                if not lease["pid"]:
                    raise HiveIdeError("tmux did not report the supervisor pid.")
                self.leases.write(lease)
                self.frame.tmux(["select-pane", "-T", title, "-t", pane])
                self.frame.tmux(
                    ["set-option", "-p", "-t", pane, "@hive_ide_title", title]
                )
            except Exception:
                self.restore(lease, force=True)
                raise
            return {
                "lease_id": lease["lease_id"],
                "token": lease["token"],
                "pane_id": pane,
                "session_id": record["id"],
                "role": role,
            }

    def release(self, lease_id: str, token: str) -> dict:
        # Never wait while holding the lock the supervisor needs to restore.
        with self.store.mutation_lock():
            lease = self.leases.find(lease_id)
            if not hmac.compare_digest(lease["token"], token):
                raise LeaseError(
                    "forbidden", status=403, message="Incorrect pane lease token."
                )
            if self.leases.alive(lease):
                lease["release_requested"] = True
                self.leases.write(lease)
                if lease.get("child_pid"):
                    try:
                        os.kill(lease["pid"], signal.SIGTERM)
                    except ProcessLookupError:
                        pass
            else:
                self.restore(lease)
                return {"lease_id": lease_id, "released": True}
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.store.mutation_lock():
                current = self.leases.read(lease["session_id"], lease["role"])
                if not current or current["lease_id"] != lease_id:
                    return {"lease_id": lease_id, "released": True}
                if not self.leases.alive(current):
                    self.restore(current)
                    return {"lease_id": lease_id, "released": True}
            time.sleep(0.05)
        # Kill only the child group: the supervisor must survive to restore itself.
        with self.store.mutation_lock():
            current = self.leases.read(lease["session_id"], lease["role"])
            if current and current["lease_id"] == lease_id:
                self.kill_child(current)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.store.mutation_lock():
                current = self.leases.read(lease["session_id"], lease["role"])
                if not current or current["lease_id"] != lease_id:
                    return {"lease_id": lease_id, "released": True}
            time.sleep(0.05)
        raise LeaseError(
            "restore_pending",
            status=503,
            lease_id=lease_id,
            message="Child termination requested; run repair if the supervisor cannot restore.",
        )
