"""A claude conversation's recorded origin, and the hook refusal built on it.

`conversation_origin` answered codex only. Every claude event therefore reached
the hook's "origin unknown, leave it alone" branch — the branch that CLAIMS — so
the documented refusal of a conversation recorded outside the named session's
roots was dead code on the driver almost every session runs. These tests pin the
probe and that refusal together, because either alone reads as working.

What the probe must read, in Claude's own format:

- `cwd` is on Claude's records but NOT on the first one. A transcript opens with
  bookkeeping — a custom title, a last-prompt summary — carrying no directory at
  all; one transcript that prompted this had 17 such records before the first
  `cwd`. A probe that reads only the first line, as the codex one does, answers
  None for every claude conversation there is.
- The FIRST directory is the origin. Resuming a conversation elsewhere appends to
  the same transcript, so later records name other directories; taking the last
  would report wherever it was most recently resumed.

And what it must refuse to answer: None is "cannot check", never "foreign". An
unreadable transcript, a head that is all bookkeeping, and a reference that is not
a conversation id all answer None, and the caller must then leave the event alone.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hive_ide.drivers import ConversationProbe, bundled_drivers  # noqa: E402
from hive_ide.hook import IdeHook  # noqa: E402
from hive_ide.store import StateStore  # noqa: E402

REFERENCE = "03478e62-00da-472e-bf6e-c307357e96aa"
OTHER_REFERENCE = "98bda4cf-b9b8-428a-bd74-6af279f345b7"


def _source() -> dict:
    return {"kind": "stable", "interpreter": sys.executable, "version": "test"}


def _encoded(path: Path) -> str:
    """Claude's own project-directory encoding: the absolute path, separators to `-`."""
    return "-" + "-".join(path.resolve().parts[1:])


