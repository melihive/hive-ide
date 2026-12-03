"""Config, state, and workspace identity resolution."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def config_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    if value := os.environ.get("HIVE_IDE_CONFIG"):
        return Path(value).expanduser()
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "hive-ide" / "config.json"


def state_home(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    if value := os.environ.get("HIVE_IDE_STATE_HOME"):
        return Path(value).expanduser().resolve()
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return (root / "hive-ide").resolve()


def environment_home(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    if value := os.environ.get("HIVE_IDE_ENV_HOME"):
        return Path(value).expanduser().resolve()
    root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return (root / "hive-ide" / "environments").resolve()


def workspace_key(directory: str | Path | None = None) -> str:
    return str(Path(directory or Path.cwd()).expanduser().resolve())


def workspace_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def pinned_socket_tmpdir(state_home: str | Path, key: str) -> str:
    """The socket directory a frame PINNED, or `''` when it pinned none.

    tmux resolves `-L <name>` under `TMUX_TMPDIR`, so the same socket name means a
    different socket PATH in a different directory. A process that talks to a
    pinned frame without passing the directory does not fail — it silently starts a
    second, empty server and reports nothing wrong.

    A tmux keybinding inherits the pane's `TMUX_TMPDIR` and needs none of this. The
    caller that does is the FOREGROUND one: `hive-ide relayout` run from an ordinary
    shell (the Hive skill exposes it as a command) has nothing to inherit, and 8 of
    the 15 workspaces on this machine pin a directory.

    Returns `''` for unknown as well as for unpinned, and the two are the same
    instruction here: use tmux's own default, which is what an unpinned frame did.
    """
    # `workspace_key()` RESOLVES before hashing and `StateStore` does the same, so
    # hashing the raw string here would disagree with the store for any
    # non-canonical key -- `--workspace-key .` reads the right state and then
    # addresses the default socket directory. Same normalisation, same hash.
    snapshot = (
        Path(state_home).expanduser()
        / "workspaces"
        / workspace_hash(workspace_key(key))
        / "config.json"
    )
    try:
        saved = json.loads(snapshot.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(saved, dict):
        return ""
    # The snapshot has to PROVE it is this workspace's. The path is derived from
    # the key's hash, but the document's own `workspace_key` is the identity, and
    # a copied or restored state directory (between machines, out of a backup)
    # puts B's snapshot at A's hashed path. `StateStore._validate` refuses
    # exactly that document; this leaf read used to accept it and hand back B's
    # socket directory for A, pointing a resize hook at another server that
    # happens to share a socket NAME. Unknown routes to the inert answer, which
    # here is the empty string -- tmux's own default, what an unpinned frame did.
    #
    # PRESENT-and-different is the refusal; ABSENT is not. Three states, and the
    # middle one matters: the current store always writes `workspace_key`, so a
    # copied snapshot carries B's key and is caught -- while a snapshot written
    # before the field existed carries none, and refusing THAT would silently
    # unpin a workspace that is perfectly fine, re-introducing the bug the pin
    # fixed. The hashed directory name is not independent evidence either, since
    # a copy preserves it; the document's own key is the only identity here.
    claimed = saved.get("workspace_key")
    if isinstance(claimed, str) and claimed and claimed != workspace_key(key):
        return ""
    tmux = saved.get("tmux")
    pinned = tmux.get("socket_tmpdir") if isinstance(tmux, dict) else None
    return str(pinned) if isinstance(pinned, str) and pinned else ""
