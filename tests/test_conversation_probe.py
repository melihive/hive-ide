"""Three-state conversation checks: exists, confirmed gone, and unknown."""

import contextlib
import os
from pathlib import Path

import pytest

from hive_ide.drivers import bundled_drivers

REF = "01e5e081-63f1-4c38-a6c2-644acd2f655a"
WORKDIR = "/work/acme/app"
SLUG = "-work-acme-app"


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return tmp_path


def _claude(reference: str = REF, working_dir: str = WORKDIR):
    return bundled_drivers()["claude"].conversation_exists(reference, working_dir)


def _codex(reference: str = REF):
    return bundled_drivers()["codex"].conversation_exists(reference, WORKDIR)


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")


def test_claude_transcript_in_the_working_dir_project_exists(home):
    _touch(home / ".claude/projects" / SLUG / f"{REF}.jsonl")
    assert _claude() is True


def test_claude_missing_transcript_in_a_readable_store_is_gone(home):
    _touch(home / ".claude/projects" / SLUG / "other.jsonl")
    assert _claude() is False


def test_claude_without_a_store_is_unknown(home):
    assert _claude() is None


def test_claude_transcript_under_another_project_exists(home):
    # `claude --resume <id>` finds a transcript from any working dir.
    _touch(home / ".claude/projects/-work-elsewhere" / f"{REF}.jsonl")
    assert _claude() is True


def test_claude_non_uuid_reference_is_unknown(home):
    (home / ".claude/projects").mkdir(parents=True)
    assert _claude("../../etc/passwd") is None


def test_claude_honours_claude_config_dir(home, monkeypatch):
    custom = home / "custom-claude"
    _touch(custom / "projects" / SLUG / f"{REF}.jsonl")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
    assert _claude() is True


def test_claude_unreadable_store_is_unknown(home):
    """No longer a monkeypatched `glob`: the store itself is unreadable, which
    is the condition the probe has to survive, and a real one can be made."""
    store = home / ".claude/projects"
    store.mkdir(parents=True)
    if os.geteuid() == 0:
        pytest.skip("root can read a directory with mode 000")
    with unreadable(store):
        assert _claude() is None


def test_codex_rollout_exists(home):
    _touch(home / f".codex/sessions/2026/09/22/rollout-2026-09-22T13-38-52-{REF}.jsonl")
    assert _codex() is True


def test_codex_missing_rollout_in_a_readable_store_is_gone(home):
    _touch(home / ".codex/sessions/2026/09/22/rollout-2026-09-22T13-38-52-other.jsonl")
    assert _codex() is False


def test_codex_without_a_store_is_unknown(home):
    assert _codex() is None


def test_codex_archived_rollout_is_unknown_not_gone(home):
    (home / ".codex/sessions").mkdir(parents=True)
    _touch(home / f".codex/archived_sessions/rollout-2025-09-23T15-47-13-{REF}.jsonl")
    assert _codex() is None


def test_codex_session_name_reference_is_unknown(home):
    (home / ".codex/sessions").mkdir(parents=True)
    assert _codex("my named session") is None


def test_codex_honours_codex_home(home, monkeypatch):
    custom = home / "custom-codex"
    _touch(custom / f"sessions/2026/09/22/rollout-x-{REF}.jsonl")
    monkeypatch.setenv("CODEX_HOME", str(custom))
    assert _codex() is True


def test_drivers_without_a_probe_are_unknown(home):
    drivers = bundled_drivers()
    assert drivers["term"].conversation_exists(REF, WORKDIR) is None
    assert drivers["antigravity"].conversation_exists(REF, WORKDIR) is None


# -- a probe that could not look everywhere answers UNKNOWN, never GONE ------------

#: `Path.glob` reports an unreadable directory as an empty one: it yields nothing
#: and raises nothing, and `Path.exists()` on a file inside one returns False.
#: Measured here before the fix — so a transcript sitting in a project directory
#: the probing user cannot open read as GONE, and GONE is the one answer that
#: authorizes FORGETTING a session's conversation.
only_as_a_user_who_cannot_read_it = pytest.mark.skipif(
    os.geteuid() == 0, reason="root can read a directory with mode 000"
)


@contextlib.contextmanager
def unreadable(path: Path):
    was = path.stat().st_mode
    os.chmod(path, 0o000)
    try:
        yield
    finally:
        os.chmod(path, was)


@only_as_a_user_who_cannot_read_it
def test_claude_a_project_dir_it_cannot_read_is_unknown_not_gone(home):
    _touch(home / ".claude/projects" / SLUG / f"{REF}.jsonl")
    with unreadable(home / ".claude/projects" / SLUG):
        assert _claude() is None