def _transcript(root: Path, working_dir: Path, reference: str, records: list[dict]) -> Path:
    directory = root / "projects" / _encoded(working_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{reference}.jsonl"
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    return path


def _bookkeeping() -> list[dict]:
    """The head Claude writes before any record carries a directory."""
    return [
        {"type": "custom-title", "customTitle": "BETA", "sessionId": REFERENCE},
        {"type": "last-prompt", "sessionId": REFERENCE},
        {"type": "summary", "summary": "an earlier conversation"},
    ]


def _session(store: StateStore, name: str, *, working_dir: Path | None = None) -> dict:
    driver = bundled_drivers()["claude"]
    root = working_dir or Path(store.workspace_key)
    return store.create_session(
        name=name,
        working_dir=root,
        source=_source(),
        driver=driver.resolve(
            name=name, working_dir=str(root), conversation_reference=None
        ),
    )


def _run_hook(store: StateStore, record: dict, reference: str, tmp_path: Path) -> int:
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
def claude_home(tmp_path, monkeypatch):
    home = tmp_path / "claude-home"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    return home


@pytest.fixture
def hook_env(monkeypatch, tmp_path):
    def arm(store: StateStore, record: dict) -> None:
        monkeypatch.setenv("HIVE_IDE_STATE_HOME", str(store.home))
        monkeypatch.setenv("HIVE_IDE_WORKSPACE_KEY", store.workspace_key)
        monkeypatch.setenv("HIVE_IDE_SESSION_ID", record["id"])
        monkeypatch.setenv("HIVE_IDE_CONFIG", str(tmp_path / "missing-config.json"))
        monkeypatch.delenv("HIVE_IDE_TMUX_SOCKET", raising=False)

    return arm


def test_the_origin_is_read_past_a_head_that_carries_no_directory(claude_home, tmp_path):
    """The defect's own shape: `cwd` is not on the first record."""
    work = tmp_path / "project-one"
    work.mkdir()
    _transcript(
        claude_home,
        work,
        REFERENCE,
        [*_bookkeeping(), {"type": "system", "cwd": str(work)}],
    )

    assert ConversationProbe.claude_origin(REFERENCE) == str(work)


def test_the_first_recorded_directory_wins_over_a_later_one(claude_home, tmp_path):
    """Resuming elsewhere appends to the same transcript; the origin is where it began."""
    started = tmp_path / "project-one"
    started.mkdir()
    resumed = tmp_path / "project-two"
    resumed.mkdir()
    _transcript(
        claude_home,
        started,
        REFERENCE,
        [
            *_bookkeeping(),
            {"type": "system", "cwd": str(started)},
            {"type": "user", "cwd": str(resumed)},
            {"type": "assistant", "cwd": str(resumed)},
        ],
    )

    assert ConversationProbe.claude_origin(REFERENCE) == str(started)


def test_a_head_that_is_all_bookkeeping_answers_unknown(claude_home, tmp_path):
    """No directory anywhere is "cannot check", not "foreign"."""
    work = tmp_path / "project-one"
    work.mkdir()
    _transcript(claude_home, work, REFERENCE, _bookkeeping())

    assert ConversationProbe.claude_origin(REFERENCE) is None


def test_an_unreadable_transcript_answers_unknown(claude_home, tmp_path):
    """A transcript this user cannot open must not become a verdict about it."""
    work = tmp_path / "project-one"
    work.mkdir()
    path = _transcript(
        claude_home, work, REFERENCE, [{"type": "system", "cwd": str(work)}]
    )
    path.chmod(0o000)
    try:
        if os.access(path, os.R_OK):  # root ignores the mode
            pytest.skip("this user can read a 0o000 file")
        assert ConversationProbe.claude_origin(REFERENCE) is None
    finally:
        path.chmod(0o600)


def test_an_unreadable_copy_does_not_hide_a_readable_one(
    claude_home, tmp_path, monkeypatch
):
    """One unreadable project directory is a blind spot, not an answer.

    `claude --resume` finds a transcript under any project directory, so the walk
    has to carry on past a copy it cannot open. The directory order comes from
    `os.scandir` and is not sorted, so the two are handed over explicitly here —
    the behaviour under test is what the walk does with the SECOND one.
    """
    blocked_root = tmp_path / "blocked"
    readable_root = tmp_path / "readable"
    work = tmp_path / "project-one"
    for directory in (blocked_root, readable_root, work):
        directory.mkdir()
    # The probe returns before it walks anything when the store is absent, and
    # this test replaces the walk rather than the store.
    (claude_home / "projects").mkdir()
    blocked = blocked_root / f"{REFERENCE}.jsonl"
    blocked.write_text(json.dumps({"cwd": "/somewhere/else"}) + "\n", encoding="utf-8")
    blocked.chmod(0o000)
    (readable_root / f"{REFERENCE}.jsonl").write_text(
        json.dumps({"type": "system", "cwd": str(work)}) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        ConversationProbe,
        "_subdirectories",
        staticmethod(lambda _root: ([blocked_root, readable_root], True)),
    )
    try:
        if os.access(blocked, os.R_OK):  # root ignores the mode
            pytest.skip("this user can read a 0o000 file")
        assert ConversationProbe.claude_origin(REFERENCE) == str(work)
    finally:
        blocked.chmod(0o600)


def test_a_reference_that_is_not_a_conversation_id_answers_unknown(
    claude_home, tmp_path
):
    """Checked BEFORE the store is walked, so a file named after arbitrary text
    cannot answer. The transcript below exists precisely so that a probe without
    the check would find it."""
    work = tmp_path / "project-one"
    work.mkdir()
    directory = claude_home / "projects" / _encoded(work)
    directory.mkdir(parents=True)
    (directory / "not-a-uuid.jsonl").write_text(
        json.dumps({"type": "system", "cwd": str(work)}) + "\n", encoding="utf-8"
    )

    assert ConversationProbe.claude_origin("not-a-uuid") is None
    assert ConversationProbe.claude_origin("") is None


def test_an_empty_directory_is_not_an_origin(claude_home, tmp_path):
    """An empty `cwd` places nothing, so the record behind it is still the origin.

    Returning `""` would not even read as unknown to every caller: it is a string,
    and the hook compares it as a path before its falsiness is ever consulted.
    """
    work = tmp_path / "project-one"
    work.mkdir()
    _transcript(
        claude_home,
        work,
        REFERENCE,
        [{"type": "system", "cwd": ""}, {"type": "user", "cwd": str(work)}],
    )

    assert ConversationProbe.claude_origin(REFERENCE) == str(work)


def test_a_missing_store_answers_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "absent"))
    assert ConversationProbe.claude_origin(REFERENCE) is None


def test_the_transcript_is_found_under_any_project_directory(claude_home, tmp_path):
    """`claude --resume` finds a transcript from any directory, so the probe must too."""
    elsewhere = tmp_path / "some-other-repo"
    elsewhere.mkdir()
    work = tmp_path / "project-one"
    work.mkdir()
    (claude_home / "projects" / _encoded(elsewhere)).mkdir(parents=True)
    _transcript(claude_home, work, REFERENCE, [{"type": "system", "cwd": str(work)}])

    assert ConversationProbe.claude_origin(REFERENCE) == str(work)


