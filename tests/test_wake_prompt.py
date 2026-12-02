"""`wake`: resume a SLEEPING session's conversation with a one-shot prompt.

Sleeping is the session's own `sleep.state == "sleeping"`, the state `sleep`
writes and the sidebar marks 💤. The prompt rides the driver's resume argv through
the ordinary launch paths (`build` with no window, `respawn_agent` with one) —
never typed — and is consumed by that launch. tmux is faked: these tests read the
exact command each pane would have been given, and nothing real is launched.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys

import pytest

from hive_ide.agents import AgentResumeState
from hive_ide.cli import main
from hive_ide.drivers import bundled_drivers
from hive_ide.frame import Frame
from hive_ide.store import StateStore


PROMPT = "Relay → probe (you): reply from workstation in #ops. Run ./hive relay read"
REFERENCE = "0b1c2d3e-4f50-4617-8293-a4b5c6d7e8f9"


class FakeTmux:
    """Answers just enough of tmux for `build`/`respawn_agent`, recording every
    pane command it is handed."""

    def __init__(self, *, window: bool = False, fail_split: bool = False):
        self.server_path: str | None = "/server/bin:/usr/bin"
        self.pane_output = ""
        self.exists = window
        self.windows: dict[str, str] = {}
        self.window = window
        self.fail_split = fail_split
        self.calls: list[list[str]] = []

    def launches(self) -> list[str]:
        return [
            call[-1]
            for call in self.calls
            if call and call[0] in ("split-window", "respawn-pane")
        ]

    def __call__(self, _frame, args, **_kwargs):
        args = list(args)
        self.calls.append(args)

        def reply(stdout: str = "", code: int = 0):
            return subprocess.CompletedProcess(["tmux", *args], code, stdout, "")

        verb = args[0]
        if verb == "has-session":
            return reply(code=0 if self.exists else 1)
        if verb == "list-windows":
            return reply("".join(f"{sid}\t{wid}\n" for sid, wid in self.windows.items()))
        if verb == "list-panes" and "#{@hive_ide_pane}\t#{pane_id}" in args:
            return reply("sidebar\t%1\nagent\t%2\nplan\t%3\n")
        if verb in ("new-session", "new-window"):
            self.exists = True
            return reply("@9\n")
        if verb == "split-window" and self.fail_split:
            return subprocess.CompletedProcess(args, 1, "", "no space for new pane")
        if verb == "display-message":
            return reply(code=1)
        if verb == "show-environment":
            if self.server_path is None:
                return subprocess.CompletedProcess(args, 1, "", "unknown variable: PATH")
            return reply(f"PATH={self.server_path}\n")
        if verb == "capture-pane":
            return reply(self.pane_output)
        return reply()

    def launch_path(self) -> str:
        agent = [c for c in self.calls if c[0] in ("split-window", "respawn-pane")
                 and "HIVE_IDE_PANE_ROLE=agent" in c]
        assert len(agent) == 1, agent
        call = agent[0]
        # The PATH rides the pane command (`env PATH=… sh -c …`), never `-e`,
        # which tmux overrides for an unattached client.
        assert not any(a.startswith("PATH=") for a in call[:-5]), call
        assert call[-5].endswith("env") and call[-3:-1] == ["sh", "-c"], call
        return call[-4].removeprefix("PATH=")


def _base(tmp_path) -> list[str]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return [
        "--state-home", str(tmp_path / "state"),
        "--workspace-key", str(workspace),
    ]


def _session(tmp_path, driver_id: str, *, reference: str | None = REFERENCE) -> tuple[StateStore, dict]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S",
        working_dir=workspace,
        source={"kind": "stable", "interpreter": sys.executable, "version": "test"},
        driver=bundled_drivers()[driver_id].resolve(
            name="S", working_dir=str(workspace), conversation_reference=reference
        ),
    )
    return store, record


@pytest.fixture
def tmux(monkeypatch):
    fake = FakeTmux()
    monkeypatch.setattr(Frame, "tmux", lambda self, args, **kw: fake(self, args, **kw))
    # Not under test, and each reaches outside the test: the guard probes the
    # driver's real transcript store, the source refresh spawns an interpreter.
    monkeypatch.setattr("hive_ide.frame.ConversationGuard.check", lambda *a, **k: None)
    monkeypatch.setattr(Frame, "_refresh_source_if_needed", lambda *a, **k: None)
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    # The launch check polls for up to 2 s; one look is enough against a fake.
    monkeypatch.setattr(Frame, "LAUNCH_SETTLE_SECONDS", 0.0)
    return fake


def _sleep(tmp_path, record) -> None:
    assert main([*_base(tmp_path), "sleep", f"--session-id={record['id']}",
                 "--tmux-socket=test-wake"]) == 0


def _wake(tmp_path, capsys, session_id: str, prompt: str = PROMPT) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*_base(tmp_path), "wake", f"--session={session_id}",
                 f"--prompt={prompt}", "--tmux-socket=test-wake"])
    return code, json.loads(capsys.readouterr().out)


def _resume_argv(driver_id: str, record: dict) -> list[str]:
    argv = list(record["driver"]["launch_argv"])
    if driver_id == "claude":
        assert argv[:3] == ["claude", "--resume", REFERENCE]
    else:
        assert argv[:2] == ["codex", "resume"]
        assert "--no-daemon" in argv
        assert REFERENCE in argv
    return argv


@pytest.mark.parametrize("driver_id", ["claude", "codex"])
@pytest.mark.parametrize("window", [False, True], ids=["no-window", "sleeping-window"])
def test_a_sleeping_session_wakes_resuming_with_the_prompt(
    tmp_path, capsys, tmux, driver_id, window
):
    store, record = _session(tmp_path, driver_id)
    _sleep(tmp_path, record)
    if window:
        tmux.exists = True
        tmux.windows[record["id"]] = "@4"
    tmux.calls.clear()

    code, out = _wake(tmp_path, capsys, record["id"])

    assert (code, out) == (0, {"ok": True, "woke": True, "session": record["id"]})
    expected = shlex.join([*_resume_argv(driver_id, record), PROMPT])
    agent = [command for command in tmux.launches() if expected in command]
    assert len(agent) == 1, tmux.launches()
    verb = "respawn-pane" if window else "split-window"
    assert any(call[0] == verb and call[-1] == agent[0] for call in tmux.calls)
    assert not any(call[0] == "send-keys" for call in tmux.calls)   # never typed
    fresh = store.find_session(record["id"])
    assert "sleep" not in fresh
    assert "launch_prompt" not in fresh
    assert store.read("status", record["id"]) is None


@pytest.mark.parametrize("driver_id", ["claude", "codex"])
def test_the_prompt_is_one_shot(tmp_path, capsys, tmux, driver_id):
    store, record = _session(tmp_path, driver_id)
    _sleep(tmp_path, record)
    assert _wake(tmp_path, capsys, record["id"])[0] == 0
    fresh = store.find_session(record["id"])
    # A later relaunch of the same record (a rebuild, a `chat` respawn) resumes
    # without repeating the prompt.
    assert PROMPT not in Frame._agent_command(fresh)
    assert shlex.join(_resume_argv(driver_id, fresh)) in Frame._agent_command(fresh)


def test_a_session_that_is_not_sleeping_is_refused_and_nothing_launches(
    tmp_path, capsys, tmux
):
    store, record = _session(tmp_path, "claude")
    before = store.find_session(record["id"])
    tmux.calls.clear()
    code, out = _wake(tmp_path, capsys, record["id"])
    assert (code, out) == (2, {"ok": False, "woke": False, "reason": "not_sleeping"})
    assert tmux.calls == []
    assert store.find_session(record["id"]) == before


@pytest.mark.parametrize(
    "prompt",
    ["", "  padded  ", "--yolo", "esc \x1b[2J", "x" * 4001],
    ids=["empty", "padded", "option", "control", "long"],
)
def test_a_bad_prompt_is_refused_before_anything_changes(tmp_path, capsys, tmux, prompt):
    store, record = _session(tmp_path, "codex")
    _sleep(tmp_path, record)
    before = store.find_session(record["id"])
    status = store.read("status", record["id"])
    tmux.calls.clear()
    code, out = _wake(tmp_path, capsys, record["id"], prompt)
    assert code == 2
    assert out["reason"] == "bad_prompt" and out["ok"] is False and out["woke"] is False
    assert tmux.calls == []
    assert store.find_session(record["id"]) == before
    assert store.read("status", record["id"]) == status


def test_an_unknown_session_is_refused(tmp_path, capsys, tmux):
    code, out = _wake(tmp_path, capsys, "no-such-session")
    assert (code, out["reason"]) == (2, "unknown_session")


def test_a_driver_that_takes_no_prompt_is_refused(tmp_path, capsys, tmux):
    store, record = _session(tmp_path, "antigravity")
    _sleep(tmp_path, record)
    tmux.calls.clear()
    code, out = _wake(tmp_path, capsys, record["id"])
    assert (code, out["reason"]) == (2, "driver_unsupported")
    assert tmux.calls == []


def test_a_session_with_no_conversation_is_not_started_fresh(tmp_path, capsys, tmux):
    store, record = _session(tmp_path, "claude", reference=None)
    _sleep(tmp_path, record)
    tmux.calls.clear()
    code, out = _wake(tmp_path, capsys, record["id"])
    assert (code, out["reason"]) == (1, "no_conversation")
    assert tmux.launches() == []
    assert Frame._is_sleeping(store.find_session(record["id"]))


def test_a_failed_launch_puts_the_session_back_to_sleep(tmp_path, capsys, tmux):
    store, record = _session(tmp_path, "claude")
    _sleep(tmp_path, record)
    tmux.fail_split = True
    code, out = _wake(tmp_path, capsys, record["id"])
    assert (code, out["reason"], out["woke"]) == (1, "launch_failed", False)
    fresh = store.find_session(record["id"])
    assert Frame._is_sleeping(fresh)
    assert "launch_prompt" not in fresh
    assert store.read("status", record["id"])["state"] == "sleeping"


def test_building_a_sleeping_window_keeps_an_undelivered_launch_prompt(tmp_path, tmux):
    store, record = _session(tmp_path, "codex")
    record["sleep"] = {"state": "sleeping", "slept_at": "2026-10-23T00:00:00Z"}
    record["launch_prompt"] = PROMPT
    store.write("sessions", record["id"], record)
    Frame(store, socket="test-wake").build(record)
    assert PROMPT not in "".join(tmux.launches())          # the sleeping shell
    assert store.find_session(record["id"])["launch_prompt"] == PROMPT


def test_wake_is_a_workspace_mutation_and_a_capability(capsys):
    from hive_ide.cli import WORKSPACE_MUTATIONS

    assert "wake" in WORKSPACE_MUTATIONS
    assert main(["capabilities"]) == 0
    assert "wake-prompt" in json.loads(capsys.readouterr().out)["features"]


@pytest.mark.parametrize("window", [False, True], ids=["no-window", "sleeping-window"])
def test_a_driver_launch_carries_the_tmux_server_path(tmp_path, capsys, tmux, window):
    # A daemon's client PATH lacks ~/.local/bin, where `claude` lives; the pane
    # must get the server's PATH instead, or it exits 127.
    store, record = _session(tmp_path, "claude")
    _sleep(tmp_path, record)
    if window:
        tmux.exists = True
        tmux.windows[record["id"]] = "@4"
    tmux.calls.clear()
    assert _wake(tmp_path, capsys, record["id"])[0] == 0
    assert tmux.launch_path().startswith("/server/bin:/usr/bin")


def test_without_a_server_path_the_client_path_gets_the_user_bin_dirs(
    tmp_path, capsys, tmux, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".npmrc").write_text("prefix=~/.npm-global\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("PIPX_BIN_DIR", "/pipx/bin")
    monkeypatch.delenv("NPM_CONFIG_PREFIX", raising=False)
    monkeypatch.delenv("PNPM_HOME", raising=False)
    tmux.server_path = None
    store, record = _session(tmp_path, "claude")
    _sleep(tmp_path, record)
    tmux.calls.clear()
    assert _wake(tmp_path, capsys, record["id"])[0] == 0
    assert tmux.launch_path().split(":") == [
        str(home / ".local" / "bin"), "/pipx/bin", str(home / ".npm-global" / "bin"),
        "/usr/bin", "/bin",
    ]


@pytest.mark.parametrize("window", [False, True], ids=["no-window", "sleeping-window"])
def test_a_driver_that_exits_at_launch_is_launch_failed_and_sleeps_again(
    tmp_path, capsys, tmux, window
):
    store, record = _session(tmp_path, "claude")
    _sleep(tmp_path, record)
    if window:
        tmux.exists = True
        tmux.windows[record["id"]] = "@4"
    tmux.pane_output = (
        "sh: claude: command not found\n\nhive-ide: driver command failed with exit 127\n$ "
    )
    code, out = _wake(tmp_path, capsys, record["id"])
    assert (code, out["reason"], out["woke"]) == (1, "launch_failed", False)
    assert "exit 127" in out["detail"]
    fresh = store.find_session(record["id"])
    assert Frame._is_sleeping(fresh)
    assert "launch_prompt" not in fresh
    assert store.read("status", record["id"])["state"] == "sleeping"


def test_the_launch_check_is_bounded(tmp_path, tmux, monkeypatch):
    store, record = _session(tmp_path, "claude")
    monkeypatch.setattr(Frame, "LAUNCH_SETTLE_SECONDS", 0.3)
    monkeypatch.setattr(Frame, "LAUNCH_POLL_SECONDS", 0.05)
    frame = Frame(store, socket="test-wake")
    import time
    started = time.monotonic()
    frame._confirm_agent_launch("%2")          # a healthy pane: no marker, alive
    assert 0.3 <= time.monotonic() - started < 1.5


# -- wake decides on the conversation it will actually launch ------------------------

SURVIVOR = "9a8b7c6d-5e4f-4312-8211-100f0e0d0c0b"


@pytest.fixture
def live_guard(tmp_path, monkeypatch):
    """The `tmux` fixture stubs the conversation guard out; these two tests are
    about the guard running, so wire a real transcript store instead."""
    fake = FakeTmux()
    monkeypatch.setattr(Frame, "tmux", lambda self, args, **kw: fake(self, args, **kw))
    monkeypatch.setattr(Frame, "_refresh_source_if_needed", lambda *a, **k: None)
    monkeypatch.setattr(Frame, "pane_is_caller", lambda self, pane: False)
    monkeypatch.setattr(Frame, "LAUNCH_SETTLE_SECONDS", 0.0)
    projects = tmp_path / "claude-config" / "projects"
    projects.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    fake.projects = projects
    return fake


def _transcript(projects, reference: str) -> None:
    path = projects / "-p" / f"{reference}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")


def test_wake_refuses_a_conversation_that_is_already_gone(tmp_path, capsys, live_guard):
    """`wake` used to check the reference BEFORE reconciling it.

    A reference that is gone is not the same as no reference, but the promise is
    the same: the neighbouring test says a wake must never quietly start a fresh
    conversation and deliver the prompt there. Before reconciliation moved ahead
    of these checks, a gone reference passed them, the launch path then dropped
    it, and the prompt opened an empty conversation. Found in cross-model review
    of the fallback, which made the pair diverge in a second way as well.
    """
    store, record = _session(tmp_path, "claude")  # REFERENCE has no transcript
    _sleep(tmp_path, record)
    live_guard.calls.clear()

    code, out = _wake(tmp_path, capsys, record["id"])

    assert (code, out["reason"]) == (1, "no_conversation")
    assert live_guard.launches() == []
    assert Frame._is_sleeping(store.find_session(record["id"]))


def test_wake_resumes_the_fallback_the_guard_chose(tmp_path, capsys, live_guard):
    """And when an older conversation does survive, that is what wakes."""
    store, record = _session(tmp_path, "claude")
    agents = AgentResumeState(record)
    agents.remember("claude", SURVIVOR)
    agents.remember("claude", REFERENCE)
    store.write("sessions", record["id"], record)
    _transcript(live_guard.projects, SURVIVOR)
    _sleep(tmp_path, record)
    live_guard.calls.clear()

    code, _ = _wake(tmp_path, capsys, record["id"])

    assert code == 0
    launched = " ".join(
        call if isinstance(call, str) else " ".join(call)
        for call in live_guard.launches()
    )
    assert SURVIVOR in launched and REFERENCE not in launched
    assert store.find_session(record["id"])["driver"]["resume"]["reference"] == SURVIVOR


def test_wake_does_not_report_success_after_the_conversation_vanishes(
    tmp_path, capsys, live_guard, monkeypatch
):
    """The launch path reconciles again after `wake` has had its say.

    Found in review: a transcript can disappear between the two probes, and the
    prompt then opens a FRESH conversation while the command reports
    `woke: true`. Re-checking in `wake` could not close this — another reconcile
    follows it — so the validated reference is carried into the launch, which is
    the last place that can still refuse.

    `_attach_argv` runs inside exactly that window, so deleting the transcript
    from it makes the first probe answer EXISTS and the second GONE.
    """
    store, record = _session(tmp_path, "claude")
    _transcript(live_guard.projects, REFERENCE)
    _sleep(tmp_path, record)
    live_guard.calls.clear()

    def vanish(driver, **kw):   # `rows`: one snapshot per launch
        for path in live_guard.projects.rglob(f"{REFERENCE}.jsonl"):
            path.unlink()
        return None

    monkeypatch.setattr(Frame, "_attach_argv", staticmethod(vanish))

    code, out = _wake(tmp_path, capsys, record["id"])

    # Refused by the launch itself: back asleep, prompt unspent, and no driver
    # started on a conversation nobody validated.
    assert code == 1 and out["reason"] == "launch_failed"
    assert "no longer available" in out["detail"]
    assert not any("--resume" in call for call in live_guard.launches())
    asleep = store.find_session(record["id"])
    assert Frame._is_sleeping(asleep)
    assert "launch_prompt" not in asleep


def test_wake_refuses_when_the_conversation_went_to_the_background(
    tmp_path, capsys, live_guard, monkeypatch
):
    """Found in review round 4: checking the reference was not enough.

    If a background host for the SAME conversation appears after `wake`
    validated it, the launch resolves to `attach` — and an attach carries no
    argv, so the one-shot prompt is dropped while the command reports success.

    The host is already there when `wake` looks, so its OWN backgrounded check
    is what refuses and the reason is named rather than a generic launch
    failure. Written as the state it is rather than as "the Nth read of the
    process table": the number of reads before wake's check is an implementation
    detail, and when it changed this fixture silently stopped refusing at all
    while still passing. The refusal that fires when the host appears only
    AFTER wake's check is pinned by the test below.

    What is pinned here: exit 1, nothing dispatched, the session still asleep
    with its prompt unspent.
    """
    store, record = _session(tmp_path, "claude")
    _transcript(live_guard.projects, REFERENCE)
    _sleep(tmp_path, record)
    live_guard.calls.clear()

    monkeypatch.setattr(
        Frame,
        "_attach_argv",
        staticmethod(lambda driver, **kw: ["claude", "attach", REFERENCE]),
    )

    code, out = _wake(tmp_path, capsys, record["id"])

    assert code == 1 and out["reason"] == "conversation_backgrounded"
    asleep = store.find_session(record["id"])
    assert Frame._is_sleeping(asleep)
    assert "launch_prompt" not in asleep
    assert not live_guard.launches(), "nothing is started for a refused wake"


def test_a_background_host_appearing_late_cannot_eat_the_prompt(
    tmp_path, capsys, live_guard, monkeypatch
):
    """Round 6: `prepare_agent_launch` read the background host and
    `_agent_command` read it again, so a host appearing in between made the two
    disagree — validation passed, the command became an attach, and the prompt
    went nowhere while `wake` reported success.

    The host appears only AFTER `wake`'s own check has passed, so it is the
    launch's own selection that meets it — the read the earlier fixes could not
    see. The answer used to be "never attach with a prompt", so the launch
    resumed instead: a SECOND driver on a conversation whose host is live, which
    is the blank pane the holder guard exists for, with the prompt delivered
    into it. It now REFUSES there, which is what the plan's own task for this
    asked for, and the session keeps both its sleep and its prompt.

    Keyed on "has wake had its say yet", not on a total number of reads. Counted
    from the other end, this fixture stopped firing the moment the reconcile
    before wake's check stopped reading the process table — and a test that no
    longer refuses anything still reported green.
    """
    store, record = _session(tmp_path, "claude")
    _transcript(live_guard.projects, REFERENCE)
    _sleep(tmp_path, record)
    live_guard.calls.clear()
    wakes_check_done: list[int] = []
    original = Frame._attach_argv

    def late(driver, **kw):   # `rows`: one snapshot per launch
        # The first read is `wake`'s own backgrounded check and answers "no
        # host"; every read after it is inside the launch, and finds one.
        if not wakes_check_done:
            wakes_check_done.append(1)
            return original(driver)
        return ["claude", "attach", REFERENCE]

    monkeypatch.setattr(Frame, "_attach_argv", staticmethod(late))

    code, out = _wake(tmp_path, capsys, record["id"])

    launched = " ".join(
        call if isinstance(call, str) else " ".join(call)
        for call in live_guard.launches()
    )
    # Strictly one outcome, named. Accepting "either a resume or a refusal" let
    # the guard be removed with the test still green (found by mutation).
    assert (code, out["reason"]) == (1, "launch_failed"), out
    assert "carries no prompt" in out["detail"]
    # Neither half of the old failure: no attach (which would drop the prompt),
    # and no resume (which would start a second driver on a live conversation).
    assert "attach" not in launched and "--resume" not in launched
    assert PROMPT not in launched
    asleep = store.find_session(record["id"])
    assert Frame._is_sleeping(asleep)
    assert "launch_prompt" not in asleep, "the prompt is unspent, not delivered"


# -- the promise comes from the CLAIM, never from a leftover command ---------------


def test_wake_refuses_a_released_conversation_its_argv_still_names(
    tmp_path, capsys, live_guard
):
    """An empty modern slot is a conversation the session GAVE UP.

    The reference in the argv outlives the claim by design — a status event moves
    a session without re-rendering the command — so reading the promise off the
    launch woke the session on a conversation it had released, and delivered the
    prompt there. The transcript is live and nobody else holds it, so the only
    thing saying no is the claim.
    """
    store, record = _session(tmp_path, "claude")
    _transcript(live_guard.projects, REFERENCE)
    AgentResumeState(record).forget("claude")
    store.write("sessions", record["id"], record)
    _sleep(tmp_path, record)
    live_guard.calls.clear()
    assert REFERENCE in store.find_session(record["id"])["driver"]["launch_argv"]

    code, out = _wake(tmp_path, capsys, record["id"])

    assert (code, out["reason"]) == (1, "no_conversation"), out
    asleep = store.find_session(record["id"])
    assert Frame._is_sleeping(asleep), "a refused wake leaves the session asleep"
    assert "launch_prompt" not in asleep, "and its prompt unspent"
    assert not live_guard.launches(), "nothing was started"


def test_a_released_conversation_owned_elsewhere_is_still_no_conversation(
    tmp_path, capsys, live_guard
):
    """The same refusal, with the released conversation now someone else's.

    This is the ordering half. The owner and holder checks used to run in the
    reconcile BEFORE the claim was read, so this exact session reported
    `launch_failed` — a generic "something went wrong with the launch" for a
    session that simply has no conversation to be woken on, while the real
    answer, that it released it, was never reached.
    """
    store, record = _session(tmp_path, "claude")
    _transcript(live_guard.projects, REFERENCE)
    AgentResumeState(record).forget("claude")
    store.write("sessions", record["id"], record)
    taker = store.create_session(
        name="TAKER",
        working_dir=store.workspace_key,
        source={"kind": "stable", "interpreter": sys.executable, "version": "test"},
        driver=bundled_drivers()["claude"].resolve(
            name="TAKER", working_dir=str(store.workspace_key),
            conversation_reference=REFERENCE,
        ),
    )
    assert AgentResumeState.session_reference(taker) == REFERENCE, "the premise"
    _sleep(tmp_path, record)
    live_guard.calls.clear()

    code, out = _wake(tmp_path, capsys, record["id"])

    assert (code, out["reason"]) == (1, "no_conversation"), out
    assert Frame._is_sleeping(store.find_session(record["id"]))
    assert not live_guard.launches()
    assert AgentResumeState.session_reference(
        store.find_session(taker["id"])
    ) == REFERENCE, "and the session that does hold it keeps it"


def test_a_record_with_no_agents_block_still_wakes_on_its_launch(
    tmp_path, capsys, live_guard
):
    """The positive control, and the one case where the launch IS the claim.

    A record written before per-driver references has never recorded a reference
    anywhere else. Reading the promise from the claim must not strand it —
    otherwise "refuse an empty slot" quietly becomes "refuse every old session",
    which is the whole install.
    """
    store, record = _session(tmp_path, "claude")
    _transcript(live_guard.projects, REFERENCE)
    record.pop("agents", None)
    store.write("sessions", record["id"], record)
    _sleep(tmp_path, record)
    live_guard.calls.clear()

    code, out = _wake(tmp_path, capsys, record["id"])

    assert (code, out.get("woke")) == (0, True), out
    launched = " ".join(live_guard.launches())
    assert f"--resume {REFERENCE}" in launched
    assert PROMPT in launched, "and the prompt rode the launch it promised"


def test_a_refused_wake_does_not_spend_a_prompt_that_was_already_queued(
    tmp_path, capsys, live_guard
):
    """Reordering the checks made this reachable, so it is this change's bug.

    The owner and holder checks now run after the claim is read, which means a
    refusal can land AFTER this wake has staged its prompt over one that was
    already waiting on the sleeping record. The rollback popped the field
    unconditionally, spending an undelivered instruction on a launch that never
    ran. It puts back whatever was there, which is usually nothing.
    """
    store, record = _session(tmp_path, "claude")
    _transcript(live_guard.projects, REFERENCE)
    record["launch_prompt"] = "the instruction that was already waiting"
    store.write("sessions", record["id"], record)
    _sleep(tmp_path, record)
    # Another session is on the conversation this one claims, so the launch is
    # refused after the prompt has been staged.
    store.create_session(
        name="OWNER",
        working_dir=store.workspace_key,
        source={"kind": "stable", "interpreter": sys.executable, "version": "test"},
        driver=bundled_drivers()["claude"].resolve(
            name="OWNER", working_dir=str(store.workspace_key),
            conversation_reference=REFERENCE,
        ),
    )
    live_guard.calls.clear()

    code, out = _wake(tmp_path, capsys, record["id"], prompt="the newer one")

    assert code == 1, out
    asleep = store.find_session(record["id"])
    assert Frame._is_sleeping(asleep)
    assert asleep["launch_prompt"] == "the instruction that was already waiting"
    assert not live_guard.launches()


def _prompted(tmp_path, driver_id: str = "claude") -> tuple[StateStore, dict]:
    """An AWAKE session carrying an undelivered one-shot prompt.

    What `new --prompt` leaves on the record before its first launch, and what
    repair's respawn of an exited driver pane launches. The prompt rides the
    resume argv on the next real launch exactly as a woken one does; the
    difference is that nothing here puts the session back to sleep and restores
    it, so if the launch spends the prompt without delivering it, it is gone.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = StateStore(tmp_path / "state", workspace)
    record = store.create_session(
        name="S",
        working_dir=workspace,
        source={"kind": "stable", "interpreter": sys.executable, "version": "test"},
        driver=bundled_drivers()[driver_id].resolve(
            name="S", working_dir=str(workspace), conversation_reference=REFERENCE
        ),
        launch_prompt=PROMPT,
    )
    return store, record


