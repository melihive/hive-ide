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
            "_ide_context_from_environment",
            staticmethod(
                lambda *, relayed=False: (
                    store.workspace_key,
                    record["id"],
                    inherited,
                )
            ),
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

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REFERENCE


def test_a_relayed_hop_refuses_when_the_originating_hop_said_inherited(
    tmp_path, monkeypatch
):
    """The verdict has to survive the relay, or it protects nothing in practice.

    An agent pane has the socket marker set, so the originating hop relays and
    returns before the claim is ever considered; the write happens on the relayed
    hop, which cannot read the ancestry itself. Without the flag the whole check
    was dead code in exactly the configuration it was written for.
    """
    store = _store(tmp_path)
    record = _session(store, "ALPHA")
    monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
    monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
    monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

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
                "--identity-inherited",
                json.dumps({"session_id": REFERENCE}),
            ]
        )
        == 0
    )

    assert store.read("status", record["id"]) is None
    updated = store.find_session(record["id"])
    assert "claude" not in updated.get("agents", {}).get("resume_ids", {})


def test_the_relay_passes_the_verdict_on(tmp_path, monkeypatch):
    """`_relay` must put the flag in the command it hands to the tmux server."""
    import argparse

    parsed = argparse.Namespace(
        state_home=str(tmp_path / "state"),
        driver="claude",
        state="working",
        activity=None,
        subagent=None,
    )
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", SOCKET)
    sent = {}

    def run(argv, **kwargs):
        sent["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("hive_ide.hook.subprocess.run", run)

    assert IdeHook._relay(parsed, "/ws", "sid", {}, inherited=True) is True
    assert "--identity-inherited" in sent["argv"][-1]

    assert IdeHook._relay(parsed, "/ws", "sid", {}, inherited=False) is True
    assert "--identity-inherited" not in sent["argv"][-1]

    assert IdeHook._relay(parsed, "/ws", "sid", {}, inherited=None) is True
    assert "--identity-inherited" not in sent["argv"][-1]


def test_a_pane_whose_process_is_our_ancestor_is_ours(monkeypatch):
    monkeypatch.setattr("hive_ide.hook.process_is_ancestor", lambda _pid, _me: True)

    assert IdeHook._inherited_verdict("4242") is False


def test_a_pane_whose_process_is_not_our_ancestor_was_inherited(monkeypatch):
    monkeypatch.setattr("hive_ide.hook.process_is_ancestor", lambda _pid, _me: False)

    assert IdeHook._inherited_verdict("4242\n") is True


def test_an_unwalkable_tree_cannot_tell(monkeypatch):
    """An unreadable ancestry is not evidence that the pane is foreign."""
    monkeypatch.setattr("hive_ide.hook.process_is_ancestor", lambda _pid, _me: None)

    assert IdeHook._inherited_verdict("4242") is None


@pytest.mark.parametrize(
    "answer", ["", "not-a-pid", "   "], ids=["empty", "unparseable", "blank"]
)
def test_a_pane_pid_tmux_did_not_give_cannot_tell(answer):
    assert IdeHook._inherited_verdict(answer) is None


def test_a_tmux_answer_with_no_pid_field_cannot_tell(tmp_path, monkeypatch):
    """An older tmux answering two fields must not be read as a third."""
    monkeypatch.setenv("TMUX_PANE", "%22")
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", SOCKET)
    monkeypatch.setenv("TMUX", f"/tmp/{SOCKET},1,0")
    monkeypatch.delenv("HIVE_IDE_WORKSPACE_KEY", raising=False)
    monkeypatch.delenv("HIVE_IDE_SESSION_ID", raising=False)
    monkeypatch.setattr(
        "hive_ide.hook.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "/ws\tsid\n", ""),
    )

    assert IdeHook._ide_context_from_environment() == ("/ws", "sid", None)


def test_the_pane_pid_rides_the_existing_identity_query(monkeypatch):
    """One round-trip, not two: the hook must not grow a second tmux call."""
    monkeypatch.setenv("TMUX_PANE", "%22")
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", SOCKET)
    monkeypatch.setenv("TMUX", f"/tmp/{SOCKET},1,0")
    monkeypatch.delenv("HIVE_IDE_WORKSPACE_KEY", raising=False)
    monkeypatch.delenv("HIVE_IDE_SESSION_ID", raising=False)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "/ws\tsid\t4242\n", "")

    monkeypatch.setattr("hive_ide.hook.subprocess.run", run)
    monkeypatch.setattr("hive_ide.hook.process_is_ancestor", lambda _pid, _me: False)

    assert IdeHook._ide_context_from_environment() == ("/ws", "sid", True)
    assert len(calls) == 1
    assert calls[0][-1].endswith("#{pane_pid}")


def test_a_pane_id_from_another_server_is_not_consulted(monkeypatch):
    """A pane id is unique only within one tmux server.

    With the marker naming one server and `$TMUX` another, the pane is not
    addressable here at all - and asking anyway would compare against a
    real-but-unrelated pane whose pid is nobody's ancestor, reading as inherited
    and suppressing a valid claim.
    """
    monkeypatch.setenv("TMUX_PANE", "%7")
    monkeypatch.setenv("HIVE_IDE_TMUX_SOCKET", SOCKET)
    monkeypatch.setenv("TMUX", "/tmp/some-other-server,1,0")
    monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", "/ws")
    monkeypatch.setenv("HIVE_IDE_SESSION_ID", "sid")

    def explode(_argv, **_kwargs):
        raise AssertionError("tmux must not be asked about another server's pane")

    monkeypatch.setattr("hive_ide.hook.subprocess.run", explode)

    assert IdeHook._ide_context_from_environment() == ("/ws", "sid", None)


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


def test_an_undecodable_process_name_is_an_unreadable_probe(monkeypatch):
    """A comm field is bytes the process chose, and need not be valid UTF-8.

    `read_text` decodes the WHOLE stat record before the split gets anywhere near
    the numeric fields, so a process named with invalid UTF-8 raised out of a
    read-only reader. In the hook that exception is swallowed and the event
    silently loses its status write, which is the worst of both: no refusal, no
    record, no error.
    """
    from hive_ide import pane_lease

    class _Undecodable:
        def read_text(self, *args, **kwargs):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(pane_lease, "Path", lambda _path: _Undecodable())

    assert pane_lease._proc_stat(99) is None
    # And the reader above it answers "cannot tell" rather than raising.
    monkeypatch.setattr(
        pane_lease.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, "", ""),
    )
    assert pane_lease.process_parent(99) is None
