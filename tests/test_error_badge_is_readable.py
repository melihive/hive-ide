"""A borrowed pane is not a broken session, and the badge it draws can be read.

Two days after `worktree/gcloud-iam-remove` was taken away, the SECRETS session
on this fleet still carried the sidebar's `!`. What repair had recorded was:

    Warnings: pane_leased: plan pane is borrowed; live content preserved
              plan pane cwd no longer exists: ... (deleted)
    Errors:   pane_leased

Both halves of that are faults of this package, and they compound:

* `repair()` reads the lease FIRST, finds it alive, and decides to keep it -
  that is the warning. Then `_repair_deleted_cwds` respawned the very pane it
  had just decided to preserve, the lease check refused, and the refusal left
  the run as an exception: the rest of the repair was abandoned and the session
  was recorded broken for the condition the run chose to tolerate. Every later
  repair re-ran the same refusal, so `repair` could not clear what `repair`
  wrote. `restore_missing_panes` already `continue`s past a live lease; this
  path was the one that did not.
* The recorded error was the string `pane_leased` and nothing else.
  `LeaseError.__str__` is the code callers MATCH on; the sentence naming the
  holder and the remedy is in `payload["message"]`, written by
  `LeaseStore.refusal` for a human reader, and `errors.append(str(exc))` threw
  it away. The commonest holder by far is a monitor whose run has already
  finished, which is precisely what that sentence says.

And the badge had nowhere to be read from: both readers resolve their session
from `#{@hive_ide_session_id}`, a WINDOW option, so a flagged row in the sidebar
could only be read by first switching to that session.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from hive_ide import __version__
from hive_ide.drivers import bundled_drivers
from hive_ide.errors import HiveIdeError
from hive_ide.frame import Frame
from hive_ide.pane_lease import LeaseError, LeaseStore, process_start
from hive_ide.repair import SessionRepair
from hive_ide.store import StateStore


def _source() -> dict:
    return {"kind": "stable", "interpreter": sys.executable, "version": __version__}


@pytest.fixture
def repair(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="SECRETS",
        working_dir=workspace,
        source=_source(),
        driver=bundled_drivers()["claude"].resolve(
            name="SECRETS", working_dir=str(workspace), conversation_reference="ref-1"
        ),
    )
    frame = Frame(store, socket="hive-ide-test-never-started")
    return SessionRepair(store, frame), record, store


def _holding_lease(store, record) -> dict:
    """A lease this very process holds, so `alive()` is true without a fixture."""
    lease = {
        "schema_version": 1,
        "lease_id": "monitor-1",
        "token": "secret",
        "session_id": record["id"],
        "role": "plan",
        "pid": os.getpid(),
        "pid_start": process_start(os.getpid()),
        "owner": {"label": "release monitor"},
    }
    LeaseStore(store).write(lease)
    return lease


def _leased_refusal(store, record) -> LeaseError:
    return LeaseError(
        "pane_leased",
        lease=LeaseStore.summary(_holding_lease(store, record)),
        message=LeaseStore.refusal(_holding_lease(store, record)),
    )


# -- the refusal the run already decided to tolerate -----------------------


def test_a_borrowed_pane_is_a_warning_not_an_abandoned_run(repair, monkeypatch):
    """The regression: a live lease turned a deleted plan cwd into a dead run."""
    session, record, store = repair
    refusal = _leased_refusal(store, record)

    def refuse(self, rec, role, pane_id, **kwargs):
        raise refusal

    monkeypatch.setattr(Frame, "respawn_role_pane", refuse)
    log = {"actions": [], "warnings": [], "written": 0, "failed_logged": False}
    monkeypatch.setattr(SessionRepair, "_log", lambda *a, **k: None)

    rebuilt = session._repair_deleted_cwds(
        record,
        log,
        [{"role": "plan", "pane_id": "%5", "cwd": "/gone (deleted)"}],
        deferred=[],
    )

    assert rebuilt is False
    assert len(log["warnings"]) == 1
    warning = log["warnings"][0]
    assert "not respawned" in warning
    assert "pane_leased" in warning


def test_a_refusal_the_run_has_not_tolerated_still_fails_it(repair, monkeypatch):
    """Only `pane_leased` is swallowed. An unobservable window is still an error.

    The guard is narrow on purpose: `repair` warned about a LIVE LEASE and about
    nothing else, so a lease is the one refusal it has already answered for. A
    blanket `except LeaseError` here would have hidden `pane_unobservable`,
    which means repair could not see the window at all - the one condition where
    continuing is least safe.
    """
    session, record, store = repair

    def refuse(self, rec, role, pane_id, **kwargs):
        raise LeaseError(
            "pane_unobservable",
            status=503,
            message="Could not observe role panes; lease preserved.",
        )

    monkeypatch.setattr(Frame, "respawn_role_pane", refuse)
    monkeypatch.setattr(SessionRepair, "_log", lambda *a, **k: None)

    with pytest.raises(LeaseError):
        session._repair_deleted_cwds(
            record,
            {"actions": [], "warnings": [], "written": 0, "failed_logged": False},
            [{"role": "plan", "pane_id": "%5", "cwd": "/gone (deleted)"}],
            deferred=[],
        )


def test_a_pane_that_may_be_the_callers_own_keeps_its_own_warning(repair, monkeypatch):
    """The pre-existing refusal path is untouched: False is not an exception."""
    session, record, store = repair
    monkeypatch.setattr(Frame, "respawn_role_pane", lambda *a, **k: False)
    monkeypatch.setattr(SessionRepair, "_log", lambda *a, **k: None)
    log = {"actions": [], "warnings": [], "written": 0, "failed_logged": False}

    session._repair_deleted_cwds(
        record,
        log,
        [{"role": "plan", "pane_id": "%5", "cwd": "/gone (deleted)"}],
        deferred=[],
    )

    assert "may be the caller's own" in log["warnings"][0]
    assert log["actions"] == []


def test_a_respawn_that_works_is_still_reported_as_an_action(repair, monkeypatch):
    session, record, store = repair
    monkeypatch.setattr(Frame, "respawn_role_pane", lambda *a, **k: True)
    monkeypatch.setattr(SessionRepair, "_log", lambda *a, **k: None)
    log = {"actions": [], "warnings": [], "written": 0, "failed_logged": False}

    session._repair_deleted_cwds(
        record,
        log,
        [{"role": "plan", "pane_id": "%5", "cwd": "/gone (deleted)"}],
        deferred=[],
    )

    assert log["actions"] == ["plan pane: respawned (cwd was deleted)"]
    assert log["warnings"] == []


# -- what the recorded error says ------------------------------------------


def test_the_recorded_text_carries_the_sentence_a_person_can_act_on(repair):
    session, record, store = repair
    refusal = _leased_refusal(store, record)

    text = session._error_text(refusal)

    assert text.startswith("pane_leased"), "the matchable code stays in front"
    assert text != "pane_leased", "the sentence was dropped"
    assert LeaseStore.refusal(LeaseStore(store).read(record["id"])) in text


def test_an_ordinary_error_is_unchanged(repair):
    """No payload, nothing to add: the text is what it always was."""
    session, _record, _store = repair
    assert session._error_text(HiveIdeError("the window is gone")) == "the window is gone"


def test_a_payload_without_a_message_is_not_decorated(repair):
    session, _record, _store = repair
    assert session._error_text(LeaseError("pane_leased")) == "pane_leased"


# -- reading the badge from where it is drawn ------------------------------

import io
from contextlib import redirect_stdout
from types import SimpleNamespace

from hive_ide import optionsmodal as optionsmodal_module
from hive_ide.optionsmodal import IdeOptionsModal
from hive_ide.popup import _content_rows


def _flagged(tmp_path, *, with_error: bool):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True, parents=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="SECRETS", working_dir=workspace, source={}, driver={"id": "claude"}
    )
    if with_error:
        store.write(
            "errors",
            record["id"],
            {
                "schema_version": 1,
                "workspace_key": str(workspace),
                "session_id": record["id"],
                "component": "repair",
                "summary": "Session SECRETS needs repair",
                "detail": "Errors:\n- pane_leased: held by release monitor",
                "retryable": True,
                "recovery": "Run hive-ide repair.",
                "observed_at": "2026-12-16T17:01:10+00:00",
            },
        )
    return store, record


def test_the_row_exists_only_for_a_session_that_has_an_error(tmp_path):
    record = {"driver": {"id": "claude"}}
    assert IdeOptionsModal.ERROR_ACTION in IdeOptionsModal._actions(
        record, has_error=True
    )
    assert IdeOptionsModal.ERROR_ACTION not in IdeOptionsModal._actions(record)


def test_the_row_sits_in_front_of_the_repair_it_usually_asks_for(tmp_path):
    actions = [a for a, _l, _n in IdeOptionsModal._actions(
        {"driver": {"id": "claude"}}, has_error=True
    )]
    assert actions.index("error") == actions.index("repair") - 1


def test_the_modal_asks_the_store_about_the_row_it_was_opened_on(
    tmp_path, monkeypatch
):
    """The wiring, through `main` - the only place that reads the store.

    Threading a flag the production caller forgets to pass is a row that exists
    in tests and never on a screen, which is the exact failure this file's
    sibling comment in `_lines` records. So this drives `main` itself: a session
    WITH an error document must reach `_draw` with `has_error=True`.
    """
    store, record = _flagged(tmp_path, with_error=True)
    seen: list[bool] = []

    monkeypatch.setattr(
        IdeOptionsModal,
        "_draw",
        staticmethod(lambda *a, **kw: seen.append(bool(kw.get("has_error"))) or {}),
    )
    monkeypatch.setattr(
        IdeOptionsModal, "_getkey", staticmethod(lambda *a, **kw: "esc")
    )
    monkeypatch.setattr(
        optionsmodal_module,
        "termios",
        SimpleNamespace(
            tcgetattr=lambda fd: None, tcsetattr=lambda *a: None, TCSADRAIN=0
        ),
    )
    monkeypatch.setattr(
        optionsmodal_module, "tty", SimpleNamespace(setcbreak=lambda fd: None)
    )
    monkeypatch.setattr(
        sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0)
    )

    with redirect_stdout(io.StringIO()):
        rc = IdeOptionsModal.main(
            [
                "optionsmodal",
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(store.workspace_key),
                "--session-id",
                record["id"],
            ]
        )

    assert rc == 0
    assert seen == [True], "the modal drew without the error row"


def test_a_session_with_nothing_wrong_is_not_offered_the_row(tmp_path, monkeypatch):
    store, record = _flagged(tmp_path, with_error=False)
    seen: list[bool] = []

    monkeypatch.setattr(
        IdeOptionsModal,
        "_draw",
        staticmethod(lambda *a, **kw: seen.append(bool(kw.get("has_error"))) or {}),
    )
    monkeypatch.setattr(
        IdeOptionsModal, "_getkey", staticmethod(lambda *a, **kw: "esc")
    )
    monkeypatch.setattr(
        optionsmodal_module,
        "termios",
        SimpleNamespace(
            tcgetattr=lambda fd: None, tcsetattr=lambda *a: None, TCSADRAIN=0
        ),
    )
    monkeypatch.setattr(
        optionsmodal_module, "tty", SimpleNamespace(setcbreak=lambda fd: None)
    )
    monkeypatch.setattr(
        sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0)
    )

    with redirect_stdout(io.StringIO()):
        IdeOptionsModal.main(
            [
                "optionsmodal",
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(store.workspace_key),
                "--session-id",
                record["id"],
            ]
        )

    assert seen == [False]


def test_the_row_opens_the_error_of_that_session_not_of_this_window(
    tmp_path, monkeypatch
):
    """`_popup` carries the ROW's session id.

    `prefix + x` cannot: its binding passes `#{@hive_ide_session_id}`, a window
    option, so it always reads the session the client is looking at. The modal is
    opened by right-clicking a sidebar row, so it is the one reader that can be
    pointed at a session the client is NOT on - which is every flagged row in the
    list.
    """
    store, record = _flagged(tmp_path, with_error=True)
    opened: list[tuple] = []

    monkeypatch.setattr(
        IdeOptionsModal,
        "_popup",
        staticmethod(lambda sd, repo, sid, kind: opened.append((sid, kind)) or 0),
    )
    monkeypatch.setattr(
        IdeOptionsModal,
        "_draw",
        staticmethod(lambda *a, **kw: {}),
    )
    keys = iter(["enter"])
    monkeypatch.setattr(
        IdeOptionsModal, "_getkey", staticmethod(lambda *a, **kw: next(keys))
    )
    monkeypatch.setattr(
        IdeOptionsModal,
        "_actions",
        staticmethod(lambda record, **kw: [IdeOptionsModal.ERROR_ACTION]),
    )
    monkeypatch.setattr(
        optionsmodal_module,
        "termios",
        SimpleNamespace(
            tcgetattr=lambda fd: None, tcsetattr=lambda *a: None, TCSADRAIN=0
        ),
    )
    monkeypatch.setattr(
        optionsmodal_module, "tty", SimpleNamespace(setcbreak=lambda fd: None)
    )
    monkeypatch.setattr(
        sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0)
    )

    with redirect_stdout(io.StringIO()):
        IdeOptionsModal.main(
            [
                "optionsmodal",
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(store.workspace_key),
                "--session-id",
                record["id"],
            ]
        )

    assert opened == [(record["id"], "error")]


def test_the_popup_is_measured_with_the_row_it_will_draw(tmp_path):
    """The sizing hint renders the same lines; omitting the row clips the top."""
    store, record = _flagged(tmp_path, with_error=True)
    args = SimpleNamespace(
        state_home=str(store.home),
        workspace_key=str(store.workspace_key),
        session_id=record["id"],
    )
    flagged = _content_rows("options", args, None)

    clean_store, clean_record = _flagged(tmp_path / "clean", with_error=False)
    clean = _content_rows(
        "options",
        SimpleNamespace(
            state_home=str(clean_store.home),
            workspace_key=str(clean_store.workspace_key),
            session_id=clean_record["id"],
        ),
        None,
    )

    assert flagged == clean + 1


def test_a_run_that_fails_records_the_sentence_not_the_token(repair, monkeypatch):
    """End to end on the document the sidebar reads its `!` from.

    This is the path that wrote `Errors:\\n- pane_leased` and nothing else. What
    reaches the store has to be what a person can act on, because the error modal
    prints `detail` verbatim and there is nowhere else for them to look.
    """
    session, record, store = repair
    refusal = _leased_refusal(store, record)

    monkeypatch.setattr(Frame, "windows", lambda self: {})
    monkeypatch.setattr(SessionRepair, "_agent_env_warnings", lambda s, r: ([], True))
    monkeypatch.setattr(SessionRepair, "_has_live_shell_agent", lambda s, r: False)
    monkeypatch.setattr(SessionRepair, "_shell_agent_pane", lambda s, r: None)
    monkeypatch.setattr(SessionRepair, "_log", lambda *a, **k: None)

    def refuse(self, rec, **kwargs):
        raise refusal

    monkeypatch.setattr(Frame, "ensure", refuse)

    result = session.repair(record)

    assert result["ok"] is False
    recorded = store.read("errors", record["id"])
    assert recorded is not None, "the run failed and recorded nothing"
    assert "pane_leased" in recorded["detail"]
    assert LeaseStore.refusal(LeaseStore(store).read(record["id"])) in recorded["detail"]


def test_the_rename_overlay_keeps_the_same_rows_underneath(tmp_path, monkeypatch):
    """The overlay redraws the list; dropping the row there shifts every index."""
    seen: list[bool] = []
    monkeypatch.setattr(
        IdeOptionsModal,
        "_draw",
        staticmethod(lambda *a, **kw: seen.append(bool(kw.get("has_error"))) or {}),
    )
    monkeypatch.setattr(
        IdeOptionsModal, "_getkey", staticmethod(lambda *a, **kw: "esc")
    )

    assert (
        IdeOptionsModal._rename_prompt(
            0, {"driver": {"id": "claude"}, "name": "X"}, "/repo", 0, has_error=True
        )
        is None
    )
    assert seen == [True]


def test_the_overlay_is_told_what_the_list_underneath_it_has(tmp_path, monkeypatch):
    """The wiring for the overlay, not just its parameter.

    `_rename_prompt` redraws the whole list under its prompt. Called with a
    different answer than the loop draws with, it renders a shorter list while
    `sel` still points into the longer one, so the highlight sits on the wrong
    row at the moment a person is typing a new name.
    """
    store, record = _flagged(tmp_path, with_error=True)
    seen: list[bool] = []

    monkeypatch.setattr(IdeOptionsModal, "_draw", staticmethod(lambda *a, **kw: {}))
    monkeypatch.setattr(
        IdeOptionsModal,
        "_actions",
        staticmethod(lambda record, **kw: [("rename", "rename", "")]),
    )
    monkeypatch.setattr(IdeOptionsModal, "_getkey", staticmethod(lambda *a, **kw: "enter"))
    monkeypatch.setattr(
        IdeOptionsModal,
        "_rename_prompt",
        staticmethod(
            lambda fd, rec, repo, sel, **kw: seen.append(bool(kw.get("has_error")))
            or ("NEW", False)
        ),
    )
    monkeypatch.setattr(
        IdeOptionsModal, "_command", staticmethod(lambda *a, **kw: (True, ""))
    )
    monkeypatch.setattr(
        optionsmodal_module,
        "termios",
        SimpleNamespace(
            tcgetattr=lambda fd: None, tcsetattr=lambda *a: None, TCSADRAIN=0
        ),
    )
    monkeypatch.setattr(
        optionsmodal_module, "tty", SimpleNamespace(setcbreak=lambda fd: None)
    )
    monkeypatch.setattr(
        sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0)
    )

    with redirect_stdout(io.StringIO()):
        IdeOptionsModal.main(
            [
                "optionsmodal",
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(store.workspace_key),
                "--session-id",
                record["id"],
            ]
        )

    assert seen == [True]


# -- what the review found, once the row existed ---------------------------
#
# Codex, reviewing the committed change set. The row is conditional and the
# condition can change while the modal is open, which is a kind of list this
# menu never had before.


def _fake_terminal(monkeypatch):
    monkeypatch.setattr(
        optionsmodal_module,
        "termios",
        SimpleNamespace(
            tcgetattr=lambda fd: None, tcsetattr=lambda *a: None, TCSADRAIN=0
        ),
    )
    monkeypatch.setattr(
        optionsmodal_module, "tty", SimpleNamespace(setcbreak=lambda fd: None)
    )
    monkeypatch.setattr(
        sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 0)
    )


def _run_modal(store, record):
    with redirect_stdout(io.StringIO()):
        return IdeOptionsModal.main(
            [
                "optionsmodal",
                "--state-home",
                str(store.home),
                "--workspace-key",
                str(store.workspace_key),
                "--session-id",
                record["id"],
            ]
        )


def test_enter_runs_the_row_that_is_highlighted_even_as_the_list_shrinks(
    tmp_path, monkeypatch
):
    """The row drawn and the row dispatched must be the same one.

    The loop drew with the previous index and clamped it AFTERWARDS. Clear the
    error while the cursor is on the last row and the draw highlighted nothing -
    the index was past the end - while the clamp then pointed Enter at the last
    action, `archive`, which closes the live window. Reproduced by Codex.
    """
    store, record = _flagged(tmp_path, with_error=True)
    drawn: list[int] = []
    ran: list[str] = []

    def draw(rec, repo, sel, *a, **kw):
        drawn.append(sel)
        # What the PERSON is about to act on, resolved by the same list the
        # dispatch will use. Clearing here is the race, exactly as a `repair`
        # row finishing between keystrokes would.
        store.delete("errors", record["id"])
        return {}

    monkeypatch.setattr(IdeOptionsModal, "_draw", staticmethod(draw))
    keys = iter(["down", "enter"])
    monkeypatch.setattr(
        IdeOptionsModal, "_getkey", staticmethod(lambda *a, **kw: next(keys))
    )
    monkeypatch.setattr(
        IdeOptionsModal,
        "_command",
        staticmethod(lambda sd, sid, action, **kw: ran.append(action) or (True, "")),
    )
    monkeypatch.setattr(
        IdeOptionsModal, "_popup", staticmethod(lambda *a, **kw: ran.append(a[-1]) or 0)
    )
    _fake_terminal(monkeypatch)

    _run_modal(store, record)

    highlighted = IdeOptionsModal._actions(record, has_error=False)[drawn[-1]][0]
    assert ran == [highlighted], (
        f"drew {highlighted!r} highlighted and ran {ran!r}"
    )
    assert "archive" not in ran


def test_the_cursor_stays_on_its_row_when_a_row_above_it_goes(tmp_path, monkeypatch):
    """Resolved by action, not by index: the row under the cursor is the one
    that stays under it, even though every index below the removed row moved."""
    store, record = _flagged(tmp_path, with_error=True)
    with_row = [a for a, _l, _n in IdeOptionsModal._actions(record, has_error=True)]
    target = "repair"
    drawn: list[int] = []
    cleared = {"done": False}

    def draw(rec, repo, sel, *a, **kw):
        drawn.append(sel)
        if len(drawn) == with_row.index(target) + 1:
            store.delete("errors", record["id"])
            cleared["done"] = True
        return {}

    monkeypatch.setattr(IdeOptionsModal, "_draw", staticmethod(draw))
    # Walk down to `repair`; the clear lands during that draw, so one more
    # harmless keystroke forces the redraw that has to resolve the cursor.
    keys = iter(["down"] * with_row.index(target) + ["other", "esc"])
    monkeypatch.setattr(
        IdeOptionsModal, "_getkey", staticmethod(lambda *a, **kw: next(keys))
    )
    _fake_terminal(monkeypatch)

    _run_modal(store, record)

    assert cleared["done"], "the test never cleared the error"
    without_row = [a for a, _l, _n in IdeOptionsModal._actions(record, has_error=False)]
    assert without_row[drawn[-1]] == target


def test_an_unreadable_error_document_does_not_take_the_menu_with_it(
    tmp_path, monkeypatch
):
    """`store.read` raises on invalid JSON, and this question precedes the draw.

    Before the guard, one corrupt document exited the modal entirely - no chat,
    no rename, no repair - for a session whose only fault was the document that
    says something is wrong with it.
    """
    store, record = _flagged(tmp_path, with_error=True)
    store.path("errors", record["id"]).write_text("{not json", encoding="utf-8")
    seen: list[bool] = []

    monkeypatch.setattr(
        IdeOptionsModal,
        "_draw",
        staticmethod(lambda *a, **kw: seen.append(bool(kw.get("has_error"))) or {}),
    )
    monkeypatch.setattr(
        IdeOptionsModal, "_getkey", staticmethod(lambda *a, **kw: "esc")
    )
    _fake_terminal(monkeypatch)

    assert _run_modal(store, record) == 0
    assert seen == [False], "an unreadable document is not a verdict either way"


def test_the_second_popup_waits_for_the_first_to_close(tmp_path, monkeypatch):
    """A `display-popup` that arrives while the options popup is still up is
    answered with success and no popup, so the row looks like it did nothing.
    The `plan-popup` row already carries this delay; `_popup` did not."""
    fired: list[list[str]] = []
    monkeypatch.setattr(
        optionsmodal_module.TmuxCommand,
        "fire",
        staticmethod(lambda args, **kw: fired.append(list(args)) or 0),
    )

    IdeOptionsModal._popup(tmp_path, "/repo", "sess-1", "error")

    assert fired and fired[0][:2] == ["run-shell", "-b"]
    assert fired[0][2].startswith("sleep 0.05; ")
    assert "errormodal" in fired[0][2] or "popup" in fired[0][2]


def test_a_hostile_owner_label_cannot_rewrite_the_diagnostic(repair, monkeypatch):
    """The sentence interpolates a label its holder supplies, and the error
    modal prints the stored detail straight to a terminal."""
    session, record, store = repair
    hostile = LeaseError(
        "pane_leased",
        lease={"lease_id": "x"},
        message="held by \x1b[2J\x07nothing to see here\nrun: hive-ide repair",
    )

    text = session._error_text(hostile)

    assert "\x1b" not in text and "\x07" not in text
    assert "nothing to see here" in text
    # The detail is written to be read as lines, and the modal prints it as
    # such: stripping the controls must not strip the shape with them.
    assert "\nrun: hive-ide repair" in text


def test_the_sidebar_right_click_sizes_the_popup_by_its_content(
    tmp_path, monkeypatch
):
    """The entry point the row exists for was the one sized by percentage.

    `prefix + o` goes through `popup.py`, which measures the menu; the sidebar's
    right-click opened `optionsmodal` directly at a flat 58%. On a 120x30 client
    that is 17 rows for a menu wanting more than 20, and the fit drops the
    MIDDLE of the list - which is where `read error` sits.
    """
    from hive_ide import sidebar as sidebar_module

    store, record = _flagged(tmp_path, with_error=True)
    fired: list[list[str]] = []
    monkeypatch.setattr(
        sidebar_module.TmuxCommand,
        "fire",
        staticmethod(lambda args, **kw: fired.append(list(args)) or 0),
    )
    monkeypatch.setattr(
        "hive_ide.popup._client_size", lambda socket="": (120, 30)
    )

    sidebar_module.IdeSidebar._launch_options_modal(
        store.home, str(store.workspace_key), record["id"]
    )

    assert fired, "the right-click opened nothing"
    opened = fired[0]
    height = opened[opened.index("-h") + 1]
    assert not height.endswith("%"), f"sized by percentage again: {height}"
    assert int(height) > 17, (
        f"{height} rows is the flat 58% this fix replaced, and the menu wants more"
    )
