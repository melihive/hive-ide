"""Reconcile a session's driver conversation references with each driver's own store."""

from __future__ import annotations

from typing import Any

from .agents import AgentResumeState
from .drivers import (
    LAUNCH_RESUME,
    ConversationState,
    ConversationStatus,
    DriverRegistry,
    rendered_destination,
)
from .errors import HiveIdeError
from .store import StateStore
from .turns import TurnSequence


class ConversationGuard:
    """Act only on answers the driver can prove; leave everything else alone.

    - gone: fall back to the newest remembered reference that still exists, and
      only start a fresh conversation when none does.
    - archived: keep the reference and warn; the driver can restore it.
    - exists / unknown: keep the reference untouched.
    """

    def __init__(self, store: StateStore, *, registry: DriverRegistry | None = None):
        self.store = store
        self.registry = registry or DriverRegistry()

    def check(
        self, record: dict[str, Any], *, working_dir: str, apply: bool
    ) -> dict[str, Any]:
        """Reconcile a session's remembered references, then its launch.

        Two jobs, kept apart, because conflating them is what six review rounds
        kept finding. Bookkeeping first: a remembered reference the driver
        confirms is gone is dropped, an archived one is reported. Then ONE
        decision about the launch, and only when the conversation the launch
        ITSELF names is confirmed gone — never because some other remembered
        reference beside it was.

        That distinction is the whole lesson. Deciding from `resume_ids` reset a
        `codex` session that resumes by NAME to a bare `codex`, because a stale
        UUID sitting next to it had expired; deciding from "which reference
        matched" left a launch resuming a conversation that was already dead.
        The launch names what it names, and that is what has to be true.
        """
        actions: list[str] = []
        warnings: list[str] = []
        agents = AgentResumeState(record)
        changed = False
        for driver_id, reference in list(agents.resume_ids.items()):
            if not isinstance(driver_id, str) or not isinstance(reference, str):
                continue
            status = self.status(driver_id, reference, working_dir)
            short = reference[:8]
            if status.state == ConversationState.GONE:
                if not self.may_speak_for(record, driver_id):
                    parked = (record.get("driver") or {}).get("id") != driver_id
                    warnings.append(
                        f"{driver_id} conversation {short} is not in the store "
                        "this installation probes, but "
                        + (
                            "this session is not on that driver, so it has no "
                            "launch of its own here to say which store it used"
                            if parked
                            else "this session's launch is a command it does "
                            "not generate (a configured wrapper, or a record "
                            "from another version), so the store probed here "
                            "may not be the session's own"
                        )
                        + "; this installation cannot speak for that "
                        "conversation and the claim is kept"
                    )
                    continue
                agents.forget(driver_id)
                changed = True
                actions.append(
                    f"driver: forgot {driver_id} conversation {short}, which no "
                    "longer exists"
                )
            elif status.state == ConversationState.ARCHIVED:
                warnings.append(
                    f"{driver_id} conversation {short} is archived; {status.detail}"
                )
        if self._reconcile_launch(record, agents, working_dir, actions, warnings):
            changed = True
        if changed and apply:
            self.store.write("sessions", record["id"], record)
        return {"changed": changed, "actions": actions, "warnings": warnings}

    def _reconcile_launch(
        self,
        record: dict[str, Any],
        agents: AgentResumeState,
        working_dir: str,
        actions: list[str],
        warnings: list[str],
    ) -> bool:
        """Bring the launch into line with the session's own references.

        Two reasons to rewrite a launch, and this is the only place either one
        is acted on, because here the session's own drivers are known:

        - the session is on a DIFFERENT conversation than the launch resumes.
          An event records that in `resume_ids` (proven, per `had_a_turn`) and
          deliberately does not touch the command — a `/clear` mints a new
          conversation, and this is where the launch catches up with it.
        - the conversation the launch names is confirmed GONE, and then the
          newest remembered survivor takes its place, or it starts fresh.

        What is NOT a reason: some other remembered reference being gone.
        Deciding from `resume_ids` alone reset a `codex` session that resumes by
        NAME to a bare `codex`, because a stale UUID beside it had expired.
        """
        driver = record.get("driver") or {}
        driver_id = driver.get("id")
        if not isinstance(driver_id, str) or not driver_id:
            return False
        launched = AgentResumeState.reference_from_driver(driver)
        current = agents.reference_for(driver_id)
        if current and current != launched:
            if not self._may_re_render(record, driver_id, launched, warnings):
                return False
            self._resolve_reference(record, driver_id, current)
            actions.append(
                f"driver: {driver_id} is on conversation {current[:8]}; the launch "
                + (
                    f"resumed {launched[:8]} and now resumes that one"
                    if launched
                    else "now resumes it"
                )
            )
            return True
        if not launched:
            # Nothing to resume, or a driver that resumes some other way (a
            # `codex` session addressed by name). This launch makes no claim
            # about a conversation, so there is nothing to correct.
            return False
        if self.status(driver_id, launched, working_dir).state != ConversationState.GONE:
            return False
        if not self._may_re_render(record, driver_id, launched, warnings):
            return False
        short = launched[:8]
        replacement = self._previous_that_survives(
            agents, driver_id, working_dir, record=record
        )
        if replacement:
            self._resolve_reference(record, driver_id, replacement)
            agents.remember(driver_id, replacement)
            actions.append(
                f"driver: {driver_id} conversation {short} no longer exists; the "
                f"launch now resumes {replacement[:8]}, which still does"
            )
        else:
            self._resolve_fresh(record, driver_id)
            actions.append(
                f"driver: {driver_id} conversation {short} no longer exists and "
                "nothing remembered survives it; the next launch starts fresh"
            )
        return True

    def _may_re_render(
        self,
        record: dict[str, Any],
        driver_id: str,
        launched: str | None,
        warnings: list[str],
    ) -> bool:
        """May this launch be rewritten at all? Warn rather than substitute.

        `resolve()` is the only renderer, so rewriting a command this
        installation did not generate would replace a wrapper's own executable
        and flags with the bundled shape. A visible stalemate beats a silent
        substitution.
        """
        if self.launch_is_ours(record, driver_id):
            return True
        warnings.append(
            f"{driver_id} launch"
            + (f" resumes conversation {launched[:8]}, which" if launched else " which")
            + " needs rewriting, but it is not a command this installation "
            "generates (a configured wrapper, or a record from another version); "
            "it is left untouched"
        )
        return False

    #: Events only a real turn produces. `UserPromptSubmit` opens one and `Stop`
    #: closes one; `SessionStart` and `Notification` say nothing about whether a
    #: word was ever exchanged, and a launch nobody types into sends only those.
    TURN_PROVING_EVENTS = frozenset({TurnSequence.PROMPT, TurnSequence.STOP})

    def launch_is_ours(self, record: dict[str, Any], driver_id: str) -> bool:
        """Is the record's CURRENT launch one this registry would generate?

        Only then may it be re-rendered with a different conversation, because
        `resolve()` is the only renderer there is: re-rendering a launch this
        package did not produce replaces it with the shape this package knows.
        Three reviews found three faces of that one mistake — a declarative
        wrapper's executable and flags replaced by the bundled driver, a `codex`
        launch that resumes by session NAME reset to a bare `codex` because a
        stale UUID beside it was gone, and an event arriving without the
        `--config` the session was opened with rebuilding the command from a
        different configuration.

        So the kill path's rule from Phase 83 applies here too: only the launch
        this package DEFINES can authorize acting on it. Everything else keeps
        the launch it has, and the reference still moves in `resume_ids` — the
        next launch this package renders will pick it up.
        """
        driver = record.get("driver") or {}
        if driver.get("id") != driver_id:
            return False
        try:
            definition = self.registry.get(driver_id)
        except HiveIdeError:
            return False
        ours = definition.resolve(
            name=str(record.get("name") or ""),
            working_dir=str(record.get("working_dir") or self.store.workspace_key),
            conversation_reference=AgentResumeState.reference_from_driver(driver),
        )
        # Compared with this driver's own launch flags filtered out of both
        # sides, exactly as `Frame._stored_destination` does when it reads the
        # same command's destination. They are what this package adds at the
        # execution boundary, so a record written before one was introduced
        # differs from today's rendering by precisely that flag — and the two
        # readers of one command must not disagree about whether we wrote it.
        flags = set(getattr(definition, "launch_flags", None) or [])

        def comparable(argv: Any) -> list[str]:
            return [part for part in list(argv or []) if part not in flags]

        return comparable(ours.get("launch_argv")) == comparable(driver.get("launch_argv"))

    def launch_shape_is_ours(self, record: dict[str, Any], driver_id: str) -> bool:
        """Could this installation have GENERATED the stored launch, for any name?

        The weaker sibling of `launch_is_ours`, and the one a REFRESH needs.
        `refresh_driver` exists for the three ways our own rendering moves under
        a record — a rename, a rehomed working directory, a launch flag
        introduced since — and in every one of those the stored argv differs
        from today's by exactly the value that moved. Asking `launch_is_ours`
        there refuses the whole reason refresh exists.

        So this asks about SHAPE and ignores values: the same executable, and no
        option we would not render. A configured wrapper differs in precisely
        those two ways — its own executable, its own house flags — while a
        rename only ever changes the word after `--name`.

        Read from our own RENDERED argv, never from the definition's attributes:
        a plugin returns a command from `resolve()` without necessarily carrying
        a `resume_argv` or `name_argv` to enumerate, and reading attributes lost
        the answer for exactly that driver shape once before (`frame.py`
        `_may_land_on_the_records_reference` carries the same warning).

        Values never start with `-`, so they are not consulted; a working
        directory or session name that does is read as an option we do not
        render, which refuses the refresh. That is the safe direction — the
        stored command is kept and the stalemate is visible.
        """
        driver = record.get("driver") or {}
        if driver.get("id") != driver_id:
            return False
        try:
            definition = self.registry.get(driver_id)
        except HiveIdeError:
            return False
        ours = definition.resolve(
            name=str(record.get("name") or ""),
            working_dir=str(record.get("working_dir") or self.store.workspace_key),
            conversation_reference=AgentResumeState.reference_from_driver(driver),
        )
        flags = set(getattr(definition, "launch_flags", None) or [])
        mine = [
            str(part) for part in ours.get("launch_argv") or [] if part not in flags
        ]
        stored = [
            str(part)
            for part in driver.get("launch_argv") or []
            if part not in flags
        ]
        if not mine or len(mine) != len(stored):
            return False
        # The ONLY tolerated differences are the values refresh exists to move,
        # at the positions our own rendering puts them. Matching loosely — same
        # executable, no option we do not render — accepted commands that are
        # not ours at all: a configured `codex resume project-chat --no-daemon`
        # shares its executable with the bundled driver and adds no option, and
        # was rebuilt into a bare `codex --no-daemon`, dropping the session the
        # wrapper existed to resume.
        movable = {
            " ".join(str(record.get("name") or "").split()),
            str(record.get("working_dir") or self.store.workspace_key),
        } - {""}
        return all(
            ours_part == stored_part or ours_part in movable
            for ours_part, stored_part in zip(mine, stored)
        )

    def may_speak_for(self, record: dict[str, Any], driver_id: str) -> bool:
        """May this installation DESTROY one of this session's claims?

        Forgetting a reference is the one act here that cannot be undone: the
        conversation is then free for any session to take, and the session that
        was on it has no record left of what it was on. So it needs the
        strongest evidence in this module, and the record alone cannot give it.

        A probe belongs to a DRIVER DEFINITION, and the definition this process
        resolves for an id is whichever one its config names. A session opened
        from a configured wrapper that sets its own `CLAUDE_CONFIG_DIR` or
        `CODEX_HOME` is reconciled later by an ordinary repair or hook run
        WITHOUT that config: `claude` then resolves to the bundled driver, whose
        probe reads a store the wrapper never writes to, answers GONE for a live
        conversation, and the claim goes. Within one config this cannot happen —
        `add_declarative` makes a probe opt-in rather than inherited for exactly
        this reason — so the loss needs two configs, which is the normal case for
        a wrapper.

        The evidence is the session's CURRENT launch being one this registry
        renders: then this registry's drivers are the session's drivers, and
        their probes are the stores it uses. That is the same sentence the kill
        path settled on in Phase 83 and `_may_re_render` applies to rewriting,
        now applied to deleting, so one rule covers both halves of a reconcile.
        Asked per DRIVER, which means a PARKED reference can never be deleted
        here: the record describes one launch, its current driver's, and that
        command is no evidence about the store some other driver used. Taking
        the record's active launch as authority over all of its claims was this
        fix's first shape, and the review broke it in one move — open Claude
        through a wrapper, switch to bundled Codex, repair without the wrapper's
        config, and the active Codex command (ours, so authoritative) licensed
        the bundled Claude probe to delete the wrapper's live parked claim.

        A parked claim therefore accumulates until its own driver is current
        again, which is the inert direction, and it is reported each time so the
        stalemate is visible rather than silent.

        STATED LIMIT — this establishes that the DEFINITION is ours, not that
        the store is the same one. Two invocations with different
        `CLAUDE_CONFIG_DIR` values render a byte-identical `claude --resume X`,
        and if both project roots exist while only the first holds X, the second
        still reports GONE. Closing that would need the store identity recorded
        at launch; what is closed here is every wrapper distinguishable from its
        own argv, which is what the field fault was.
        """
        # `launch_is_ours` answers per driver by construction — it refuses a
        # driver id the record is not on — so asking it about THIS id is the
        # whole rule. A second id check here read as defence and was dead code:
        # nothing could reach it, so no test could observe it.
        return self.launch_is_ours(record, driver_id)

    def launch_would_resume(
        self, record: dict[str, Any], driver_id: str, reference: str
    ) -> bool:
        """Would this driver's generated launch actually resume `reference`?

        A declarative driver can declare a conversation probe and still have no
        way to resume (`resume_strategy` defaults to `none`), so the guard could
        adopt a surviving conversation whose launch was just the executable and
        the prompt — a fresh chat wearing a resumed conversation's name.

        Asks `rendered_destination` rather than searching the argv for the
        reference: a session NAMED after a conversation put the id in the argv of
        a launch that cannot resume it, and this predicate is what authorizes
        writing a claim. It stays PURE — no process table, no background host —
        because the question is what a CANDIDATE rendering would do, not what the
        command about to run will do. A host for either conversation must not get
        a say in which reference is persisted.
        """
        try:
            definition = self.registry.get(driver_id)
        except HiveIdeError:
            return False
        ours = definition.resolve(
            name=str(record.get("name") or ""),
            working_dir=str(record.get("working_dir") or self.store.workspace_key),
            conversation_reference=reference,
        )
        kind, destination = rendered_destination(ours)
        return kind == LAUNCH_RESUME and destination == reference

    def had_a_turn(
        self,
        driver_id: str,
        reference: str | None,
        *,
        working_dir: str,
        payload: dict[str, Any] | None = None,
        state: str | None = None,
    ) -> bool:
        """Has this conversation actually been used? Either proof is enough.

        A transcript is the stronger one: `claude` writes the file on the first
        turn, so a reference with no transcript anywhere is an id that has held
        no conversation yet (verified against the 2026-11-22 DJ DEV launch,
        which left its session-env and `started` directories but no transcript).
        The proof is the file's EXISTENCE, as everywhere else in this package —
        nothing here reads its contents, so a driver that one day writes an
        empty transcript at startup would need this rule revisited.

        The event is the other proof, for a driver whose conversation store this
        package cannot read: it answers UNKNOWN for every reference, and
        refusing them all would stop it recording anything at all.

        Only ever used to decide whether a reference may DISPLACE a different
        one; an empty slot is filled either way. False on anything unproven,
        which is the inert direction — the session keeps the conversation it
        already has, and the next real turn records the new one.
        """
        if not reference:
            return False
        if TurnSequence.event_name(payload or {}, state) in self.TURN_PROVING_EVENTS:
            return True
        return self.status(driver_id, reference, working_dir).state == ConversationState.EXISTS

    def status(self, driver_id: str, reference: str, working_dir: str) -> ConversationStatus:
        try:
            driver = self.registry.get(driver_id)
        except HiveIdeError:
            return ConversationStatus(ConversationState.UNKNOWN)
        probe = getattr(driver, "conversation_status", None)
        if callable(probe):
            return probe(reference, working_dir)
        exists = driver.conversation_exists(reference, working_dir)
        if exists is True:
            return ConversationStatus(ConversationState.EXISTS)
        if exists is False:
            return ConversationStatus(ConversationState.GONE)
        return ConversationStatus(ConversationState.UNKNOWN)

    def _previous_that_survives(
        self,
        agents: AgentResumeState,
        driver_id: str,
        working_dir: str,
        *,
        record: dict[str, Any],
    ) -> str | None:
        """The newest displaced reference the driver can still prove exists.

        A session whose current conversation is gone usually still has the one
        before it, and resuming that is strictly better than starting empty: on
        2026-11-22 a DJ DEV repair reset the driver to a bare
        `claude --name "DJ DEV"` while 69 MB of history sat one reference back,
        and only a hand-edit saved it.

        Walks newest first and takes the first PROVEN, UNOWNED survivor. A candidate the
        driver confirms is gone is pruned — it cannot come back — while one it
        cannot speak for is left in history and skipped, because an unprovable
        reference is exactly what makes a pane exit on `--resume`.
        """
        for candidate in agents.history_for(driver_id):
            state = self.status(driver_id, candidate, working_dir).state
            if state == ConversationState.GONE:
                agents.drop_from_history(driver_id, candidate)
                continue
            if state != ConversationState.EXISTS:
                continue
            if not self.launch_would_resume(record, driver_id, candidate):
                continue
            if self.store.find_conversation_owner(
                driver_id=driver_id,
                reference=candidate,
                exclude_session_id=str(record.get("id") or ""),
            ) is not None:
                # Another session took it while we were not using it. Two
                # drivers on one conversation leave a pane permanently blank,
                # which is the fault the holder guard exists for — so a
                # displaced reference is never reclaimed from its new owner.
                continue
            agents.adopt(driver_id, candidate)
            return candidate
        return None

    def _resolve_reference(
        self, record: dict[str, Any], driver_id: str, reference: str
    ) -> None:
        try:
            driver = self.registry.get(driver_id)
        except HiveIdeError:
            return
        record["driver"] = driver.resolve(
            name=str(record.get("name") or ""),
            working_dir=str(record.get("working_dir") or self.store.workspace_key),
            conversation_reference=reference,
        )

    def _resolve_fresh(self, record: dict[str, Any], driver_id: str) -> None:
        try:
            driver = self.registry.get(driver_id)
        except HiveIdeError:
            return
        record["driver"] = driver.resolve(
            name=str(record.get("name") or ""),
            working_dir=str(record.get("working_dir") or self.store.workspace_key),
            conversation_reference=None,
        )