def test_a_respawn_whose_driver_never_starts_keeps_the_prompt_for_the_retry(
    tmp_path, tmux
):
    """`respawn-pane` returning 0 means `sh` started, not that the driver did.

    Phase 89 task 3, found by Codex round 8 on Phase 85: the one-shot input was
    spent as soon as tmux accepted the respawn, so a driver that is not on the
    launch PATH printed exit 127 while the respawn reported success and the
    instruction was gone. Repair takes this path for an exited driver pane, so
    fixing the executable and retrying had nothing left to deliver. Unlike
    `wake`, nothing here re-queues it: the record is awake and the prompt is the
    only copy.
    """
    store, record = _prompted(tmp_path)
    frame = Frame(store, socket="sock")
    tmux.pane_output = f"{Frame.LAUNCH_FAILED_MARKER} 127"

    assert frame.respawn_agent(record, "%2") is True
    assert any(PROMPT in command for command in tmux.launches()), tmux.launches()
    kept = store.find_session(record["id"])
    assert kept["launch_prompt"] == PROMPT, "the prompt was spent on a driver that died"

    # The executable is back on PATH: the retry delivers it, exactly once.
    tmux.pane_output = ""
    tmux.calls.clear()
    assert frame.respawn_agent(kept, "%2") is True
    assert any(PROMPT in command for command in tmux.launches()), tmux.launches()
    assert "launch_prompt" not in store.find_session(record["id"])