@only_as_a_user_who_cannot_read_it
def test_claude_a_readable_hit_beats_an_unreadable_sibling(home):
    _touch(home / ".claude/projects/-work-elsewhere" / f"{REF}.jsonl")
    (home / ".claude/projects" / SLUG).mkdir(parents=True)
    with unreadable(home / ".claude/projects" / SLUG):
        assert _claude() is True


def test_claude_a_stray_file_in_the_store_is_not_a_blind_spot(home):
    """The control for the one above: only a directory it could not LIST is a
    blind spot. A file where a project directory would be is simply not one."""
    _touch(home / ".claude/projects" / SLUG / "other.jsonl")
    (home / ".claude/projects/stray.txt").write_text("", encoding="utf-8")
    assert _claude() is False


@only_as_a_user_who_cannot_read_it
def test_codex_a_day_dir_it_cannot_read_is_unknown_not_gone(home):
    day = home / ".codex/sessions/2026/09/22"
    _touch(day / f"rollout-2026-09-22T13-38-52-{REF}.jsonl")
    with unreadable(day):
        assert _codex() is None


@only_as_a_user_who_cannot_read_it
def test_codex_a_month_dir_it_cannot_read_is_unknown_not_gone(home):
    month = home / ".codex/sessions/2026/09"
    _touch(month / f"22/rollout-2026-09-22T13-38-52-{REF}.jsonl")
    with unreadable(month):
        assert _codex() is None


@only_as_a_user_who_cannot_read_it
def test_codex_an_archive_it_cannot_read_is_unknown_not_gone(home):
    """The archive decides between ARCHIVED-with-a-remedy and GONE, so being
    unable to read it is the same kind of blindness."""
    _touch(home / ".codex/sessions/2026/09/22/rollout-2026-09-22T13-38-52-other.jsonl")
    archive = home / ".codex/archived_sessions"
    _touch(archive / f"rollout-2025-09-23T15-47-13-{REF}.jsonl")
    with unreadable(archive):
        assert _codex() is None


@only_as_a_user_who_cannot_read_it
def test_claude_a_project_dir_that_denies_listing_still_answers_by_name(home):
    """Review finding 1: the lookup is a stat of the exact filename, which is
    what `claude` itself does — so a directory that permits access by name while
    denying a listing still answers, and (the case that cannot be made on this
    filesystem) a case-insensitive volume still resolves the id to its
    transcript. Comparing names from a listing made both read as GONE."""
    project = home / ".claude/projects" / SLUG
    _touch(project / f"{REF}.jsonl")
    os.chmod(project, 0o311)          # --x for the owner: traversable, unlistable
    try:
        assert _claude() is True
    finally:
        os.chmod(project, 0o700)


@only_as_a_user_who_cannot_read_it
def test_claude_an_unstattable_symlink_does_not_hide_a_readable_match(home):
    """Review finding 2: `is_dir()` follows symlinks, and stat'ing one whose
    target sits behind an unreadable parent RAISES — which aborted the whole
    walk, so a transcript in a readable sibling went unseen and the probe
    answered UNKNOWN (and for codex, skipped the archive check)."""
    _touch(home / ".claude/projects/-work-elsewhere" / f"{REF}.jsonl")
    hidden = home / "hidden"
    (hidden / "project").mkdir(parents=True)
    (home / ".claude/projects/link").symlink_to(hidden / "project")
    with unreadable(hidden):
        assert _claude() is True


@only_as_a_user_who_cannot_read_it
def test_claude_an_unstattable_symlink_with_no_match_is_unknown(home):
    """The other half: with nothing to find, that link is a blind spot — the
    probe must neither raise nor call it GONE."""
    (home / ".claude/projects" / SLUG).mkdir(parents=True)
    hidden = home / "hidden"
    (hidden / "project").mkdir(parents=True)
    (home / ".claude/projects/link").symlink_to(hidden / "project")
    with unreadable(hidden):
        assert _claude() is None


def test_codex_a_rollout_without_a_timestamp_is_not_this_conversation(home):
    """Review finding 4: in `rollout-<id>.jsonl` one hyphen satisfied both the
    prefix and the suffix test, so the probe claimed EXISTS for a filename the
    `rollout-*-<id>.jsonl` glob in `codex_origin` rejects. The two lookups now
    use one pattern."""
    _touch(home / f".codex/sessions/2026/09/22/rollout-{REF}.jsonl")
    assert _codex() is False