def test_a_directory_past_the_read_bound_is_not_seen(claude_home, tmp_path, monkeypatch):
    """The read is bounded, and past the bound the answer is unknown, not invented.

    A transcript reaches tens of MB, so the head is all this reads. The cut record
    at the bound needs no handling of its own — a truncated object has no closing
    brace and `json.loads` rejects it.
    """
    work = tmp_path / "project-one"
    work.mkdir()
    padding = [{"type": "summary", "summary": "x" * 400} for _ in range(40)]
    _transcript(
        claude_home,
        work,
        REFERENCE,
        [*padding, {"type": "system", "cwd": str(work)}],
    )
    monkeypatch.setattr(ConversationProbe, "CLAUDE_HEAD_BYTES", 512)

    # The directory record is past the bound, so it is not seen at all — and
    # nothing inside the bound is invented in its place.
    assert ConversationProbe.claude_origin(REFERENCE) is None


def test_the_driver_routes_a_claude_reference_to_the_claude_probe(claude_home, tmp_path):
    """The probe exists only if the driver actually reaches it."""
    work = tmp_path / "project-one"
    work.mkdir()
    _transcript(claude_home, work, REFERENCE, [{"type": "system", "cwd": str(work)}])

    claude = bundled_drivers()["claude"]
    assert claude.conversation_origin(REFERENCE) == str(work)


def test_the_hook_refuses_a_claude_conversation_recorded_outside_the_session(
    claude_home, tmp_path, hook_env
):
    """The whole point: a new claude conversation from another root is not claimed.

    Before this, the same event was stamped onto whichever session the environment
    named, because the origin came back None and None meant "go ahead".
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    elsewhere = tmp_path / "someone-elses-repo"
    elsewhere.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = _session(store, "ALPHA")
    hook_env(store, record)
    _transcript(
        claude_home, elsewhere, REFERENCE, [{"type": "system", "cwd": str(elsewhere)}]
    )

    assert _run_hook(store, record, REFERENCE, tmp_path) == 0

    assert store.read("status", record["id"]) is None
    updated = store.find_session(record["id"])
    assert "claude" not in updated.get("agents", {}).get("resume_ids", {})


def test_the_hook_claims_a_claude_conversation_recorded_in_the_session(
    claude_home, tmp_path, hook_env
):
    """The refusal must not cost a session its own conversations."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = _session(store, "ALPHA")
    hook_env(store, record)
    _transcript(
        claude_home, workspace, REFERENCE, [{"type": "system", "cwd": str(workspace)}]
    )

    assert _run_hook(store, record, REFERENCE, tmp_path) == 0

    status = store.read("status", record["id"])
    assert status["conversation_reference"] == REFERENCE
    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REFERENCE


def test_the_hook_claims_a_conversation_started_under_the_working_dir(
    claude_home, tmp_path, hook_env
):
    """A workspace can host a session rooted elsewhere; that root counts too."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = _session(store, "PROBE", working_dir=repo)
    hook_env(store, record)
    _transcript(claude_home, repo, REFERENCE, [{"type": "system", "cwd": str(repo)}])

    assert _run_hook(store, record, REFERENCE, tmp_path) == 0

    updated = store.find_session(record["id"])
    assert updated["agents"]["resume_ids"]["claude"] == REFERENCE


def test_the_hook_still_claims_when_the_origin_cannot_be_read(
    claude_home, tmp_path, hook_env
):
    """Unknown is not a verdict: no transcript on disk must not refuse the event.

    This is the branch every claude event used to take. It still has to behave the
    same way — the fix is that it is no longer the ONLY branch.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = _session(store, "SOLO")
    hook_env(store, record)

    assert _run_hook(store, record, OTHER_REFERENCE, tmp_path) == 0

    status = store.read("status", record["id"])
    assert status["conversation_reference"] == OTHER_REFERENCE


def test_an_established_owner_still_outranks_the_origin(claude_home, tmp_path, hook_env):
    """Ownership is checked before the origin and must stay that way.

    A conversation another live session owns is routed to that owner whatever its
    origin says, so an inherited identity cannot divert established activity.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    owner = _session(store, "OWNER")
    state = owner.setdefault("agents", {}).setdefault("resume_ids", {})
    state["claude"] = REFERENCE
    store.write("sessions", owner["id"], owner)
    impostor = _session(store, "IMPOSTOR")
    hook_env(store, impostor)
    _transcript(
        claude_home, elsewhere, REFERENCE, [{"type": "system", "cwd": str(elsewhere)}]
    )

    assert _run_hook(store, impostor, REFERENCE, tmp_path) == 0

    assert store.read("status", impostor["id"]) is None
    assert store.read("status", owner["id"])["conversation_reference"] == REFERENCE