def test_a_respawn_that_survives_still_spends_the_prompt(tmp_path, tmux):
    """The positive control for the test above: a launch nothing refutes is
    delivered, and a second respawn must not repeat the instruction."""
    store, record = _prompted(tmp_path)
    frame = Frame(store, socket="sock")

    assert frame.respawn_agent(record, "%2") is True
    assert any(PROMPT in command for command in tmux.launches()), tmux.launches()
    assert "launch_prompt" not in store.find_session(record["id"])

    tmux.calls.clear()
    assert frame.respawn_agent(store.find_session(record["id"]), "%2") is True
    assert not any(PROMPT in command for command in tmux.launches()), tmux.launches()


def test_a_build_whose_driver_never_starts_keeps_the_prompt_for_the_retry(
    tmp_path, tmux
):
    """The same clearing sits in the window build, which is the FIRST launch of
    a session created with `--prompt` — so an unstartable driver ate the
    instruction before the session had ever run."""
    store, record = _prompted(tmp_path)
    frame = Frame(store, socket="sock")
    tmux.pane_output = f"{Frame.LAUNCH_FAILED_MARKER} 127"

    frame.build(record)
    assert any(PROMPT in command for command in tmux.launches()), tmux.launches()
    assert store.find_session(record["id"])["launch_prompt"] == PROMPT


