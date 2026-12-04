"""Internal tmux command construction and fire-and-forget execution.

Two duplications lived across the UI modules, and the second one carried a real
fault:

- ``tmux = ["tmux"]``/``if socket: tmux.extend(["-L", socket])`` was written out
  three times (``popup.py``, twice in ``optionsmodal.py``). Shared knowledge
  about a driver's own CLI belongs in one place, the way ``python_cmd.py``
  already owns the internal ``python -m hive_ide...`` form.

- ten ``subprocess.run(..., stdout=DEVNULL, stderr=DEVNULL)`` calls sent a
  control command to tmux and threw the output away. NONE of them passed a
  ``timeout``, so a wedged or unresponsive tmux server blocks the calling UI
  path with no bound at all: the sidebar's click handler, the new-session modal
  and the options modal all run these on the keystroke path, where the frame has
  nothing to time out against and the user sees a dead interface rather than a
  failed action.

The timeout is the actual reason this module exists. ``select-window``,
``select-pane``, ``send-keys``, ``resize-pane`` and ``run-shell -b`` are local
control messages that answer in milliseconds or not at all, so the default
matches the package's existing probe bound (``timeout=2``) rather than inventing
a new number.

The same bound belongs on the tmux calls that READ something back. A query
is the half a reviewer caught after the first pass here: bounding only the
fire-and-forget calls left `switch()`, the new-session modal and the popup
sizer each asking tmux a question first, with no bound, so the hang simply moved
one call earlier on the very same keystroke path. `query` answers `None` for
"could not ask", which every caller already had an inert branch for, and keeps
that distinct from an empty answer the server really gave.

A popup is the deliberate exception: ``display-popup -E`` blocks for as long as
the person keeps the popup open, so a bound on it would close their window
mid-use. Those callers pass ``timeout=None`` explicitly, which reads as a
decision rather than the omission this module is here to fix.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterable

# The bound for a local tmux control message, in seconds. `timeout=2` is already
# the package's convention for a tmux-shaped probe; a control command that has
# not answered in two seconds is not going to.
CONTROL_TIMEOUT = 2.0

# What a caller sees when the command could not be run or did not answer. Every
# caller of `fire` tests `== 0`, and a tmux that never replied is not a success.
FAILED = 1


class TmuxCommand:
    """Build and run tmux commands in one place."""

    @staticmethod
    def prefix(socket: str = "") -> list[str]:
        """`tmux`, plus `-L <socket>` when a socket is pinned.

        An empty socket means "whatever server this process already belongs to":
        a sidebar or modal running inside the frame inherits `$TMUX` and must
        keep talking to its own server, so no `-L` is added rather than one being
        guessed.
        """
        return ["tmux", *(["-L", socket] if socket else [])]

    @classmethod
    def argv(cls, args: Iterable[str], *, socket: str = "") -> list[str]:
        return [*cls.prefix(socket), *args]

    @classmethod
    def query(
        cls,
        args: Iterable[str],
        *,
        socket: str = "",
        timeout: float | None = CONTROL_TIMEOUT,
    ) -> str | None:
        """Ask tmux something and return its stdout, or `None` if it could not.

        `None` means the question was not answered — tmux missing, the server
        unresponsive within `timeout`, or a non-zero exit. An empty STRING means
        it answered with nothing, which is a different fact: a caller that reads
        no windows must not also conclude "no windows" from a server it could
        never reach.
        """
        try:
            result = subprocess.run(
                cls.argv(args, socket=socket),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout if result.returncode == 0 else None

    @classmethod
    def fire(
        cls,
        args: Iterable[str],
        *,
        socket: str = "",
        timeout: float | None = CONTROL_TIMEOUT,
    ) -> int:
        """Send a control command to tmux, discard its output, return its code.

        Never raises. A missing tmux binary (`OSError`) and a server that does
        not answer within `timeout` (`TimeoutExpired`) both report `FAILED`,
        because every caller reads this as "did the selection happen", and an
        exception on a keystroke path would take down the UI around it.

        `timeout=None` waits forever, and is correct only where the command is
        meant to outlive the keystroke — a popup the person is interacting with.
        """
        try:
            return subprocess.run(
                cls.argv(args, socket=socket),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
            ).returncode
        except subprocess.TimeoutExpired:
            return FAILED
        except OSError:
            return FAILED
