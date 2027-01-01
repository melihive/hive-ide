"""A hook wearing a pane identity it inherited must not claim a conversation.

`HIVE_IDE_*` and `TMUX_PANE` are exported into an agent pane and inherited by
everything started there. A process that OUTLIVES the turn which started it and
then serves other panes — an agent CLI's own background daemon, spawned once from
one pane and hosting conversations for others — carries that pane's identity into
every hook fired under it. Because the inherited environment includes `TMUX_PANE`
on the marker's own tmux server, the window-option lookup meant to correct a stale
environment instead CONFIRMS it: both defences agree on the wrong session, and one
session quietly collects another's conversations.

The pane's own process is the discriminator. A hook genuinely running in a pane is
a descendant of that pane's process; one that is not holds the pane id only
because something handed it down.

What must NOT change, because refusing too much is its own failure: a conversation
some session already owns is still routed to that owner, whatever identity the
event arrived wearing — that routing is the existing defence and it runs first. And
an unanswerable check claims as before, since a relayed hop, a test and a one-off
invocation all legitimately cannot see a pane.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hive_ide.drivers import bundled_drivers  # noqa: E402
from hive_ide.hook import IdeHook  # noqa: E402
from hive_ide.pane_lease import process_is_ancestor, process_parent  # noqa: E402
from hive_ide.store import StateStore  # noqa: E402

REFERENCE = "03478e62-00da-472e-bf6e-c307357e96aa"
SOCKET = "hive-ide-next-aaaa1111"


def _source() -> dict:
    return {"kind": "stable", "interpreter": sys.executable, "version": "test"}


def _session(store: StateStore, name: str) -> dict:
    driver = bundled_drivers()["claude"]
    root = Path(store.workspace_key)
    return store.create_session(
        name=name,
        working_dir=root,
        source=_source(),
        driver=driver.resolve(
            name=name, working_dir=str(root), conversation_reference=None
        ),
    )


def _own(store: StateStore, record: dict, reference: str) -> None:
    record.setdefault("agents", {}).setdefault("resume_ids", {})["claude"] = reference
    store.write("sessions", record["id"], record)


def _run(store: StateStore, reference: str) -> int:
    return IdeHook.main(
        [
            "--state-home",
            str(store.home),
            "--state",
            "working",
            "--driver",
            "claude",
            json.dumps({"session_id": reference}),
        ]
    )


@pytest.fixture
def arm(monkeypatch, tmp_path):
    """Point the hook at a store and a session, with the relay out of the way."""

    def _arm(store: StateStore, record: dict, *, inherited: bool | None) -> None:
        monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
        monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
        monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
        monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
        monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)
        monkeypatch.setattr(
            IdeHook,
            "_pane_identity_is_inherited",
            staticmethod(lambda _socket: inherited),
        )

    return _arm


def _store(tmp_path) -> StateStore:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return StateStore(tmp_path / "state", workspace)


def test_an_inherited_identity_does_not_claim_an_unowned_conversation(tmp_path, arm):
    """The defect: a conversation hosted for another pane landing on this session."""
    store = _store(tmp_path)
    record = _session(store, "ALPHA")
    arm(store, record, inherited=True)

    assert _run(store, REFERENCE) == 0

    assert store.read("status", record["id"]) is None
    updated = store.find_session(record["id"])
    assert "claude" not in updated.get("agents", {}).get("resume_ids", {})


def test_an_inherited_identity_still_routes_an_owned_conversation_to_its_owner(
    tmp_path, arm
):
    """Ownership runs first and must keep running first.

    Refusing everything an inherited identity touches would strand the hosted
    conversations this is meant to protect: their own sessions would stop getting
    status while the daemon serves them.
    """
    store = _store(tmp_path)
    owner = _session(store, "BETA")
    _own(store, owner, REFERENCE)
    impostor = _session(store, "ALPHA")
    arm(store, impostor, inherited=True)

    assert _run(store, REFERENCE) == 0

    assert store.read("status", impostor["id"]) is None
    assert store.read("status", owner["id"])["conversation_reference"] == REFERENCE


def test_a_pane_identity_that_is_genuinely_ours_still_claims(tmp_path, arm):
    """The ordinary case has to keep working, or every new chat stops registering."""
    store = _store(tmp_path)
    record = _session(store, "ALPHA")
    arm(store, record, inherited=False)

    assert _run(store, REFERENCE) == 0

    assert store.read("status", record["id"])["conversation_reference"] == REFERENCE
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REFERENCE


def test_an_unanswerable_check_claims_as_before(tmp_path, arm):
    """Unknown is not a verdict: no pane to compare against must not refuse."""
    store = _store(tmp_path)
    record = _session(store, "ALPHA")
    arm(store, record, inherited=None)

    assert _run(store, REFERENCE) == 0

    assert store.read("status", record["id"])["conversation_reference"] == REFERENCE
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REFERENCE


def test_a_relayed_hop_is_never_treated_as_inherited(tmp_path, monkeypatch):
    """A relayed event already had its identity resolved on the originating hop.

    The relayed hop runs under `tmux run-shell` on the IDE server, so the pane it
    can see is the server's, never its own — asking would answer "inherited" for
    every relayed write there is.
    """
    store = _store(tmp_path)
    record = _session(store, "ALPHA")
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)
    asked = []
    monkeypatch.setattr(
        IdeHook,
        "_pane_identity_is_inherited",
        staticmethod(lambda socket: asked.append(socket) or True),
    )

    assert (
        IdeHook.main(
            [
                "--state-home",
                str(store.home),
                "--state",
                "working",
                "--driver",
                "claude",
                "--relayed",
                json.dumps({"session_id": REFERENCE}),
            ]
        )
        == 0
    )

    assert asked == []
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REFERENCE


def _fake_tmux(monkeypatch, stdout: str, *, returncode: int = 0):
    def run(argv, **kwargs):
        assert "#{pane_pid}" in argv
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    monkeypatch.setattr("hive_ide.hook.subprocess.run", run)


def test_the_probe_calls_a_pane_ours_when_its_process_is_our_ancestor(monkeypatch):
    monkeypatch.setenv("TMUX_PANE", "%22")
    _fake_tmux(monkeypatch, "4242\n")
    monkeypatch.setattr("hive_ide.hook.process_is_ancestor", lambda _pid, _me: True)

    assert IdeHook._pane_identity_is_inherited(SOCKET) is False


def test_the_probe_calls_a_pane_inherited_when_its_process_is_not_our_ancestor(
    monkeypatch,
):
    monkeypatch.setenv("TMUX_PANE", "%22")
    _fake_tmux(monkeypatch, "4242\n")
    monkeypatch.setattr("hive_ide.hook.process_is_ancestor", lambda _pid, _me: False)

    assert IdeHook._pane_identity_is_inherited(SOCKET) is True


def test_the_probe_cannot_tell_without_a_pane(monkeypatch):
    """With no pane id there is nothing to compare against.

    tmux is stubbed to ANSWER here, and the ancestry to say "not ours": if the
    missing id were quietly replaced with a default pane, this would come back
    `True` off a pane the process has no relationship to.
    """
    monkeypatch.delenv("TMUX_PANE", raising=False)
    _fake_tmux(monkeypatch, "4242\n")
    monkeypatch.setattr("hive_ide.hook.process_is_ancestor", lambda _pid, _me: False)

    assert IdeHook._pane_identity_is_inherited(SOCKET) is None


@pytest.mark.parametrize(
    "stdout, returncode",
    [("4242\n", 1), ("not-a-pid\n", 0), ("", 0)],
    ids=["tmux refused", "unparseable pid", "empty answer"],
)
def test_the_probe_cannot_tell_when_tmux_will_not_answer(
    monkeypatch, stdout, returncode
):
    monkeypatch.setenv("TMUX_PANE", "%22")
    _fake_tmux(monkeypatch, stdout, returncode=returncode)

    assert IdeHook._pane_identity_is_inherited(SOCKET) is None


def test_the_probe_cannot_tell_when_the_tree_cannot_be_walked(monkeypatch):
    """An unreadable ancestry is not evidence that the pane is foreign."""
    monkeypatch.setenv("TMUX_PANE", "%22")
    _fake_tmux(monkeypatch, "4242\n")
    monkeypatch.setattr("hive_ide.hook.process_is_ancestor", lambda _pid, _me: None)

    assert IdeHook._pane_identity_is_inherited(SOCKET) is None


def test_the_probe_survives_a_tmux_that_cannot_be_run(monkeypatch):
    monkeypatch.setenv("TMUX_PANE", "%22")

    def explode(_argv, **_kwargs):
        raise OSError("no tmux here")

    monkeypatch.setattr("hive_ide.hook.subprocess.run", explode)

    assert IdeHook._pane_identity_is_inherited(SOCKET) is None


def test_reaching_the_top_of_the_tree_proves_absence(monkeypatch):
    """The walk's own bug, pinned: pid 1 terminates the walk and means NOT FOUND.

    Written first as "return current is not None", which made every process on the
    machine an ancestor of every other — the check would have passed while
    refusing nothing.
    """
    parents = {50: 40, 40: 30, 30: 1}
    monkeypatch.setattr(
        "hive_ide.pane_lease.process_parent", lambda pid: parents.get(pid)
    )

    assert process_is_ancestor(99, 50) is False
    assert process_is_ancestor(30, 50) is True
    assert process_is_ancestor(1, 50) is True


def test_an_unreadable_parent_ends_the_walk_as_unknown(monkeypatch):
    monkeypatch.setattr("hive_ide.pane_lease.process_parent", lambda _pid: None)

    assert process_is_ancestor(99, 50) is None


def test_a_cycle_in_the_reading_ends_as_unknown(monkeypatch):
    """A tree that never terminates is a bad reading, not an answer."""
    monkeypatch.setattr("hive_ide.pane_lease.process_parent", lambda pid: 50 if pid == 60 else 60)

    assert process_is_ancestor(99, 50) is None


def test_a_process_is_its_own_ancestor_for_this_purpose(monkeypatch):
    """A hook that IS the pane process has not inherited anything."""
    assert process_is_ancestor(50, 50) is True


def test_the_walk_needs_both_ends(monkeypatch):
    assert process_is_ancestor(None, 50) is None
    assert process_is_ancestor(50, None) is None
    assert process_is_ancestor(0, 50) is None


def test_the_parent_is_read_from_ps_where_there_is_no_procfs(monkeypatch):
    """Same two readings as the liveness probes: procfs, then `ps`."""
    monkeypatch.setattr("hive_ide.pane_lease._proc_stat", lambda _pid: None)
    seen = {}

    def run(argv, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs.get("env") or {}
        return subprocess.CompletedProcess(argv, 0, " 4242\n", "")

    monkeypatch.setattr("hive_ide.pane_lease.subprocess.run", run)

    assert process_parent(99) == 4242
    assert seen["argv"] == ["ps", "-o", "ppid=", "-p", "99"]
    assert seen["env"].get("LC_ALL") == "C"


def test_the_parent_is_unknown_when_ps_refuses(monkeypatch):
    """A non-zero `ps` is not an answer, whatever it left on stdout.

    The stdout here is deliberately a VALID pid: a refused `ps` that still printed
    something is the case where parsing its output reads a parent for a process
    that is not there.
    """
    monkeypatch.setattr("hive_ide.pane_lease._proc_stat", lambda _pid: None)
    monkeypatch.setattr(
        "hive_ide.pane_lease.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 1, " 4242\n", "no such pid"
        ),
    )

    assert process_parent(99) is None


def test_the_parent_comes_from_the_field_after_the_comm(monkeypatch):
    """`ppid` is index 1 once the parenthesized, user-controlled comm is split off."""
    monkeypatch.setattr(
        "hive_ide.pane_lease._proc_stat", lambda _pid: ["S", "4242", "1", "0"]
    )

    assert process_parent(99) == 4242