def test_a_build_that_survives_still_spends_the_prompt(tmp_path, tmux):
    """The positive control for the build half."""
    store, record = _prompted(tmp_path)
    frame = Frame(store, socket="sock")

    frame.build(record)
    assert any(PROMPT in command for command in tmux.launches()), tmux.launches()
    assert "launch_prompt" not in store.find_session(record["id"])


def test_nothing_outside_the_launch_spends_what_the_launch_kept(tmp_path, tmux):
    """`wake_agent` used to clear the handoff a second time, from outside.

    `respawn_agent` is the only place that knows what the command it launched
    carried AND whether the launch was refuted, which is why the clear lives
    there. Repeating it in the caller spent an input the launch had deliberately
    kept — the same mistake `chat` made for an attach. Asserted on `wake_agent`
    directly: `wake`'s own rollback re-queues the previous prompt over this, so
    the duplicate clear is invisible one level up.
    """
    store, record = _prompted(tmp_path)
    frame = Frame(store, socket="sock")
    tmux.exists = True
    tmux.windows[record["id"]] = "@4"
    tmux.pane_output = f"{Frame.LAUNCH_FAILED_MARKER} 127"

    with pytest.raises(Exception) as failure:
        frame.wake_agent(record)
    assert "exited at launch" in str(failure.value)
    assert store.find_session(record["id"])["launch_prompt"] == PROMPT


