"""Which pane is the caller in? (hive-ide-pkg-07 Phase 105)

Reported by a teammate and reproduced read-only on a fleet host with 4.1.4: a
shell inside the agent pane that kept `HIVE_IDE_TMUX_SOCKET` but lost `$TMUX`
and `$TMUX_PANE` could not get a verdict about the PLAN pane, so refreshing it
was refused (`pane_not_settled`). The guard could tell "in no pane at all" from
"cannot tell", but not "in a pane that is not the one you asked about" - which
is what the process tree actually supports.

The same gap has a dangerous side. With `$TMUX` naming this server and no
`$TMUX_PANE`, the popup/run-shell reasoning answered a firm `False` for the
caller's OWN pane, and `False` is the verdict every destructive helper acts on.

A positive match is believed on its own. An EXCLUSION is not: it is the verdict
that licenses killing a pane, so it needs the reading about that pane to have
been complete, which is what most of these tests are about.
"""

import pytest

from hive_ide.frame import Frame

#: `#{pane_id}\t#{pane_dead}\t#{pane_pid}\t#{pane_tty}`, as the guard asks for it.
AGENT_AND_PLAN = "%1\t0\t101\t/dev/pts/3\n%2\t0\t777\t/dev/pts/4\n"


class _Frame(Frame):
    """A frame with the kernel readings stubbed and tmux answers scripted."""

    def __init__(
        self,
        *,
        panes,
        ancestry=([101], None),
        held=frozenset(),
        complete=True,
    ):
        self.socket = "probe"
        self.socket_tmpdir = None
        self._panes = panes
        self._ancestry = ancestry
        self._held = (set(held), complete)

    def tmux(self, argv):
        stdout = self._panes if argv[:2] == ["list-panes", "-a"] else ""
        return type(
            "R",
            (),
            {"returncode": 1 if stdout is None else 0, "stdout": stdout or "", "stderr": ""},
        )()

    def caller_ancestry(self):
        return self._ancestry

    def _own_ttys_with_completeness(self):
        return self._held


def test_the_pane_whose_process_is_an_ancestor_is_the_callers():
    assert _Frame(panes=AGENT_AND_PLAN).caller_pane_verdict("%1") is True


def test_the_pane_whose_terminal_we_hold_is_the_callers():
    """Our own descriptors are evidence no inheritance can fake."""
    frame = _Frame(panes=AGENT_AND_PLAN, ancestry=([999], None), held={"pts/4"})

    assert frame.caller_pane_verdict("%2") is True


def test_the_pane_holding_our_controlling_terminal_is_the_callers():
    frame = _Frame(panes=AGENT_AND_PLAN, ancestry=([999], "/dev/pts/4"))

    assert frame.caller_pane_verdict("%2") is True


def test_being_in_one_pane_rules_out_another():
    """The reported bug: a shell in the agent pane, asking about the plan pane,
    got no verdict at all, so the plan pane could not be refreshed from it."""
    assert _Frame(panes=AGENT_AND_PLAN).caller_pane_verdict("%2") is False


def test_a_pane_kept_after_its_process_exited_is_not_evidence():
    """`list-panes -a` includes panes held by `remain-on-exit`. Their tty is
    closed and the kernel may have re-issued it, so a caller that happens to hold
    that terminal now was never in that pane - and must not be placed in it, nor
    have it counted as the somewhere-else that rules another pane out."""
    frame = _Frame(
        panes="%1\t1\t101\t/dev/pts/3\n%2\t0\t777\t/dev/pts/4\n",
        ancestry=([101], None),
    )

    assert frame.caller_pane_verdict("%1") is None
    assert frame.caller_pane_verdict("%2") is None


def test_a_pane_is_not_ruled_out_on_a_bounded_descriptor_scan():
    """macOS has no `/proc/self/fd`, so the scan stops at a bound and a terminal
    held above it reads as not held. A positive match elsewhere would then
    exclude a pane the caller may well be in - and that exclusion is what lets a
    helper respawn it."""
    frame = _Frame(panes=AGENT_AND_PLAN, complete=False)

    assert frame.caller_pane_verdict("%2") is None
    # The positive answer needs no completeness: one reading hitting is enough.
    assert frame.caller_pane_verdict("%1") is True


def test_a_pane_missing_from_the_listing_is_not_ruled_out():
    """Its row was never read, so nothing is known about it."""
    frame = _Frame(panes="%1\t0\t101\t/dev/pts/3\n")

    assert frame.caller_pane_verdict("%9") is None


def test_a_malformed_row_for_the_target_does_not_rule_it_out():
    frame = _Frame(panes="%1\t0\t101\t/dev/pts/3\nbroken-row\n")

    assert frame.caller_pane_verdict("%2") is None


def test_a_malformed_row_elsewhere_does_not_lose_the_rest():
    frame = _Frame(panes="broken\n%1\t0\t101\t/dev/pts/3\n%2\t0\t777\t/dev/pts/4\n")

    assert frame.caller_pane_verdict("%2") is False


def test_panes_that_will_not_list_are_unknown():
    assert _Frame(panes=None).caller_pane_verdict("%2") is None
    assert _Frame(panes=None)._caller_pane_reading("%2") == (None, False, False)