def test_a_launch_with_nothing_pending_is_not_watched_at_all(tmp_path, tmux):
    """Review finding 3: `carries_a_prompt()` is a property of the COMMAND —
    true for every ordinary resume — so asking it alone made every respawn and
    every immediate build wait out the settle for nothing. The question is
    whether the RECORD has an undelivered input."""
    store, record = _session(tmp_path, "claude")   # no prompt on the record
    frame = Frame(store, socket="sock")

    assert frame.respawn_agent(record, "%2") is True
    assert not [c for c in tmux.calls if c[0] == "capture-pane"], tmux.calls

    tmux.calls.clear()
    frame.build(store.find_session(record["id"]))
    assert not [c for c in tmux.calls if c[0] == "capture-pane"], tmux.calls


def test_an_instruction_that_quotes_the_diagnostic_is_not_the_diagnostic(
    tmp_path, tmux
):
    """Review finding 1: the launcher prints a handoff's active task into the
    same pane, so matching the marker anywhere in a line let an instruction
    quoting it read as a failed launch — and a launch that HAD delivered the
    instruction kept it for a second delivery. The real marker opens its line.
    """
    store, record = _prompted(tmp_path)
    frame = Frame(store, socket="sock")
    tmux.pane_output = (
        f"- active task: explain why '{Frame.LAUNCH_FAILED_MARKER} 127' appears\n$ "
    )

    assert frame.respawn_agent(record, "%2") is True
    assert "launch_prompt" not in store.find_session(record["id"])