def test_an_unreadable_process_table_is_unknown():
    """Not an empty answer: a caller in a pane whose `ps` failed looks like one
    outside, and that is the reading that licenses replacing its pane."""
    frame = _Frame(panes=AGENT_AND_PLAN, ancestry=None)

    # Listed, not walked: the dangerous pair. The server is alive, so a pane CAN
    # be replaced, and a job on pipes inside one that lost `$TMUX_PANE` cannot be
    # told from a popup.
    assert frame._caller_pane_reading("%2") == (None, True, False)


def test_matching_nothing_is_read_but_undecided():
    """Read, and nothing matched. The verdict is unknown - a process that
    double-forked out of a pane matches nothing either - but the readings DID
    happen, which is what lets the environment have its documented say."""
    frame = _Frame(panes=AGENT_AND_PLAN, ancestry=([555], None))

    assert frame._caller_pane_reading("%2") == (None, True, True)


class _Guard(_Frame):
    """A frame answering the guard's two upstream questions by script."""

    def __init__(self, *, server, pane, tmux_names_server, in_no_pane=False, **kwargs):
        super().__init__(**kwargs)
        self._server, self._pane = server, pane
        self._tmux_names_server, self._in_no_pane = tmux_names_server, in_no_pane

    def caller_server(self):
        return self._server

    def caller_pane(self):
        return self._pane

    def _tmux_var_verdict(self):
        return self._tmux_names_server

    def caller_in_no_pane(self):
        return self._in_no_pane


def _marker_only(**kwargs):
    return _Guard(server=True, pane=None, tmux_names_server=None, **kwargs)


def test_a_shell_in_the_agent_pane_gets_a_verdict_about_the_plan_pane():
    assert _marker_only(panes=AGENT_AND_PLAN).pane_is_caller("%2") is False


def test_the_same_shell_is_told_its_own_pane_is_its_own():
    assert _marker_only(panes=AGENT_AND_PLAN).pane_is_caller("%1") is True


def test_a_reading_that_matched_nothing_still_lets_the_environment_decide():
    """The documented stalemate-breaker: on 2026-11-22 a deferral here left a
    window unrepairable from every terminal on the machine, so a caller that
    carries neither tmux variable and matches no pane is outside."""
    frame = _marker_only(
        panes=AGENT_AND_PLAN, ancestry=([555], None), in_no_pane=True
    )

    assert frame.pane_is_caller("%2") is False


def test_an_unreadable_reading_is_never_handed_to_a_second_one():
    """`caller_in_no_pane` takes its OWN listing and its own `ps`. A transient
    failure here followed by a success there could reach the environment vote
    and answer True - a False verdict, licensing a respawn, built on evidence
    this branch had already failed to read. It is stubbed True to prove the
    branch never asks."""
    frame = _marker_only(panes=None, in_no_pane=True)

    assert frame.pane_is_caller("%2") is None


def test_tmux_without_a_pane_no_longer_refuses_the_callers_own_pane():
    """Finding 4, the dangerous direction: a shell in the agent pane can LOSE
    `$TMUX_PANE`, and the `False` this branch returned is what lets a helper
    respawn the pane that shell is sitting in."""
    frame = _Guard(
        server=True, pane=None, tmux_names_server=True, panes=AGENT_AND_PLAN
    )

    assert frame.pane_is_caller("%1") is True


def test_a_real_popup_is_still_refused():
    """Unchanged for the shape the branch exists for. A popup's terminal belongs
    to whoever opened it, so it matches no pane of its own - but it is placed
    ELSEWHERE by the same reading when it runs under one, and that is what keeps
    the sidebar from waking a sleeping agent."""
    frame = _Guard(
        server=True, pane=None, tmux_names_server=True, panes=AGENT_AND_PLAN
    )

    assert frame.pane_is_caller("%2") is False


def test_a_popup_on_a_server_that_will_not_list_keeps_its_verdict():
    """The distinction the deferral rests on. A listing that fails means there is
    no server to read - and nothing on it to destroy either - so tmux's own
    export can still be reasoned from, which is what keeps the sidebar from
    refusing every wake. It is only when the panes DID list, so a pane can be
    replaced, and the process table did not, that the inference becomes unsafe.
    """
    frame = _Guard(
        server=True, pane=None, tmux_names_server=True, panes=None
    )

    assert frame.pane_is_caller("%1") is False


def test_an_unreadable_probe_no_longer_refuses_a_pane():
    """Review reproduced a job on pipes inside the pane whose ancestry walk hit
    the hop limit: it got the firm `False` about its own pane."""
    frame = _Guard(
        server=True, pane=None, tmux_names_server=True, panes=AGENT_AND_PLAN,
        ancestry=None,
    )

    assert frame.pane_is_caller("%1") is None


@pytest.mark.parametrize("pane", ["%1", "%2"], ids=["own pane", "other pane"])
def test_a_claimed_pane_id_still_defers(pane):
    """Predates this change and is not overruled by it: a caller that claims a
    pane id on a server we could not confirm stays unknown, because the id may
    name this very pane."""
    frame = _Guard(
        server=None, pane="%1", tmux_names_server=None, panes=AGENT_AND_PLAN
    )

    assert frame.pane_is_caller(pane) is None