def test_one_launch_is_observed_once_and_both_callers_get_that_answer(
    tmp_path, tmux
):
    """Review finding 2: `respawn_agent` saw the failure and kept the prompt,
    then `wake_agent` looked again — and a pane the fallback shell had cleared
    in between read as healthy, so the wake reported `respawned` while the
    instruction sat queued for a later launch to deliver. The first look decides
    for both."""
    store, record = _prompted(tmp_path)
    frame = Frame(store, socket="sock")
    tmux.exists = True
    tmux.windows[record["id"]] = "@4"
    tmux.pane_output = f"{Frame.LAUNCH_FAILED_MARKER} 127"
    cleared: list[str] = []

    def clear_the_pane_after_the_first_look(_frame, args, **kwargs):
        if args and args[0] == "capture-pane":
            cleared.append("looked")
            if len(cleared) > 1:
                tmux.pane_output = "$ "
        return tmux(_frame, args, **kwargs)

    monkeypatched = Frame.tmux
    try:
        Frame.tmux = clear_the_pane_after_the_first_look
        with pytest.raises(Exception) as failure:
            frame.wake_agent(record)
    finally:
        Frame.tmux = monkeypatched
    assert "exited at launch" in str(failure.value)
    assert store.find_session(record["id"])["launch_prompt"] == PROMPT


def test_a_build_does_not_inherit_what_was_known_about_an_earlier_launch(
    tmp_path, tmux
):
    """The other half of forgetting: tmux reuses pane ids, so one frame can
    respawn `%2`, see that launch fail, and later build a window whose agent
    pane is `%2` again. Carrying the old verdict into the new launch would keep
    an input the new driver had in fact been given."""
    store, record = _prompted(tmp_path)
    frame = Frame(store, socket="sock")
    tmux.pane_output = f"{Frame.LAUNCH_FAILED_MARKER} 127"
    assert frame.respawn_agent(record, "%2") is True
    assert store.find_session(record["id"])["launch_prompt"] == PROMPT

    # The driver is fixed; the build is a new launch, in a pane with the old id.
    tmux.pane_output = ""
    frame.build(store.find_session(record["id"]))
    assert "launch_prompt" not in store.find_session(record["id"])
