# Changelog

All notable changes to `hive-ide` will be documented in this file.

## Unreleased

## [4.2.0] - 2027-01-01

### Added

- **`current-plan --no-editor` lets a caller refuse the blocking editor
  fallback.** With no plan pane to open, `plan` fell back to a full-screen
  editor in the caller's own terminal - which for an automated caller means a
  shell that hangs forever: the editor never draws, never receives a keystroke
  and never exits. A caller that knows it cannot drive one now passes
  `--no-editor` and gets a refusal (`editor_refused`, exit 2) that says why
  nothing was opened, keeping three cases apart that used to read alike: this
  session has no plan pane, the plan pane could not be reopened from here, and
  this session's panes could not be read at all. The refusal is the caller's to
  make and is never inferred - an earlier attempt to decide it automatically
  from `isatty` was withdrawn, because a redirected stdout still renders
  through `/dev/tty`, `subprocess.run` inherits descriptors that a replaced
  `sys.stdout` object does not describe, and a background process group passes
  the probe while the editor sits stopped by SIGTTIN holding the workspace
  mutation lock.

### Fixed

- **A long-lived agent process no longer lends its pane identity to every
  conversation it hosts.** Started from one pane, it exports that pane's
  workspace key, session id and `TMUX_PANE` into its whole environment, so
  every conversation it went on to host inherited them and claimed the
  originating pane - filing work under a session it had nothing to do with.
  The pane's own pid now rides the existing identity query, costing no extra
  round-trip, and a hook whose process is not a descendant of that pane no
  longer claims an unowned conversation. Because the hop that can read the
  ancestry is not the hop that makes the claim, the verdict is carried forward
  explicitly as `--identity-inherited` rather than recomputed where the answer
  is no longer available. An owned conversation still routes to its owner, as
  before; only the claim of an unowned one is refused.

- **The caller guard can say which pane it is in.** `pane_is_caller` answered
  "unknown" whenever it could not settle membership from the environment
  alone, and a caller the kernel plainly places inside a pane could even draw a
  firm "no". It now asks the kernel: the caller's ancestry is walked against
  the live pane list. An exclusion additionally requires the target pane's own
  row to be present and alive and a complete descriptor scan - absence of
  evidence is not evidence of absence - while a positive match needs neither.
  Dead panes are skipped. A popup keeps its "no", and an unreadable process
  table on a live server still defers rather than guessing.

- **Steering the plan pane's viewer no longer claims it is showing the new
  plan.** After the session's plan was relinked, `plan` steered whatever
  viewer the pane already had open and reported success without establishing
  which file that viewer had been launched on. It now reads the operand from
  the viewer's own argv, resolving a relative path against that viewer's
  working directory rather than the command's, and says one of three things:
  steered, and it was started on this path; it was not started on this path,
  so close it and run `plan` again or `plan --force`; or its file could not be
  read. Two candidate viewers in the pane tree reads as unknown instead of
  picking one. Nothing is respawned unasked.

- **A refused plan-pane refresh reaches the caller.** `plan-set` discarded the
  result of `refresh_plan_pane`, so a refusal was indistinguishable from a
  completed refresh. The returned record now carries `pane_refresh_refused`
  alongside the existing `pane_refresh_deferred`.

- **A non-UTF-8 process name no longer escapes a read-only probe.** Reading
  `/proc/<pid>/stat` raised `UnicodeDecodeError` out of a function whose whole
  contract is to answer or return `None`, and a symlink loop under a path being
  compared raised `RuntimeError` from `Path.resolve()` on Python 3.10 through
  3.12. Both are now tolerated in place.

## [4.1.4] - 2026-12-19

### Fixed

- **Pane leases are inspected the same way on macOS as on Linux.** Both process
  readers in `pane_lease` read `/proc/<pid>/stat` and nothing else, so on macOS
  and the BSDs they failed *open* rather than closed. `process_start` returned
  `None` for every pid, which made every identity guard written as
  `not lease.get("pid_start") or process_start(pid) == ...` vacuously true:
  `LeaseStore.alive` degenerated to a bare liveness probe, so a lease whose
  holder had died and whose pid had been reused read as live, and `repair`
  preserved a pane nobody was holding. The zombie check fell through to
  "alive" for the same reason, so a dead supervisor counted as a live one. Both
  now keep the `/proc` read where it exists and ask `ps` for state and start
  time where it does not.

- **A process group that has already gone is not an error.** `killpg` on a group
  whose leader has exited answers ESRCH on Linux and **EPERM on macOS**, and
  only `ProcessLookupError` was caught - so on a Mac the exception escaped
  `kill_child` and took the whole lease `restore()` down with it. Both are
  tolerated now, and `kill_child` no longer signals a pid whose identity it
  cannot confirm: that pid is read back out of a lease file another process
  wrote, and without the recorded start time nothing ties it to whatever is
  running under it now. The supervisor kills its group directly, but only while
  `poll()` says the child is still unreaped - after the `wait()` on its normal
  path the pid is free for the kernel to hand to anyone. A group that is still
  there and merely not ours is told apart from one that has gone, so a lease is
  never cleared while its child runs on.

- **A recorded start time is compared only when it can be read.** `alive()`
  measured a lease's holder against a fresh reading, so a reading that failed
  (`None != recorded`) became a verdict that the holder had died - and that
  verdict lets an ordinary pane operation restore a live session's pane without
  `--force`. An inconclusive reading no longer refutes the record. The start
  time is also collected with the time zone and locale pinned: `ps` renders it
  for the caller, and the process that records a lease is not the one that reads
  it back, so a lease written under one zone did not match itself under another.

### Changed

- **CI runs one job matrix per ref.** Every push started a nine-job matrix, four
  of them on macOS, and a run that cannot be placed waits fifteen minutes and is
  then killed by GitHub's queue timeout having executed no steps - so several
  pushes in a row read as CI failures that were nothing of the kind. A
  superseded run for the same ref is now cancelled, leaving the capacity for the
  commit anyone is actually waiting on.

## [4.1.3] - 2026-12-19

### Fixed

- **Waking a session now brings you to it.** `focus_pane` was `select-pane`
  alone, which tmux reads as "make this the active pane *of its own window*" -
  it never moves the client. The options modal is opened by right-clicking a
  sidebar row, and that does not switch to the row's session, so the wake 4.1.2
  restored relaunched the driver correctly in a window nobody was looking at and
  read as having done nothing. Both returns that focus a pane select the window
  first; a window tmux will not select is reported as a refusal rather than
  acted on, so a failure leaves no pane selection behind it.

- **A borrowed plan pane no longer marks the session broken.** `repair` reads a
  live pane lease first, decides to keep it and says so ("plan pane is borrowed;
  live content preserved") - and then respawned that very pane when its cwd had
  been deleted. The lease check refused, the refusal escaped as an exception,
  the rest of the run was abandoned, and the session was recorded broken for the
  condition the run had chosen to tolerate. Every later repair re-ran the same
  refusal, so `repair` could not clear what `repair` had written: one session on
  this fleet carried the sidebar's `!` for two days after its worktree went
  away. A borrowed pane is now a warning here too, as it already was for a
  missing pane. Refusals repair has *not* already answered for - an unobservable
  window - still fail the run.

- **A recorded error says what happened, not just its code.** `LeaseError`'s
  string is the token callers match on (`pane_leased`); the sentence naming who
  holds the pane and what to do about it is written by `LeaseStore.refusal` and
  was being thrown away. The stored detail now carries both.

- **Enter runs the row that is highlighted.** The options menu drew with the
  previous selection and clamped it afterwards, so a list that lost a row
  between keystrokes was drawn with no highlight at all while Enter dispatched
  the last action, `archive` - which closes the live window. The cursor is now
  resolved before the draw, and by the action it was on rather than by its
  index, so a row that goes takes nothing else with it.

- **One corrupt error document no longer disables a session's whole menu.**
  Reading it is the only thing the new row depends on; chat, rename and repair
  are not.

- **The options menu is sized by its content wherever it is opened from.** The
  sidebar's right-click opened it at a flat 58% of the client while
  `prefix + o` measured it: on a short screen that clipped the middle of the
  list, which is where the maintenance rows are.

### Added

- **The sidebar's `!` can be read from the sidebar.** A session with a recorded
  error gains a `read error` row in its options modal, above `repair`. Both
  existing readers (`prefix + x`, `prefix + i`) resolve their session from a
  window option, so a flagged row could only be read by first switching to that
  session and knowing the shortcut; the modal opens from a right-click on the
  row itself and carries that row's session id. It waits for the menu's own
  popup to close before opening, the way the plan rows already did - tmux
  answers a popup that arrives too early with success and no popup.

## [4.1.2] - 2026-12-15

### Fixed

- **A sleeping session can be woken from the options modal again.** Since 4.1.0
  the `chat` row answered every sleeping session with "the agent pane is
  focused, but no agent is running in it", and `repair` leaves a sleeping
  session's exited driver pane alone by design, so the only way back was typing
  `hive-ide chat` into the pane by hand. The cause was one flag doing two jobs:
  4.1.0 added `launch` to stop the row running a driver inside its own
  `display-popup`, where it held the popup open for as long as the agent lived -
  a real fault - but the same flag also blocked the respawn that relaunches the
  driver in the session's *own* agent pane over tmux, which is what waking is.
  `launch=False` now forbids only a driver started in the caller's own process.

- **The wake asks who is using the pane before it takes it.** `respawn-pane -k`
  discards whatever the pane holds, and knowing the caller is somewhere else
  says nothing about that. Only a sleeping session's agent pane is relaunched -
  an awake session whose driver exited is a pane someone may have gone on to
  use, and `chat` run there still starts the agent - and only when nothing is
  live underneath its shell, which is the question `repair` already asks before
  the same decision, answering "live" whenever it cannot see.

- **Two wakes at once no longer collide.** The whole sequence - re-read, the
  checks, the relaunch and the write - runs under the state store's mutation
  lock. Two rows clicked on one session half a second apart both reached the
  respawn: the second killed the driver the first had started, and the pending
  one-shot prompt was delivered to both conversations.

- **A driver that exits at launch is no longer recorded as awake.** tmux
  accepting a respawn confirms the shell started, not the driver, so a missing
  executable left a session marked running with a shell in its pane. The launch
  is confirmed before the sleep flag is cleared, as `wake` already did it.

- **A stale launch command is repaired before the wake, not after.** The row
  deliberately skips the launch preparation that would refuse because the driver
  is missing from the *popup's* PATH, when the command runs in the pane with the
  pane's PATH. Dropping the command's canonicalization along with it meant a
  stale record could resume on a house flag with no conversation reference at
  all; it is re-rendered through its driver now, and only ever when the
  executable is unchanged.

## [4.1.1] - 2026-12-14

Everything listed under 4.1.0 below ships in this release. **No 4.1.0 artifact
exists on PyPI:** that tag's publish workflow failed its own test job, so the
version was spent without ever being published. The only code change since is to
the tests that failed it.

### Fixed

- **The plan-steer tests hold on a cold runner.** Three real-tmux tests passed
  on the author's machine and failed on every CI runner, which is what stopped
  4.1.0 from publishing. Four separate causes, each measured: keys typed into a
  pane before its shell takes the terminal are discarded (readline sets termios
  with `TCSAFLUSH`), so the tests now prove the shell has RUN a sentinel before
  typing; a flat 20-second wait ignored the suite's own load-aware budget; and a
  stand-in editor borrowed from the system fails differently on each platform -
  a copy of a macOS system binary loses its signature and is killed on exec, a
  symlink is resolved by tmux and reports the target's name, and a copy of a
  multi-call `coreutils` binary refuses an `argv[0]` it does not know. The
  stand-in is now twelve lines of C the test builds itself. The fixture's
  precondition also asks `ps` rather than the code under test, because a
  precondition that calls production turns a regression into a skipped test -
  which had already happened once, reported as green.

## [4.1.0] - 2026-12-14

### Added

- **The options modal shows what a successful row reported.** A row that
  succeeded with something to say said nothing: `chat` passed `--quiet`, which
  suppresses the CLI's own output, and the modal surfaced a command's detail
  only when it failed. Focusing the agent pane of a session whose agent had
  exited therefore focused an idle shell and explained nothing, though the
  sentence explaining how to restart the agent had been written all along. The
  `chat` row no longer suppresses its output — the CLI already prints just that
  sentence for this command — and the modal renders it on a screen that waits
  for a key, because a `display-popup` closes the instant its command exits. A
  row with nothing to say still closes silently.

### Fixed

- **A claimed `$TMUX_PANE` is corroborated against the kernel before it is
  believed.** `pane_is_caller` settles its negative answers from the
  environment, which is sound: tmux exports `TMUX` and `TMUX_PANE` into every
  pane it creates, so a caller carrying neither is in no pane at all. Its
  affirmative answer came from the same place, and a frame that inherited a
  pane id from the terminal it was launched in hands that id to every job it
  starts — so a job naming a real pane of this server was told it IS that pane,
  and every pane repair stood down rather than touch "its own" pane. 4.0.2
  cleared the inheritance at the source; this removes the trust, so the next
  source cannot reopen it. The claim is now confirmed from one of three kernel
  readings — an ancestor that is the pane's own process, the pane's terminal on
  one of our own descriptors, or our controlling terminal — and is otherwise
  left unknown. It never refutes: two real topologies (a nested pty reparented
  out of the ancestry, and a pane terminal held above the descriptor scan on a
  system without `/proc`) look identical to "somewhere else", and refutation is
  the verdict that licenses killing a pane. Unknown costs nothing, because
  every destructive helper acts only on an exact negative.
- **A `select-pane` that tmux refused is no longer reported as a focus.** Two
  of the three paths that focus an agent pane discarded the return code, so a
  pane that closed between the listing that named it and the selection itself
  was reported as focused — and `hive-ide pane-focus` answered "focused" when
  all it knew was that a pane had been named. Both now report the selection
  tmux actually made. They report rather than fail: one has already started a
  driver (an error there invites a retry that starts a second one on the same
  conversation) and the other has already written the session awake.
- **The plan pane's editor is steered only when it HOLDS the terminal.** The
  steer types micro's own commands (`set readonly true`, `goto <line>`) into the
  pane, and it fired whenever any descendant of the pane was micro — including
  one suspended with ctrl-z, while the shell owned the terminal and read those
  commands as text. The editor must now be in the terminal's foreground process
  group; an unreadable process table steers nothing.
- **A window nobody could observe is no longer reported as an empty one.** When
  the single-call pane listing failed, the fallback asked for the session's
  windows — which collapses its own failure into "no windows" — so a live
  window that simply could not be read was reported as a window with no panes,
  which is what licenses a rebuild and what two refusals read as "no pane
  here". The server itself now settles it: a frame that is not there is still
  absent, because restoring a plan lease after a tmux restart depends on that
  answer, and a frame that IS there with unreadable listings is unknown.
- **The options modal's `chat` row focuses the agent pane and never launches a
  driver into the popup.** The row advertised focus but ran the ordinary chat
  command, which falls through to running the recorded agent command in the
  foreground when it believes the caller is the agent pane — inside a popup,
  with both pipes captured, that is a driver starting in the popup and holding
  it for as long as the agent lives. The caller now states its intent instead
  of the frame inferring it from a pane id it cannot settle.

## [4.0.2] - 2026-12-10

### Fixed

- **A frame launched inside another tmux no longer lends that server's pane id
  to every job it spawns.** A frame started from inside another tmux session
  inherited `TMUX` and `TMUX_PANE` into its own server environment, and tmux
  hands that environment to every job it runs. tmux sets `TMUX` for a job
  itself, but **not** `TMUX_PANE` — so each `display-popup` and `run-shell`
  read the inherited id and the caller-identity check answered a confident
  `True` about a pane the caller had never touched. Where that id happened to
  name a real pane of the frame, both of `current_plan`'s repair branches stood
  down and it fell through to a blocking terminal editor, which micro draws
  through `/dev/tty` — so the plan opened as a modal over the frame instead of
  in its plan pane. Every pane repair gated on a settled verdict was inert on
  such a frame for as long as it ran. The frame now clears both names from the
  server **and** session scopes, at server creation as well as at key-binding
  time, so the paths that reach creation without binding (`repair` via
  `ensure`, `wake` via `build`) are covered too.
- **`hive-ide plan` no longer draws an editor into a terminal it does not
  own.** A caller that is a job of this frame and claims no pane of it — which
  is what a popup is — now gets a refusal naming the reason and a repair
  command. A caller with its own terminal still gets its editor: the plan
  pane's own shell after the viewer is quit, and an ordinary outer tmux, both
  keep the behaviour they had.
- **`verify` reports a frame carrying another tmux server's identity.** The
  condition had been reporting green since the affected frame was launched,
  which is what let it sit unnoticed; an environment it cannot read is now
  reported as a skipped check rather than a pass.

## [4.0.1] - 2026-12-04

### Fixed

- **A wedged tmux server can no longer hang a UI path.** Every tmux call made
  from the sidebar, the new-session modal, the options modal and the popup
  sizer now carries a two-second bound; none of them had one. A server that had
  stopped answering froze the keystroke that reached it, with nothing on screen
  to say why.

  The two `display-popup -E` callers are deliberately left unbounded and say so
  where they are made: a popup blocks for as long as the person keeps it open,
  so a blanket bound would close a window mid-use.

- **A tmux query that could not be answered is no longer read as an empty
  answer.** The window lookup, the zoom probe and the client-size probe report
  "could not ask" distinctly from "answered with nothing", so a lookup never
  concludes that a session has no windows from a server it never reached. Each
  caller's inert branch already existed; it is reachable now.

- **`verify` reads the process table immediately before judging it.** The
  conversation-holder and missing-agent checks previously received a snapshot
  taken earlier in the command, before the per-session interpreter handshake and
  the terminal probe had run. A driver that exited inside that window was
  reported as holding a conversation it had already let go.

### Changed

- `verify` is internally thirteen named checks rather than one 286-line
  function. Its payload, its `ok` computation and every finding it reports are
  unchanged; what changed is that each check can be read, and tested, on its
  own. Doing so revealed five checks that no test had ever exercised through
  `verify` — the interpreter source handshake, user config findings, installed
  hooks, the dead-socket inventory and orphaned servers — which are covered now.

## [4.0.0] - 2026-12-03

### Removed

- **BREAKING: four published surfaces are gone.** Each had no caller and no way
  to acquire one, and each was kept through 3.x only because removing it forces a
  major:

  - `hive_ide.adapters` (`DefaultCommandSurface`, `DefaultPlanAdapter`,
    `DefaultWorkspaceAdapter`) — documented in CONTRIBUTING as the host
    extension point, but there was no loader and no entry-point group, so no
    host could actually supply one. The CONTRIBUTING reference goes with it;
    plugin entry points remain the real extension surface.
  - `hive_ide.activity` (`IdeActivity`) — the activity records a frame reads are
    written by `hook.py`, which never used this module.
  - the `record-error` command — its write half had no caller. `clear-error`,
    which reads, is unaffected and stays.
  - the `theme.agents.<id>.icon` config shim, which fed driver icons before
    `sidebar.icons.drivers`. `theme` itself is still read; only the shim is gone.

  Nothing in the frame, sidebar, nav or repair paths referenced any of them, so
  an installation that did not import them directly sees no behaviour change.

### Fixed

- **A popup was sized in cells instead of percent on macOS** — a production bug
  invisible from Linux. tmux runs format output through `strftime`, and the two
  C libraries disagree about a `%` emerging from inside a `#{?...}` ternary:
  glibc keeps it, BSD eats it. Measured on both platforms with identical
  commands on tmux 3.8, `#{?x,96%,52%}` yields `52%` on Linux and `52` on macOS.
  The `display-popup -w/-h` bindings were built in exactly that shape, so every
  popup on a Mac got a cell count — a 52-column box on a wide screen, and a
  "96%" mobile popup 96 columns wide. The ternary is now purely numeric with the
  literal `%` appended outside it, which measures identically on both.
- **A failed resume no longer starts a second conversation.** A resume that
  failed used to fall through to a fresh launch, silently abandoning the
  conversation the command named. The fallback is now gated on the launch kind,
  so only a launch that was already fresh can start one.
- **A claim probe that could not look everywhere answers UNKNOWN, never GONE.**
  Absence, an error and a confirmed negative are three states; only a confirmed
  negative may release a conversation's claim. A conversation claimed in two
  workspaces is now reported rather than resolved in favour of one, and only a
  driver that can answer for a session's own store may delete its claim.
- **A one-shot prompt is spent by the launch, not by tmux accepting the keys.**
  tmux accepting a `send-keys` says nothing about the driver having received the
  prompt, so a prompt could be marked spent and then lost.
- **A launch collision guard is told every conversation a command names**, not
  just the first, so a command naming several no longer slips past it.

### Changed

- **The mutation harness is one runner with mutants as data** (`tools/mutate.py`
  plus `tools/mutants/*.json`) instead of thirteen near-copies, and it moved out
  of `temp/scripts` along with the frame instruments, which no longer report a
  clean result they did not measure.
- **A repaint ceiling scales with runner load.** The window-switch repaint test
  bounded itself with a fixed five seconds, which on a contended CI runner
  measures the runner rather than the wake hook; it now uses the shared
  `tmux_wait_budget`, which stays at five seconds on an idle machine. Its
  assertions are unchanged.
- **Dead code removed** across the frame and sidebar: duplicate pane-pid
  readers collapsed onto one public reader, and an unreachable checkout-provider
  tail that could not be reached since 3.1.0.
- **A tmux socket directory is part of the address.** `-L <name>` resolves under
  `TMUX_TMPDIR`, so the frame, nav and relayout paths now pass the pinned
  directory explicitly rather than inheriting whatever the caller had — a wrong
  directory silently addresses a second, empty server.

## [3.1.0] - 2026-11-25

### Changed

- **No sidebar paint forks `git`.** The checkout icon on every row came from
  `inspect_linked_checkout`, which spends up to SIX `git` invocations per row at
  two seconds each, and the 5 s cache meant to cover that lived on the provider
  INSTANCE — while `canonical_frame` builds a fresh provider registry on every
  call. So every paint paid in full, and a window switch renders the same frame
  three times in three processes: `nav`'s pre-paint before the switch, the
  `session-window-changed` hook, and the destination pane's own first tick.
  Measured on a 14-session frame over 11 distinct checkouts, one frame cost
  116 ms of `git`; it now costs 9-15 ms with no `git` at all, three times over.

  The observation is cached per workspace beside the rest of that workspace's
  state, and only the refresher probes — in a VISIBLE renderer's own thread, so
  `git` is off the first paint and off the input loop as well, which draws before
  it reads keys. A pass is bounded, it probes only what the frame lists and only
  what has expired, and two sessions sharing a worktree share one probe.

  A miss is not an observation: a row whose checkout has not been observed draws
  nothing, rather than falling back to the session record's `worktree_ahead` and
  painting `shipped` over a checkout that has since gained unmerged work. Inside
  the draw age the observation is drawn as it stands, `shipped` included — a
  stale icon is wrong far less often than a blinking empty column is
  distracting, and it is evidence of what was observed, never a licence to skip
  `git status` before acting. `missing` is derived from a `stat` instead, so a
  deleted checkout is truthful immediately and a recreated one discards a cached
  `missing` rather than waiting out the age.

  **How stale a drawn icon may be is a separate number from how often one is
  re-probed** — 60 s and 3 s. They were one number at 5 s and 3 s, which looked
  like 2 s of slack; exercised in a live 14-window frame it was not. Across ten
  real switches the oldest cached observation reached 4.26 s, leaving 0.74 s, and
  a single switch taken while the machine was busy pushed a healthy checkout past
  the cutoff and blanked its column for three frames. The blank slot is reserved
  for a genuine unknown, not for a probe that is merely late, so a late probe now
  costs a slightly stale glyph instead of an empty one, and several missed passes
  running cannot empty the column.

  The same live run is what shows the switch itself is fixed: the arriving frame
  is drawn ONCE and is already final, where before it drew a blank checkout
  column and filled it in about 190 ms later. Keypress-to-painted went from a
  98/125/324 ms spread to 93/129/176 ms, and the pane stopped changing at the
  moment it was painted instead of 315 ms later.

  The cache file carries its version in its NAME and is disposable: absent,
  truncated, corrupt, an unknown version, an entry of the wrong shape or a
  timestamp from the future are all a MISS, never an error out of a paint — so an
  older hive-ide still running in a pane after an upgrade, and a downgrade with a
  newer cache present, both simply miss and re-probe.

## [3.0.0] - 2026-11-24

A session's conversation is now something it RECORDED, not something inferred
from the command it was last launched with — and a launch's destination is
decided by the driver that would run it. Both were read off a stored argv
before, and both are breaking: a session that moved conversations and left a
stale `--resume` behind no longer owns the conversation it left, and a launch
that cannot be shown to reach a conversation no longer speaks for one.

### Changed

- **A conversation claim is MADE, never inferred.** `agents.resume_ids[<driver>]`
  is the conversation a session is on, written at exactly two moments —
  creation or adoption, and the conversion of a pre-claim record — and nowhere
  else. Constructing the state object no longer acquires one. An ABSENT `agents`
  block is a record from before per-driver references, whose launch is its only
  claim; an EMPTY one is a session that had a claim and released it, and
  releasing is not an invitation to re-infer. A session that released a
  conversation is reported as being on nothing, not on its argv.
- **A launch's destination is selected once, by the driver.** The command's
  conversation comes from the resume strategy the driver declares, with the
  rendered argv only corroborating it — never from searching the argv for an id,
  which both over- and under-reported: a session NAMED after a conversation put
  the id in a command that could not resume it, while `agy -c` joins a
  conversation its argv never names. That one selection is then carried into
  validation, both collision guards, the command tmux is given, the cleanup
  afterwards and the launch gate's deferred re-check, so validation and
  execution can no longer disagree about the same instant.
- **A command whose destination cannot be established promises nothing.** A
  configured wrapper, a command carrying `--continue`, `-c`, `--last` or
  `--fork-session`, and a driver that declares id-resume while rendering no id
  are all UNKNOWN: no `wake` delivery, no history adoption. They are still
  GUARDED — a command that carries a conversation id, or that selects one on its
  own terms, is asked about by the collision guards exactly as before.
- **`chat` attaches to a backgrounded conversation instead of resuming it.** The
  direct path assembled its own command, so it could validate an attach and then
  run a resume: a second driver on a live conversation, which is the blank pane
  the holder guard exists to prevent.
- **A launch carrying a one-shot prompt refuses when its conversation is live in
  the background**, instead of resuming into it. An attach carries no argv, so it
  cannot deliver a prompt; the prompt stays unspent for the next real launch
  rather than being spent on a second driver. The foreground `chat` delivers no
  one-shot prompt at all — two overlapping calls would each carry it.
- **Only a launch this package itself defines may be re-rendered or vouched
  for.** A configured wrapper keeps its own executable and flags, and its
  conversations read UNKNOWN rather than being probed through this package's
  environment — a probe that would have reported a wrapper's LIVE conversations
  gone and deleted their references.
- The tmux window title is `<workspace> <host>`, without `IDE`.

### Fixed

- A conversation with 69 MB of history was one repair away from being replaced
  by a bare `claude --name`, because a reference the driver could not prove was
  treated as a reference that was gone. Unprovable and absent are now different
  answers, and the unprovable one declines to act.
- A session could be refused its own conversation by ownership it no longer
  held, and a stale argv was protected by ownership it could no longer win.
- Repair now releases a conversation stranded in a retired frame — found on a machine
  where a pre-2.0 tmux server had held a session's driver for 31
  days, so every `chat` hit the holder guard and every repair rebuilt a frame
  whose agent could not start. It stops a process only when provably
  unreachable, verified by identity through a pidfd immediately before the
  signal, and never a backgrounded session.
- `ps` truncated argv to `$COLUMNS` inside a tmux pane, which made the launch
  holder guard fail OPEN — the direction that lets a second driver start.
- Holder detection: an npm install runs an interpreter with the entrypoint as
  its first argument; a fork holds its own conversation, not the one it forked
  from; `--continue`, `-c`, `--last` and `--fork-session` name no conversation,
  so an id beside one of them is a prompt or a source; and a boolean flag before
  the session must not promote the prompt to a conversation.
- A malformed `resume` block (`"resume": "bad"`) raised out of every launch path,
  past the per-session handler that keeps one unreadable record from stopping a
  whole frame from opening.
- A Codex record saved before `--no-daemon` existed was read as a command this
  installation did not generate, which refused `wake` on every legacy session.
- A pending handoff and launch prompt could be erased without either reaching a
  driver, and a handoff could be delivered twice. Each launch now consumes only
  the input it actually carried, and never writes back a record that has been
  archived in the meantime.
- A screen too small for both the footer and the selection now spends its key
  hints on the selected row.

### Known limits

- A **configured** driver can describe a destination its command does not
  reach: a `resume_argv` with a conversation id baked in, Claude's
  `--fork-session` or Codex's `fork`, where the id names the conversation forked
  FROM. Such a command is classified UNKNOWN wherever the option is recognised,
  and is guarded conservatively either way — but a `wake` through a configured
  driver that forks can still report the conversation it was asked for. The
  bundled `claude`, `codex`, `antigravity` and `term` drivers are unaffected.
- `-c` is `--continue` to Claude and `--config` to Codex. It is read as a
  conversation selector for every driver, so a configured Codex command using
  `-c` for configuration is treated as unknowable rather than as the explicit
  resume it is. Refusing is the safe direction; the cost is a configured driver
  that loses `wake` and history adoption.


## [2.0.2] - 2026-11-17

### Removed

- The pre-1.0.70 snapshot icon migration. Saved snapshots are rewritten on
  open, and none older than 1.0.84 remains, so a stored snapshot is now read
  back unchanged.
- Dead legacy helpers with no callers: the old session-status write path, the
  read-modify-write circuit-breaker ledger (the breaker uses its append-only
  file), the pre-provider-registry sidebar mark wrappers, and two unused
  sidebar and repair helpers.
- Three unused imports.

Live compatibility paths stay: legacy record readers, legacy activity files,
the legacy socket address and binding stamp that running frames depend on, and
the positional argument forms tmux bindings may still call.

## [2.0.1] - 2026-11-15

2.0.0 was tagged but never published: its publish workflow failed the test gate
twice on a flaky test, so nothing reached PyPI. The tag is left in place rather
than rewritten, and this is the first released build of that work. Everything
described under 2.0.0 below ships here.

### Fixed

- The window-switch test no longer fails about one run in three. It asked
  whether a sidebar renderer was *running* when what it meant was whether the
  keep-alive had *painted the frame* — and those differ exactly when a renderer
  from the test's own setup is still alive. Timestamps settled it: the renderer
  predated the freeze that was supposed to make it impossible, so it had simply
  never exited, and a single sampled instant of "none running" had been accepted
  as proof.

  It now requires the renderer to be gone and to stay gone, and compares
  renderer process ids across the measurement, so only a newly started one
  counts as evidence. The assertions themselves are unchanged. Measured under
  identical load, back to back: the old test failed 3 of 10 runs, the new one 0
  of 10.

  No product code changed. The failure mattered because the publish gate runs
  the whole suite, so a test flaking one run in three could stop every release.


## [2.0.0] - 2026-11-15

A major version at the maintainer's request. Nothing here is breaking: the
sidebar change is behaviour-compatible, the caller-identity change is internal,
and the new socket address applies only to frames created from now on.

### Added

- A frame created from now on puts its tmux socket under `<state_home>/sockets`
  instead of `/tmp`, which is age-cleaned — `q /tmp … 10d` with the cleaner timer
  active on a stock Fedora — so a socket could be deleted from under a server
  that was still running with every pane in it. The exposed case is narrower than
  it sounds: tmpfiles removes an entry only when atime, btime, ctime AND mtime
  are all older than the age, and connecting refreshes atime, so a frame in use
  was never at risk. A frame nothing touches for ten straight days was.

  The address is recorded in the frame's own state, not inferred from the
  environment, and passed as `TMUX_TMPDIR` on every tmux call including the
  interactive attach: `-L <name>` resolves under it, so a frame that passed it on
  some calls and not others would not error — it would reach a second, empty
  server that looks exactly like a frame needing to be built.

  **A running server is never relocated.** An address already pinned is kept, and
  so is one where something is listening or where the probe cannot tell. Frames
  already running therefore keep their `/tmp` address until they are next built,
  so this does not close the exposure for an existing frame — it stops new ones
  inheriting it.

### Fixed

- An agent driving a long operation can open the supervisory board. The
  progress monitors refused with `409 caller_pane` on every run started from
  inside an ide session, because the environment could not prove the caller was
  not the pane being targeted — an agent has the markers but no `$TMUX` and no
  `$TMUX_PANE`, and a marker can be inherited from anywhere. The guard was right
  to refuse unknown; the evidence simply was not in the environment.

  It is in the kernel, which cannot be inherited: no ancestor of the caller is a
  pane's own process, and the terminal it is attached to belongs to none of this
  server's panes. Only a positive reading counts. No terminal anywhere in the
  ancestry, a server whose panes cannot be listed, and an ancestry walk cut short
  all stay unknown, because a process that double-forked out of a pane looks
  exactly like one that was never in it — and that verdict is what would let a
  helper replace the pane it is sitting in.


## [1.0.123] - 2026-11-14

### Changed

- The sidebar is now ACTIVATED BY HOOK rather than by polling, so switching to a
  window gets its sidebar in 4–5 ms instead of up to a second, and a hidden
  window stops doing work. Every ide window ran a shell asking once a second
  whether it was visible, and each probe spawned four processes: 276 process
  creations a second across 43 windows, measured idle, so that 42 of them could
  learn they were still hidden. The oldest such shell had burned over an hour of
  CPU.

  The switch hook now WAKES the pane's own keep-alive with a trapped `SIGUSR1`
  instead of restarting anything from outside, which lets the backstop sleep be
  30 s. Nothing is cleared and nothing is started from outside, so the blank pane
  that reverted the earlier `respawn-pane -k` approach cannot recur, and the
  earlier "just poll less often" attempt is not repeated either — that one left a
  switched-to window unresponsive for the length of the backoff, because the
  sidebar PROCESS exits when its window stops being current and the keep-alive is
  what restarts it.

  A frame that was already running when this lands keeps its old wrapper, because
  installing a new hive-ide does not replace a command already running in a pane.
  Those wrappers are reported stale and upgrade once through the respawn path that
  already existed for a changed source marker — never on a window switch. They are
  also never signalled in the meantime: `SIGUSR1` terminates by default, so
  signalling a wrapper without the trap would close its pane and take the session
  with it, and `wake` therefore reads a marker out of the pane's own start command
  rather than trusting the installed version.

### Fixed

- Visibility has three answers instead of two. The probe kills its own tmux client
  after 250 ms, and a failed read used to take the same long sleep as a window
  that is genuinely hidden — stranding a VISIBLE sidebar for the whole backstop
  with no further switch hook coming. A failed read now retries in a second.

- A wake delivered while the probe was still running is no longer dropped. The
  trap records it and the flag is checked immediately before sleeping, so a window
  you just switched to cannot wait out a 30 s backstop for a wake that already
  arrived.

- The orphan sweeper recognises both keep-alive generations. The new wrapper's
  preamble meant its shape check matched nothing the package builds, so an
  orphaned wrapper would never have been cleaned up and would have polled on
  forever. The preamble it accepts is spelled out exactly, so a shell merely
  storing the loop text in a quoted variable is still rejected rather than
  selected for cleanup.

## [1.0.122] - 2026-11-14

### Changed

- A warm `open` spawns 628 tmux processes instead of 769. `role_panes()` listed
  EVERY window in the frame just to turn a session id into a window id, then
  listed that window's panes — 141 calls in one `open`, so 282 subprocesses for
  this method alone. `list-panes -s` lists the whole session's panes at once,
  and a pane resolves its own window's `@hive_ide_session_id` through tmux's
  option hierarchy, so one listing answers both questions.

  Behaviour is unchanged, including on failure: a failed listing falls back to
  the two calls this method used to make. tmux exits non-zero both when the
  window is gone and when it could not be looked at, and those want opposite
  outcomes — absence licenses a rebuild, unknown must defer — so one failed
  listing cannot tell them apart while `windows()` plus the per-window pane
  listing can. Collapsing them remains a known weakness, and it stays owned by
  the observation-model work that has to answer it at every call site at once.
  The fallback spends its two calls only after the fast path has failed.

  The target is `={session}:`, not a bare name: `-s` lists the session of
  whatever `-t` resolves to, but `-t` is still resolved as a WINDOW target
  first, so a bare name matches a window of that name in whatever session tmux
  considers current. Reproduced on tmux 3.8 — with a decoy session holding a
  window named like the frame's session, the bare form returned the decoy's
  panes, and a successful listing of the wrong session reads as "no roles
  here", which would license rebuilding a healthy window.

  Panes also arrive without window identity, so the format carries `window_id`
  and they are grouped by it; only the selected window's roles are returned,
  and the selection is the window `windows()` keeps. Two windows sharing a
  session tag would otherwise be merged, reporting a window as holding roles
  that live in the other one — hiding a missing pane from repair and aiming a
  mutation at a window nobody selected.

  The session tag is read from each window's ACTIVE pane, because `@name` in a
  pane's format context resolves pane → window → session: a pane-local override
  is visible to `list-panes` but not to `list-windows`, whose context is the
  window and its active pane. Without that, an inactive pane in another window
  can claim the session and the two lookups disagree about which window owns
  it. Nothing in this package writes a pane-local session id, so this needs
  metadata introduced from outside it.

## [1.0.121] - 2026-11-14

### Changed

- A warm `open` spawns 769 tmux processes instead of 1025. `windows()` probed
  `has-session` before every listing, and the listing already answers that:
  tmux exits non-zero both when the server is absent and when the session is
  missing, and zero only when it is there. Since `windows()` runs 239 times in
  one `open`, that probe was 258 of the launch's 1025 subprocesses — a quarter
  of them spent asking a question the very next call answers.

  Behaviour is unchanged by construction: a failed listing already returned no
  windows, so absence and failure collapse exactly as before. That collapsing
  is a known weakness — a transient failure reads as "no window", and a caller
  that builds on absence would build a duplicate — but it predates this change
  and belongs to the observation-model work, which has to decide what unknown
  means at each of the dozen call sites rather than here.

## [1.0.120] - 2026-11-13

### Fixed

- Hook staleness is judged per session, not per server. `bind_keys` writes two
  kinds of state and tmux keeps them at different scopes — key bindings are
  server-global, hooks are per-session — and one stamp covered both. On a socket
  carrying two workspaces, one session's `bind_keys` updated the global version
  and the other session's stale hooks then read as current whenever their names
  were unchanged. Hooks now carry their own session-scoped stamp; the global one
  keeps its original job of tracking the key bindings, and `verify` now reports
  both independently — a frame can legitimately have current hooks and bindings
  last written by another workspace, and one combined answer could report either
  while hiding the other.

  The server-wide stamp is still used to judge a session that has none of its
  own, because every server in the field carries only that one and ignoring it
  would drop their upgrade warning — but only when it can be ATTRIBUTED, meaning
  the socket carries exactly one session. On a shared socket a sibling's refresh
  is not evidence about this session, which is the original bug walked back in
  through the migration door; found by a real two-session tmux test, which a
  mocked one cannot find because the mock decides the answer. A server with no
  attributable stamp is reported unknown rather than stale, so nothing is
  flagged with a remedy that cannot clear it.

## [1.0.119] - 2026-11-12

### Changed

- The interpreter handshake is asked once per interpreter instead of once per
  session. `inspect_interpreter` starts a whole interpreter to ask it its
  version, and `repair_all` asks once per session — so a 15-session workspace
  started 15 interpreters to ask the same `/usr/bin/python3` the same question,
  1.35s of a 4.06s warm `open` where the frame needed no repair at all. Cached
  for the life of the process, which is safe because an interpreter cannot change
  version underneath one and every caller is a short-lived command. A FAILED
  handshake is not cached, so a broken environment is re-tested rather than
  condemned for the rest of the run, and each caller gets its own copy so one
  caller's edit cannot rewrite what the next one reads. Warm `open` on a
  15-window frame measured 3.87s before and 2.58s after.

## [1.0.118] - 2026-11-11

### Added

- `hive-ide activate` installs this version's hooks on frames that are **already
  running**. A tmux server keeps the hooks it was given when it started and
  `bind_keys` only runs from `open`, so installing a newer hive-ide updated the
  CLI and left every live frame on the behaviour of whatever version opened it.
  1.0.117 shipped a fix for a frame held hostage by an idle narrow client, went
  out to PyPI and the whole fleet, and minutes later the same bug appeared on a
  frame whose server dated from 1.0.113 — correct, released, installed, and
  unreachable. It writes hooks, bindings and options only: no window is built,
  no pane respawned, nothing signalled, so it is safe against a frame somebody
  is working in. It then re-elects, because a frame stuck on an old election is
  stuck right now. `--all` sweeps every workspace on the machine, which is what
  a release runs after upgrading a host.

### Fixed

- `verify` reports a frame whose tmux server is behind this package, and fails
  its verdict on it. Nothing else could tell an upgraded package from a stale
  server, so the only way to discover one was to hit the bug it still had.
  Staleness is two independent signals, because each catches what the other
  cannot: a MISSING hook means a server older than the hook itself, and a
  `@hive_ide_bound_version` stamp that does not match this package means a
  server whose hooks are all named correctly and run the wrong thing — which is
  the common case, since a version usually changes what an existing hook does
  rather than adding a new one. Three states stay distinct: a frame that is not
  running, a server that cannot be read, and a server that answers with no hooks
  at all. Only the last is a finding; not running is not stale, and an unstamped
  server is not a mismatch.

## [1.0.117] - 2026-11-10

### Fixed

- Returning to a screen puts it back in charge of the frame. One frame carries
  several clients, exactly one of which sizes it; that one was elected by
  creation order, so a narrow screen that attached later owned the frame for as
  long as it stayed attached — however long it then sat idle. Coming back to the
  wide screen recovered nothing, because the only elections ran on attach and
  detach and the screen you return to never left, while `client-resized` cannot
  stand in: its terminal's size never changed, only which client tmux was
  listening to. A 49-column client holding a 203-column one hostage left the
  window below the mobile threshold, zoomed to a single pane, with no way back.
  Clients are now ranked by the screen in USE and the frame re-elects when you
  turn back to one: tmux names the triggering client to the hook that fires, and
  attaching, gaining focus and being typed into all stamp it, with focus,
  activity, creation and pid left as fallbacks for an election no such event
  triggered. Recovery is one keystroke, measured at about 160ms end to end.
- A terminal type tmux cannot drive no longer costs the whole frame. tmux loads
  terminfo for the terminal it is about to serve and refuses to run at all under
  one it cannot ("missing or unsuitable terminal: `<TERM>`"), so a single hostile
  value in the environment took down every session rather than degrading one.
  macOS `login` stamps each ssh ("network") tty with `TERM=network`, from the tty
  type in `/etc/ttys`, and no terminfo entry exists for it — so every remote
  `open` onto a macOS host failed with all of its sessions "failed". `open` now
  settles `$TERM` once at process entry, which covers every tmux the process
  spawns and the `execvp` attach that replaces it; the caller's own terminal is
  kept whenever the target host knows it, so a capable terminal is not
  downgraded, and nothing is substituted when no usable type exists.
- The fatal message for that case named the sessions rather than the cause. It
  repeated tmux's refusal once per session, which read as "my sessions are
  broken" and sent the reader to the session error store. It now states that the
  terminal is at fault, names the `TERM` in play, and gives the remedy, once.
- `verify` no longer reports a healthy frame while no session can open. It
  inspected the frame thoroughly and never the terminal, so it answered
  `ok: true` throughout an outage in which every `open` failed; an unusable
  terminal with no usable fallback is now a finding and fails the verdict.

### Changed

- `client-focus-in` and `client-active` are hooked again, as the election only.
  `client-focus-in` was removed in 1.0.86 for running a full relayout on every
  alt-tab, which is a hook storm; the election is a handful of tmux calls, and a
  relayout follows only when the controller actually moved. It has to follow one
  then: tmux preserves a zoom across an automatic resize, so a promoted screen
  would otherwise grow to its own size and stay zoomed to the one pane the mobile
  ladder left it on. Both hooks are needed — tmux asks for focus events only from
  a terminal that reports them, so on a web terminal or a bare tty focus never
  fires and typing is the only signal left.
- Terminal suitability is probed in a fresh subprocess per candidate rather than
  through in-process `curses`. Once `setupterm` has succeeded for one terminal,
  calling it again with an unknown one does not raise, leaves the previous entry
  in place, and `tigetstr` answers from it — so an unknown type was reported
  usable depending only on what had been checked before it. The verdict is
  cached, so the normal case costs one probe.

## [1.0.116] - 2026-11-08

### Changed

- A refused plan-pane operation now says WHO holds the lease and what to do
  about it, instead of only reporting `pane_leased`. The remedy is derived only
  from an owner label the package recognises (`hive-monitor:<skill>:<run>`,
  which yields `<skill> monitor --close`); any other label gets "Ask its owner
  to release it." rather than an invented command. `--force` is offered only by
  the commands that actually accept it — `pane-lease` has no such flag, and
  naming one it does not take sends the reader down a dead end.

### Fixed

- The real-tmux tests no longer fail on a loaded machine. Their deadlines now
  scale from a fixed base with the run-queue pressure per CPU, capped, and
  overridable with `HIVE_IDE_TEST_TIMEOUT_SCALE`; a load average that cannot be
  read falls back to the base rather than to an invented multiplier.
- The self-repair tests waited for only the agent pane to exec before
  asserting, while repair reads the working directory of EVERY pane. tmux
  returns from `new-window` before the pane's child has exec'd, and for that
  moment the pane's pid is a forked copy of the server, carrying the server's
  own working directory and environment. All three role panes are now waited
  for. This is a mitigation: three load-flaky self-repair tests have not been
  reproduced under 10 rounds at roughly 3.5x per-CPU load with a concurrent
  real-tmux session, so the root cause is still unproven.

### Removed

- Machine names from the test fixtures and from historic changelog entries. The
  guard that checks the published tree for them now covers Markdown and tests
  rather than only the package sources, because a source distribution ships all
  of them. It skips this repository's own `worktree/` checkouts, which no
  distribution contains, while still reading a package module of that name.

## [1.0.115] - 2026-11-08

### Added

- `hive-ide reap` removes the processes a dead frame leaves behind, and nothing
  else does. A tmux server whose socket file is gone keeps running with every
  pane it owned, and each sidebar keep-alive under it forks twice a second
  forever to ask a server it cannot reach whether its window is visible — found
  on one machine in 2026-11 as a server up 65 hours with 30 such shells. `verify`
  now reports them (`orphan_servers`, `orphan_shells`, `orphan_findings`),
  deliberately outside `ok`: an orphan is waste, not breakage, and failing `ok`
  would turn every ship's verify red on a machine that happens to have one.
  `reap` is a dry run until `--apply`, and it reports `spared` — processes that
  took a SIGTERM and were then deliberately left running because they answered
  again — so "killed" never includes something still alive. `open` sweeps dead
  socket FILES and kills nothing: a process may own live panes with someone
  attached, so ending one is a decision with a person behind it, not a side
  effect of opening a frame.

### Fixed

- The reaper no longer decides a kill from the process table's rendering. `ps`
  joins a command line with spaces and drops the quoting, so a boundary that
  mattered is already gone before any regex sees it: a socket path containing a
  space hid an attached client, a name containing a colon was truncated into a
  different socket, `-uL` and `-Lname` went unparsed, and a pane command's own
  `vim -S session.vim` or `-d` could rename or disguise the server that owned the
  frame. Each of those ends in the same place — SIGTERM to a healthy server with
  live panes and somebody watching them. The process table now only ENUMERATES;
  every judgement that precedes a signal reads `/proc/<pid>/cmdline`, which keeps
  argument boundaries, and parses tmux's option grammar rather than matching it
  (joined values, grouped short flags, the value-consuming globals, last flag
  wins, stop at the command word).

- An orphan is confirmed against the socket directory it actually probes, qualified
  by its mount namespace: `/tmp` inside a container or a `PrivateTmp` unit is not
  the `/tmp` the reaper is standing in, and a healthy server in another directory
  looks dead when probed by name alone. A relative `TMUX_TMPDIR` resolves against
  its own process's cwd, so it cannot be resolved from outside and is treated as
  unknown rather than guessed. An empty `/proc/<pid>/environ` is unknown too — the
  kernel serves zero bytes for a process whose memory is unreadable and for the
  whole fork-to-exec window, and reading that as "unset" resolved to the default
  `/tmp`, which read as agreement and cleared a kill.

- Reachability is re-asked immediately before each of the two signals rather than
  once for the batch, identity is confirmed by when a process started instead of
  by it out-aging the one selected (so a replacement spawned during a slow walk
  cannot inherit the verdict), and two processes claiming one socket name is a
  contradiction that resolves to unknown instead of to a kill. Every unreadable
  or ambiguous read routes to leaving the process alone, by construction.

## [1.0.114] - 2026-11-07

### Changed

- Several screens can share one frame again. `open` no longer attaches with
  `-d`, which detached whoever was already there (1.0.94). Every client now stays
  attached and exactly one of them — the most recently created — sizes the frame;
  the rest are flagged `ignore-size` mirrors, rendering the same windows live,
  truncated to their own terminal and pannable with `refresh-client -U/-D/-L/-R`.
  This keeps what `-d` was defending rather than giving it up: the pane-reflow
  people reported as the frame freezing came from two clients of different sizes
  both voting on geometry under `window-size latest`, and a client with no vote
  cannot flip anything, so a stale 126x33 beside a live 203x70 is now inert
  instead of destructive. `relayout` ignores mirrors when it chooses the
  canonical geometry, or it would have resized the frame to a mirror itself,
  bypassing tmux. The controller is elected from client CREATION order, never
  activity: `client_activity` is whole seconds, so a second screen ties with the
  first, and the tie handed control to the older, smaller screen. Elections run
  from the `client-attached` and `client-detached` hooks, ahead of relayout in
  both, and hold the workspace lock so two overlapping elections cannot leave two
  controllers. `open` demotes nobody before attaching — `execvp` replaces the
  process, so a demotion made there could not be undone if the attach then
  failed. `verify` reports a frame with no controller or more than one, instead of
  reporting a second client as a defect.

- `open` no longer starts every session's agent in the same second. The window it
  selects launches immediately; every other driver it would start waits a
  staggered turn behind `hive_ide.launch_gate`, three starts at a time. Selecting
  a waiting window releases it at once, so a queued agent is never something the
  user waits behind. Sessions that already have a window, sleeping sessions and
  terminal sessions are not staggered — they start nothing, or start a shell. A
  single relaunch (`wake`, `chat`) is never gated. Where the gate's module cannot
  be imported — a session pinned to another package source, or a source checkout
  whose `PYTHONPATH` the tmux server never saw — the driver starts ungated rather
  than not at all. A session carrying a handoff or a launch prompt is never
  queued, because that one-shot instruction lives only in the pane once the
  window is built. `verify` recognises a waiting gate as a pending launch rather
  than a missing agent. The launch order is planned before repair runs, so the
  windows repair builds are staggered too. A gate re-checks conversation
  ownership when it releases, so a conversation taken during the wait gets the
  "no agent" pane rather than a second driver, and a waiting pane refuses typed
  input (`driver-rename`, including `--force`) instead of reporting a rename no
  driver received.

### Fixed

- Stepping between sessions no longer shows the previous order for a moment.
  Only the displayed window runs a sidebar process, and the list is ordered by
  activity, so a backgrounded pane held the frame it painted when you last left
  it — stale on essentially every switch. The `session-window-changed` hook
  already repainted, but a hook necessarily fires AFTER the switch and pays a
  cold interpreter start, so the wrong order stayed on screen for that whole
  window (61ms measured idle, and longer on a loaded frame). `nav` now paints the
  destination before selecting it, from the process it is already running in, so
  the switch reveals a pane that is already correct. That repaint is bounded at
  200ms and abandoned if it overruns: the frame carries checkout decorations and
  `git_status` allows 2s per git call with no cache, so a stalled worktree must
  never hang a keypress. Over budget, the hook repaints exactly as before.
- The window-switch sidebar test identifies a running sidebar by PROCESS, not by
  a string in a command line. `pgrep -P <pane> -f hive_ide.sidebar` also matched
  the keep-alive's own forked subshells, which inherit the parent's entire argv —
  including the sidebar command it would run — so the check reported a sidebar
  that did not exist whenever one of the visibility probe's short-lived forks
  happened to be alive at that instant. Load-dependent: it passed alone, passed
  as its own file, and passed across the full suite by hand, while failing twice
  inside the release harness and blocking the 1.0.114 release.
- macOS pane ownership checks now read native process environments and direct
  children, so healthy panes are observable by repair and lease restoration.
  Arguments that look like environment assignments cannot supply pane identity.
  Repair reads one process snapshot and preserves the pane when its process tree
  is unobservable.
- Release tests use portable socket paths and file-descriptor checks. Real tmux
  tests use an isolated home configuration; vocabulary checks ignore build
  folders relative to the tree being scanned.
- `verify` checks whether each saved standard Codex executable accepts
  `--no-daemon`, and reports an actionable compatibility finding when it cannot
  confirm support. Unsupported clients never fall back to shared execution.
- Enforce Codex `--no-daemon` at execution as well as driver resolution, so
  legacy saved launch commands receive isolation even without a driver refresh.
  Other drivers and custom wrappers are unchanged.
- Window switches paint the sidebar before adopting the layout. Layout hooks
  share the CLI's workspace lock, preventing concurrent pane swaps from undoing
  each other and reducing contention during the initial repaint.

### Note

- Requires a Codex CLI supporting `--no-daemon` (live-tested with 0.163.0).
  Existing Codex processes need to exit and reopen to use isolation. Previously
  incorrect conversation bindings need a separate explicit repair; this update
  does not guess their intended owner or relax the idle guard. Custom Codex
  wrappers must provide equivalent isolation themselves.

## [1.0.113] - 2026-11-02

### Fixed

- A held conversation no longer costs the whole frame. `open` refused to build a
  window for a session whose conversation another process already held, and when
  that was every session on the workspace — a workspace of agent sessions — it
  built nothing and exited 2. One fleet machine was unopenable for three days.
  Such a session now gets its window WITHOUT a driver: the agent pane carries the
  sleeping message that names `hive-ide chat`, the sidebar marks the error, and
  the recorded error survives until a build or a relaunch settles it. The second
  driver is still refused — that part was never the bug.
- `chat` no longer starts a second driver on a held conversation. Its direct
  launch — the path taken when the session has no agent pane, or when the caller
  IS that pane — ran the recorded `--resume` argv in the caller's own terminal
  without the holder check every other launch path goes through. A driverless
  pane is exactly where a user is invited to run `chat`, so this was the first
  thing the new pane would have led them into.
- A driverless agent pane carries the reason it has no agent, in the pane. It
  used to show the sleeping message, which is untrue for a session that is not
  asleep and points at `chat`.
- The held-conversation refusal no longer tells the reader to run `hive-ide
  chat`, which now refuses too; it names `attach-conversation` with the session
  id filled in.
- A successful `chat` clears the recorded open error too, and launches the argv
  the record holds AFTER preparation rather than the one read before it: dropping
  a conversation confirmed gone rewrites the driver, so the launch would have
  resumed a deleted id while the stored session already said otherwise.
- A successful driver-bearing build clears the recorded open error whichever
  path asked for it. The clear lived in `open`, so `rebuild` — what
  `switch-driver` and `force-rebuild` call — left the old error standing after a
  successful switch away from the blocked conversation, and `verify` went on
  reporting a session that was already fixed. A driverless build keeps it:
  nothing is fixed yet.
- `open`'s fatal message now names each session and its reason. It reported only
  how many sessions had failed and pointed at `hive-ide verify`, while the reasons
  it already held were recorded and then dropped: the raise happens before the
  result is returned.
- `verify` reads back the recorded open errors (`open_errors`, `error_findings`)
  and no longer skips the conversation-holder scan when the frame is down. That
  gate blinded it in the one state where a holder is the answer — a holder is a
  process, so it outlives the frame — and `verify` answered `ok: true` to the very
  machine whose every open was being refused. A standing error now makes `ok`
  false.
- The recorded error's recovery line no longer names the session directory and
  the package source whatever the cause; it points at the detail, which says what
  actually happened.
- `socket_path` is resolved in one place (`SocketReaper.default_directory`) so
  the frame and the socket reaper cannot drift, and both now document why
  `TMPDIR` is not part of that resolution: tmux does not read it, so adding it
  would point the package at a directory tmux never uses on every macOS GUI and
  launchd session, and the caller-identity verdicts — which compare a real
  `$TMUX` against this path — would stop recognising the caller's own server.

## [1.0.112] - 2026-10-31

### Fixed

- `plan` can now activate a plan-pane change on a pane that is already running
  a viewer. `current_plan` checked for a running `micro` BEFORE the respawn
  branch, so such a pane was only steered (`set readonly true`) and never
  rebuilt — the launch flags a new build would use could never reach it, and
  activation meant quitting the editor by hand. The pane's viewer argv is now
  read from procfs and compared against the flags this build would launch, as a
  contiguous run rather than as loose tokens, so `micro -readonly true -mouse
  true -backup false` is not mistaken for a current `-mouse false`. A viewer
  whose flags predate the build is reported as such, and rebuilding one
  requires `--force`: a respawn kills the pane, and the README documents
  editing in it via `set readonly false`, a runtime change that never reaches
  the launch argv, so an automatic rebuild could discard unsaved edits. A pid
  or cmdline that will not read counts as current, never stale — an unknown
  must not cost a pane.
- Installing a new hive-ide now reaches a running tmux server's key bindings.
  `bind_keys()` ran only from `resume`, `working_dir_set`, `force_rebuild`,
  `source_set` and a frame build, so after an install the server kept the
  bindings of the build that started it — after 1.0.111 that left the plan pane
  with the mouse released and no wheel at all, the exact regression those
  bindings exist to prevent, and they had to be applied by hand. `bind_keys()`
  now stamps the build it bound into `@hive_ide_bound_version`, and
  `ensure_key_bindings()` re-binds when that stamp does not match the running
  package. It is called only where there is a frame to bind, so a `plan` about
  to open a terminal editor outside the frame does not reach for tmux.
- `plan` no longer returns silently with exit 0 on the steer path, which read
  as a no-op. A command in `QUIET_SUCCESS_COMMANDS` may now say what it did, so
  `plan` reports whether it steered, respawned or opened a terminal editor —
  and, for a steered viewer, that its launch flags are older than this build.

## [1.0.111] - 2026-10-28

### Fixed

- The plan pane no longer lets its editor own the mouse. `micro` requests
  any-event mouse tracking (SGR mode 1003), so tmux forwarded every motion over
  the pane to it and a drag became micro's own selection rather than tmux's,
  leaving the pane neither copyable nor scrollable the way the others are. The
  plan pane's viewer is now launched with its mouse handling off as well as
  read-only: `micro -readonly true -mouse false`, and `vim`/`nvim`/`vi`/`gvim`
  `-R -c 'set mouse='`. Unknown editors are still launched unchanged, and the
  editable plan/task/scratchpad popups are unaffected. Steering an
  already-running micro deliberately does NOT touch `mouse`: micro's `set`
  writes a global option through to the user's `settings.json`, so the launch
  flag is the only safe lever and an open pane keeps its mouse until it is
  reopened.
- The wheel keeps working now that a viewer can decline the mouse. tmux 3.7's
  default `WheelUpPane` forwards the event to any pane on the alternate screen
  whether or not it asked for the mouse, so such a pane scrolled nowhere at all.
  Root `WheelUpPane`/`WheelDownPane` bindings restore the pre-3.7 fallback —
  arrow keys for an alternate-screen pane with no mouse grab — and leave
  `send-keys -M` untouched for every pane that does grab it, including the
  sidebar and agent panes.

## [1.0.110] - 2026-10-27

### Fixed

- `Frame.pane_hive_ide_env` reports unknown (`None`) while the pane's pid is
  still tmux's pre-exec fork (process name `tmux: server`; procfs `comm` on
  Linux, `ps` elsewhere). That fork carries the server's environment, so repair
  could read it as a confident, stale identity for the agent pane.
- A hidden window's sidebar no longer loses its sessions when the window is
  resized while nobody is painting it ("footer only, or one session" on switch
  back, until wake repaints). Every window switch (`relayout --mode adopt`) and
  client resize (`snap`) resizes hidden windows too. On tmux's normal screen a
  full-height frame keeps its bottom: narrowing reflows and splits every
  full-width row, and shortening drops rows from the top once it passes the
  cursor on the last row. Frames now draw on the alternate screen, which tmux
  never reflows, and park the cursor at home, so a shrink trims padding and the
  footer instead of sessions. A sidebar also re-homes the cursor as it exits.

## [1.0.109] - 2026-10-23

### Fixed

- A driver launch now sets its PATH inside the pane command (`/usr/bin/env
  PATH=<path> sh -c …`, plain `env` where `/usr/bin/env` is missing) instead of
  with `tmux -e PATH=`. tmux sets the PATH of a pane spawned by an unattached
  client from that client after applying `-e`, so 1.0.108's fix was discarded
  in exactly the daemon case it targeted and `wake` from launchd still exited
  127. Sleeping and pane-lease launches are unchanged.

## [1.0.108] - 2026-10-23

### Fixed

- Agent launches (window build, agent-pane relaunch, `wake`) carry a PATH that
  can find the driver: the tmux server's global PATH, with the per-user bin dirs
  (`~/.local/bin`, `$PIPX_BIN_DIR`, `$PNPM_HOME`, the npm prefix `bin`) appended,
  or the client's PATH with them in front when the server reports none. A pane
  spawned by an unattached client gets that client's PATH, so `wake` run from a
  launchd daemon on macOS started `claude` without `~/.local/bin` and exited 127.
- `wake` no longer reports a launch that failed as woke. It watches the agent
  pane for up to 2 s; a driver that exits at once (the `driver command failed`
  marker, or a dead pane) returns `launch_failed` with exit 1 and the session
  goes back to sleep.

## [1.0.107] - 2026-10-23

### Added

- `hive-ide wake --session=<ID> --prompt=<TEXT>` wakes a sleeping session and
  resumes its conversation with a one-shot launch prompt (`claude --resume <id>
  <TEXT>`, `codex resume <thread> <TEXT>`), through the ordinary window build or
  agent-pane relaunch. Nothing is typed. It prints one JSON object and refuses
  with exit 2 (`not_sleeping`, `unknown_session`, `bad_prompt`,
  `driver_unsupported`) before changing anything; a failed launch exits 1 and
  puts the session back to sleep. `capabilities` reports `wake-prompt`.

### Fixed

- Building a sleeping session's window no longer drops a pending handoff or
  launch prompt: the sleeping window launches no driver, so the prompt now waits
  for the next real launch instead of being discarded undelivered.

## [1.0.106] - 2026-10-23

### Added

- `hive-ide create --driver=claude|codex --prompt=<TEXT>` gives a session its
  first instruction at launch: the first launch passes it to the driver as its
  initial prompt argument (`claude <TEXT>`, `codex <TEXT>`), then it is dropped so
  a relaunch never repeats it. A handoff prompt still wins when both exist. It is
  refused for other drivers, with `--adopt`, and for a value starting with `-`
  (the driver would read it as an option), longer than 4000 characters, or
  carrying control characters other than newline and tab. `capabilities`
  reports `launch-prompt`.

### Removed

- `hive-ide nudge`, which typed a caller's line plus Enter into an agent pane.
  Relay delivery is native now (Codex `codex queue`; Claude's asyncRewake waiter
  and courier), and a disposable session that needs a first instruction gets it
  through `create --prompt`, so nothing types into an agent pane any more.
  `capabilities` no longer reports `nudge`. The pane and driver gates it shared
  stay, used only by `driver-rename` (a rename the human asks for in their own
  pane); the human-input check and the line-safety rules, which only `nudge`
  used, are gone with it.

## [1.0.105] - 2026-10-22

### Fixed

- `test_switching_windows_shows_the_right_order_and_never_blanks_the_pane` no
  longer fails on a loaded machine. It told a woken sidebar from an unwoken one
  with a 250ms stale-order budget (a working wake measured 259-633ms under load).
  It now freezes the left window's keep-alive, so only the wake hook can repaint
  it: the correct order arriving at all (5s ceiling) proves the wake, with no
  blank frame and an unchanged pane pid. Its setup waits on real conditions
  (laid-out column painted, sidebar process exited) instead of fixed sleeps.
- A Codex turn that ends in an error (an API 400, a usage limit) no longer reads
  as `working` forever. Codex runs no hook for a failed turn — no `Stop`, and its
  hook events have no failure event — so the status left by `UserPromptSubmit`
  never changed and anything holding work for an idle agent held it indefinitely.
  The prompt hook now records Codex's `turn_id`, and status readers (`nudge`, the
  sidebar) close that turn when Codex's own rollout records its end
  (`task_complete`, which Codex also writes after an error, or `turn_aborted`).
  A rollout that cannot be read is unknown and changes nothing.
- `test_deferred_driver_switch_completes_from_outside_on_the_marker` no longer
  flakes. tmux returns from building a pane before the pane's child has exec'd,
  and for that moment `#{pane_pid}` is a forked copy of the tmux server carrying
  the test process's environment — another session's `HIVE_IDE_SESSION_ID` when
  the suite runs inside an ide pane — so a repair that read it then saw a "stale
  agent environment" and rebuilt a healthy window. The test (and the shared live
  fixture) now waits, with a deadline, for the agent pane to carry its own
  session id before repairing.

## [1.0.104] - 2026-10-22

### Added

- The chat pane's title names the session's relay agent — `HIDE (Lenka)` — so a
  window says which agent it belongs to. The relay name is how these sessions are
  referred to in conversation, and until now the mapping existed only in the relay
  board's output. A session with no relay label shows its name alone rather than
  empty brackets, which is the common case rather than an edge one. The sidebar and
  the plan pane are unchanged; this is the chat pane only.
- Setting a label repaints the pane titles in the same call. The label is written
  by relay registration long after the window was built, so without this the name
  appeared only on the next rebuild. Recording the label no longer depends on a
  frame being up, so labelling a sleeping session still works.

### Fixed

- Retitling reports whether the titles were actually written. The results of the
  tmux writes were discarded, so a caller was told the panes had been retitled even
  when every write failed against a wedged server.
- The tmux calls made while retitling are bounded. They run while the workspace
  mutation lock is held and tmux has no timeout of its own, so an unresponsive
  server could hang the call indefinitely and block every other command and hook
  waiting on that lock — which no exception handler can recover from.

### Note

- The relay label is sanitised and length-bounded before it reaches the title.
  `pane-border-format` renders the title through a format string, where `#` opens a
  format or style sequence, so a `#` arriving from registration would distort the
  border rather than print; and the chat pane's border is narrow enough that a long
  name would crowd out the session name it annotates.

## [1.0.103] - 2026-10-22

### Fixed

- The test suite no longer leaves tmux sockets in the machine's own tmux
  directory. tmux keeps the socket FILE after its server exits, and a test's
  `kill-server` does not remove it, so every test that started a real server
  dropped one file that nothing in the suite ever collected — 462 had accumulated,
  which is not merely untidy: it made the socket listing unusable for reading a
  real frame. The whole run now gets its own private tmux directory, so nothing a
  test starts can reach the real one even when its teardown never runs at all.
- `verify` reports a half-built window: one pane, no role tag, which is a build
  that created the window and then aborted before tagging it. Nothing maps a
  session to an untagged window, so it can never be opened from the sidebar while
  its sidebar loop keeps probing tmux once a second. The finding names the window
  and the command that closes it.
- `verify` reports how many of this package's socket files have no server behind
  them, as inventory rather than a verdict — a dead socket file is clutter, not a
  fault. The count is taken independently of what the reaper may delete right now:
  reporting the reaper's candidates instead answered zero on an afternoon that had
  just produced 150, because candidates exclude anything under an hour old and stop
  at the removal cap.
- A failed pane scan is now distinguishable from a clean frame. The scan returned
  an empty list when it could not run at all, which `verify` read as "nothing
  found" and reported as healthy; it now marks the run incomplete instead, so a
  check that never ran cannot pass.

### Note

- The run's tmux directory is created atomically and privately rather than at a
  predictable path. A predictable one could be pre-created by another local user
  with the per-uid subdirectory symlinked at the real tmux directory, which would
  have pointed the suite's own cleanup at it. The cleanup also no longer follows a
  symlink or addresses anything that is not a socket.
- That directory is placed under `/tmp` rather than the platform temporary
  directory, which is long on macOS: a unix socket path is capped near 108 bytes
  and tmux appends its own per-uid path, so honouring the platform value makes
  real-tmux tests fail to start instead of being isolated.

## [1.0.102] - 2026-10-22

### Fixed

- A session moved into the background can be opened again. A backgrounded driver
  runs under its own detached host, which holds the conversation exactly as an
  abandoned driver does — so the holder guard added in 1.0.96 refused to open it,
  and the recorded error told the user to stop the process, which would have killed
  the running session. A background session is now attached rather than refused:
  the launch becomes the driver's own `attach` against the live session instead of
  a second `--resume` that would never paint.
- Being reparented to init is no longer read as abandonment on its own. A
  background host is detached deliberately, so `ppid 1` is its normal state; the
  orphan shape now requires that the holder is not a background host. The original
  fault — a driver left holding a conversation with nothing owning it — still
  reports as an orphan and still refuses a launch.
- The exemption covers the whole background process tree, not just the host. The
  host spawns the real driver as its child, and that child is often recognisable on
  its own (an npm-installed driver runs as `node …/cli.js --session-id <ref>`)
  while carrying no marker of its own, so exempting only the host left the child
  refusing the launch — the same lockout one process down.
- A failed window build no longer leaves a half-built window behind. The refusal
  raises after the sidebar pane exists but before the panes are tagged, and an
  untagged window can never be selected, because nothing maps a session to it. Each
  retry therefore added another, each re-probing tmux once a second; fourteen
  accumulated for one session before this was found. The window is now torn down
  and the error still propagates.
- `verify` no longer reports a backgrounded session as a conversation holder.
  Holder findings fold into the `ok` verdict, so a frame was marked unhealthy for
  using a supported feature, and the remedy printed alongside it was to stop a live
  process.
- An attach no longer consumes a handoff it never delivered. The attach carries no
  handoff prompt, so the record is left pending for the next real launch instead of
  being cleared as though it had been sent.
- Attaching uses the driver's configured executable rather than a bare command
  name, so a driver pinned to an absolute path or a wrapper is not bypassed via
  `PATH`.
- The background-host marker is matched by argv position rather than as a substring
  of the whole command line. A conversation reference beside the words
  `bg-pty-host` in a prompt previously read as a background session, which both
  waved a genuine second driver through and selected `attach` when there was
  nothing to attach to.

## [1.0.101] - 2026-10-22

### Fixed

- Codex panes now launch with `--no-daemon` (`codex --no-daemon`, `codex resume
  --no-daemon -C <dir> <id>`) for new sessions, resumes, driver switches and
  respawns, so they run without the shared app-server daemon. Hooks used to run
  inside that daemon with the env of whichever pane started it, so every Codex pane
  reported that pane's `HIVE_IDE_SESSION_ID`/`TMUX_PANE`; now hooks carry the pane's
  own identity. `codex queue` still reaches the pane. A configured `codex` command
  keeps the flag and is not given it twice. Existing panes pick it up on their next
  restart or resume.
- The Codex status hook now accepts a new conversation started in the session's own
  working directory (not only under the workspace folder), so Codex sessions whose
  workspace differs from their working directory get a status file with their
  conversation reference instead of being dropped silently.
- `nudge` and driver rename pause 0.5 s between the typed text and Enter; Codex
  treated the burst as a paste and swallowed the Enter, leaving the text unsent.

## [1.0.100] - 2026-10-22

### Changed

- `nudge` and `driver-rename` decide from hook state and never read the screen.
  Screen checks failed on narrow (down to one column) or hidden panes and refused
  safe sessions. Claude is allowed working or idle, refused as `claude_dialog_open`
  while a dialog-type Notification is its latest hook event and as `state_unknown`
  before any hook has reported; Codex still needs hook idle proof (`codex_not_idle`)
  unless `--force`. A recent human keystroke refuses as `human_recent`; an
  unobservable client list no longer refuses when hook state proved safety (it still
  does for a forced Codex nudge). Results carry `basis: "hooks"`. Known limit: a
  human draft left in the composer more than 60 s ago is not detected.

## [1.0.99] - 2026-10-22

### Fixed

- `hive-ide nudge` and driver rename refused live Claude panes as
  `claude_composer_not_recognized`: current Claude Code prints the session name
  inside the composer's top rule, which the rule pattern rejected. A rule may now
  carry one inset label; drafts, dialogs and unrecognised screens still refuse.

## [1.0.98] - 2026-10-22

### Fixed

- `hive-ide nudge` refused every live Claude and Codex pane as `agent_not_running`.
  Agent panes run under an `sh -c` wrapper, so tmux reports the pane command as
  `sh`. The pane gate now treats a shell as "no agent" only when the pane process is
  not that wrapper or the wrapper has no non-shell child; an unreadable process table
  refuses as `pane_unobservable`. Works on Linux and macOS (`ps`, time-bounded).

## [1.0.97] - 2026-10-21

### Added

- Session labels: a small generic key -> short-text map on each session record
  (at most 8 keys, strict key pattern, values at most 32 printable characters).
  `hive-ide label --session-id=<ID> --key=<KEY> (--value=<V> | --clear)` sets
  or clears one under the same workspace lock the hooks write under, so a
  concurrent hook cannot overwrite it. The session card shows one row per label.
  Records written before this release read as having no labels; no migration.
- Turn sequencing in hook state. `UserPromptSubmit` opens a numbered turn,
  `Stop` records the turn it closes and whether it is part of a stop-hook
  continuation; a `Notification` records its type. The status document carries
  `turns`, and idle proof is recomputed from it on every read (never
  persisted), accepting a `waiting` status or the `idle` it becomes once the
  window is viewed. `Notification` and `SessionStart` never count as idle proof.
- `hive-ide nudge --session-id=<ID> --text=<LINE> [--force]` types one
  caller-supplied constant line plus Enter into the agent pane and returns a
  structured `{sent, reason}`. The text is passed to tmux after `--` and may
  not start with `/`, `!`, `#` or `-`. Claude needs no turn state (it queues
  input) but is refused while a permission-type notification is its latest
  event, while a dialog shows, or unless its input box is recognised and empty.
  Codex is nudged only on hook idle proof plus its empty-composer screen
  signature, or with an explicit `--force` (which skips only those two checks).
  Every driver is refused on a recent human keystroke in the pane, copy mode, a
  dead pane, or an agent that has exited to a shell. tmux probes time out.
- `capabilities` reports `labels`, `nudge`, `turn-sequencing` and
  `driver-rename-guard`.

### Changed

- `driver-rename` no longer types `/rename` into a Codex pane mid-turn, where
  it interrupted the running turn. It now refuses unless Codex is provably idle
  or `--force` is passed, and for every driver it refuses a dead, shell, or
  copy-mode pane; for Claude it also refuses an open dialog or a non-empty
  input box.
- `status-event` keeps the hook's turn sequence instead of dropping it.

### Note

- Idle proof starts accumulating with this release. An existing Codex session
  needs one prompt -> Stop cycle after upgrading (and after `hook-setup` is
  current) before it is provably idle; until then nudge and `driver-rename` to
  it are refused unless `--force` is passed. A new Codex session is likewise
  not idle-proven until its first turn ends.

## [1.0.96] - 2026-10-14

### Added

- A second agent will not be started on a conversation another driver already
  holds. Nothing used to stop it: both the agent-pane respawn and the window
  build launched a driver with the session's conversation reference without
  asking whether one was already attached to it, so two drivers could own one
  conversation — which is how a session ends up accepting input and never
  answering. The check sits at the single point both launches pass through, and
  the refusal names the holding processes rather than just declining.
- `verify` reports three states it previously could not observe, each of which
  it used to call healthy: sessions sharing the tmux socket that no session
  record claims, a conversation held by a driver outside its own agent pane,
  and a session whose agent pane holds no driver at all because it exited or
  was never started.
- `verify` distinguishes a check that failed from one that never ran. When the
  process table cannot be read it reports `incomplete` and is not `ok`, instead
  of reporting a healthy frame on evidence it never gathered. Unmanaged
  sessions are inventory rather than a failure, so they are listed without
  making a frame unhealthy.

### Note

- Ownership is established from the process tree, so a conversation reference
  that merely appears in a prompt is not mistaken for a driver holding it, and
  a pane whose owning process cannot be identified does not refuse a launch on
  a guess — an unobservable pane lets the launch proceed, while `verify`
  refuses to call a frame healthy on a check it could not run.

## [1.0.95] - 2026-10-13

### Fixed

- Switching sessions no longer blanks the sidebar. The repaint added in 1.0.91
  worked by respawning the pane, and `respawn-pane -k` clears a pane before
  anything redraws it — so every window switch showed an empty sidebar for about
  400ms while a shell probe and an interpreter ran. Measured from the instant of
  the switch (blank / stale order / correct frame): 0/1492/1504ms with no repaint
  at all, 401/60/413ms with the respawn, 0/61/74ms now. The switch instead renders
  the frame and writes it to the pane's tty, where the pane's own process writes,
  so it is drawn over the stale frame — nothing is cleared and nothing is started
  inside the pane.
- A repaint will not write to a pane it cannot still prove is the live sidebar. A
  pane kept after its process exits still reports its old tty while tmux has closed
  that pty, and the kernel may hand the same `/dev/pts/N` to the next pane, so the
  reported path can belong to something else entirely. The descriptor is opened
  first and the pane's liveness, role, session and tty are re-checked while it is
  held.
- The repaint cannot hang a tmux hook or leave half a frame on screen: the write is
  non-blocking and counts only when the whole frame went out, otherwise the pane's
  own next repaint handles it.

## [1.0.94] - 2026-10-13

### Fixed

- Test-only: three pane-lease tests waited on a file's EXISTENCE and then read it,
  which races the write that follows the open — the file is there before its
  contents are. Reliable on an idle machine, reliable the other way on a loaded
  one: it failed the 1.0.93 publish in CI while the same suite passed locally.
  They now wait for the contents.

### Note

- **1.0.93 was tagged but never published.** Its CI test job failed on the race
  fixed above, so the publish job never ran and PyPI has no 1.0.93. The tag is
  burned and will not be retargeted. 1.0.94 is therefore the first installable
  release carrying the `attach -d` one-client fix described under 1.0.93 below.

## [1.0.93] - 2026-10-13 — tagged, never published

### Fixed

- `open` now attaches with `-d`, taking sole ownership of the session. Every
  previous `open` left another client attached and nothing reaped them: found
  two clients on most frames across four machines and three on one, the oldest
  idle for 6.4 days. With `window-size latest` the window sizes itself to
  whichever client was active most recently, so a stale 126x33 beside a live
  203x70 made the window flip geometry and reflow every pane — which is what
  people reported as sessions freezing.
- `verify` reports a frame with more than one attached client, with each
  client's size, instead of leaving the condition invisible.

## [1.0.92] - 2026-10-13

### Fixed

- A long turn no longer renders as an idle session. The agent hook writes
  `working` once, at the turn boundary, and does not write again until the turn
  ends, so the status record ages at exactly the rate the agent is busy. The
  sidebar blanked the dot once that record passed 15 minutes — so a session
  grinding through a 25-minute test suite showed no status glyph at all, which
  is what an idle session shows, and what a session whose agent has died shows.
  The glyph now stays and dims instead, and the row's relative time reads as
  "working, 25 minutes in" rather than "idle since 25 minutes ago".

## [1.0.91] - 2026-10-13

### Fixed

- Switching to a session no longer shows that window's sidebar in a stale
  order. Only the displayed window runs a sidebar process, so a backgrounded
  pane keeps the frame it last painted, and the list is ordered by activity —
  so the frame goes out of date while you are away. The window's keep-alive
  shell re-probed just once a second, leaving the old order readable for
  around 1.5s after every switch, which read as the sidebar sorting itself
  differently per session. The frame's `session-window-changed` hook now wakes
  that window's sidebar pane, cutting the stale frame to about 50ms. The
  respawn goes through the role-pane path rather than a bare tmux
  `respawn-pane`, so the pane is found by its `@hive_ide_pane` role (pane order
  drifts, and `relayout --mode=adopt` re-sorts panes on this same hook) and is
  relaunched with its own session's `HIVE_IDE_*` values instead of whichever
  identity the tmux session environment is holding.

## [1.0.90] - 2026-10-12

### Added

- `plan-set --defer-pane` links a plan even while the plan pane is leased,
  leaving the repaint to lease release and reporting the lease under
  `pane_refresh_deferred`. An ordinary plan change is still refused, because a
  borrower's pane is restored from the session record; the exception is for a
  caller FOLLOWING a rename, such as a plan volume roll, where refusing left the
  record pointing at a path that no longer existed.
- `capabilities` advertises the `plan-set-defer-pane` feature, so a consumer
  gates on what the running CLI actually supports instead of inferring it
  from a version number.

## [1.0.89] - 2026-10-09

### Fixed

- The sidebar's `leased` plan state no longer reuses the `working` status arrow.
  One glyph meant two unrelated states, told apart only by colour and column; a
  leased PLAN pane now shows its own icon.
- `SidebarGrid.cell_width` measures emoji presentation as two cells. U+1F441 EYE
  is East_Asian_Width Neutral, so an icon using it measured one cell while every
  terminal draws two, padding its column one past every other icon.

### Added

- The `monitor` activity icon ships as a package default, in emoji presentation,
  so consumers no longer seed it per machine.

## [1.0.88] - 2026-10-08

### Fixed

- Ordinary PLAN pane mutations now reap dead leases and restore pane settings
  before replacing content, preventing later repair or release from killing
  the recovered editor through a stale lease.
- Lease child arguments containing semicolons, spaces, quotes, or shell syntax
  are passed literally through tmux's command parser.
- New lease tokens start with `t`, preventing leading dashes from breaking
  `pane-release --token TOKEN`. The supported `--token=TOKEN` form also accepts
  older tokens beginning with a dash.
- Lease restoration preserves inherited `remain-on-exit` settings by removing
  the temporary pane override, and restores explicit pane values such as `failed`.

### Added

- Public PLAN pane leases: `pane-lease`, token-protected `pane-release`,
  `pane-status`, and a pinned-interpreter `capabilities` probe. A package-owned
  tty supervisor restores the currently linked plan after child exit or release;
  repair and reacquisition recover a dead supervisor.
- Live lease protection for plan changes, repair, missing-pane restoration, and
  rebuild, with an explicit `--force` override that retains the caller-pane guard.
- `HIVE_IDE_PANE_ROLE` on every pane spawn and `HIVE_IDE_PANE_LEASE` for borrowed
  commands; sidebar `▶` lease indicator and `<prefix> m` lease focus. Plan focus
  (`<prefix> g`) does not send editor commands while the pane is borrowed.

## [1.0.87] - 2026-10-05

### Fixed

- Waking a sleeping agent from the session options menu always refused with
  "the agent pane is idle but this command may be running inside it". The menu
  runs in a tmux popup, which has `$TMUX` but no `$TMUX_PANE`, so the
  caller-identity verdict was "cannot tell" and the relaunch declined itself.
  When tmux places the caller on this server and gives it no pane, the caller is
  not in a pane here and cannot be the pane being respawned. `$TMUX` is required
  for this, not the `HIVE_IDE_TMUX_SOCKET` marker, which a process can inherit
  from elsewhere — so marker-only evidence still defers, and the repair
  self-guard is unchanged.

### Added

- Abandoned tmux sockets are swept when a frame opens. A socket file outlives
  its server, so every workspace that has ever opened a frame and every test run
  leaves one behind; one machine had 934 entries, most of them dead.

  Deleting a live server's socket would cut off every client attached to it, so
  the sweep is timid by construction. A file is removed only when all of these
  hold, and any one that cannot be proven keeps it: it sits directly in this
  frame's own tmux directory; its name is one this package hands out; it is a
  socket by `lstat`, not a symlink, file or directory; it is owned by this user;
  it is not the socket in use; it has not been touched for an hour, so a server
  binding now is not caught mid-start; connecting is explicitly refused, any
  other error being unknown; and its device, inode and mtime are unchanged when
  re-checked immediately before the unlink, so a server that starts while the
  sweep is deciding is skipped rather than deleted.

  The sweep is bounded, each removal is independent, and `open` swallows every
  failure — a socket left behind costs nothing but clutter.

## [1.0.86] - 2026-10-04

### Fixed

- Repair could kill the agent that invoked it. `repair` runs from inside the
  session's own window when the Hive skill calls it from the agent pane, and
  three of its branches (agent pane missing, agent environment belonging to
  another session, any pane cwd deleted) rebuilt the window: build a replacement,
  `kill-window` the old one, agent dead with exit 137. `Frame.rebuild` now asks
  where the calling process lives before it builds anything, and the answer is
  tri-state and fails closed. `$TMUX_PANE`, `$TMUX` and the IDE marker
  `HIVE_IDE_TMUX_SOCKET` are combined: "outside" (the only verdict that permits
  a kill) requires either no tmux evidence at all or the marker and `$TMUX`
  agreeing on a different server (compared by full socket path, honouring
  `TMUX_TMPDIR`), "inside" requires the evidence to agree on this server and the
  pane to be listed in the window, and every partial or contradictory reading —
  a pane id with no server evidence, a server marker without a pane id, a
  marker that disagrees with `$TMUX`, a `$TMUX` that does not parse as
  `<absolute-socket-path>,<pid>,<session>`, a window whose panes cannot be
  listed — is unknown and defers. A deferred rebuild destroys nothing and is reported as
  `deferred`. When `SessionRepair` defers it also leaves a
  `host.repair.deferred_rebuild` marker on the record and names the command to
  run from outside the window. `force-rebuild` from inside (or from an unknown
  location) refuses with an error rather than deferring silently.
- A deferred rebuild could be forgotten or finished too early. The marker is now
  cleared only by an apply-mode repair run from outside the window that was
  conclusive: every observation the rebuild checks depend on succeeded (pane
  roles listed, pane cwds listed, agent pane environment read), no error was
  recorded, and either the rebuild the marker was for completed or none of the
  observations wants a rebuild any more. A run that could not observe
  something, hit an error, rebuilt for a different reason, or found the owed
  condition still present but was pre-empted by another branch keeps the marker
  and says exactly why. A marker written by repair never triggers a rebuild on
  its own: the outside run re-evaluates the live checks and rebuilds only on
  their evidence.
- `switch-driver` from inside the window left the previous driver running with
  nothing to finish the job: it persisted the new driver, `rebuild` deferred,
  and ordinary repair had no way to notice the window still ran the old one. No
  live observation can tell a running driver's identity reliably (a launch and
  a resume may be different executables, and a driver can be a module behind
  one interpreter), so `switch-driver` now records the request itself: the
  deferred-rebuild marker carries `reason: driver-switch` and
  `requested_driver`, and names the exact command to run from outside. This is
  the one marker-driven rebuild: an apply-mode repair run from provably outside
  the window, while the record still names the requested driver, rebuilds on
  the strength of that marker (branch `driver-switch`) and clears it on
  completion. If the record names another driver again the switch was
  superseded and the marker is simply retired. From inside or from an unknown
  location the marker is kept and the same next step is reported. A pending
  switch survives unrelated deferrals: a later inside repair that has to defer
  for, say, a stale agent environment records that cause in the marker's
  `also_pending` list instead of replacing the switch, and settling prunes
  those causes on their own evidence while the switch itself is retired only by
  completion or supersession. A `switch-driver` or `force-rebuild` that does
  rebuild the window (run from outside) retires any marker still pending, since
  the rebuild it just performed satisfies it; otherwise the stale marker would
  rebuild the healthy window again on the next repair.
- The agent pane's identity was read from the deepest process in the pane that
  carried any `HIVE_IDE_*` variable. Agents spawn background jobs that drop or
  override `HIVE_IDE_SESSION_ID` for their subprocesses, so such a descendant
  could mask a genuine mismatch of the pane (a job without the id hid a wrapper
  that belonged to another session) and, worse, fake one — a job launched with
  another session's id would have had an outside repair rebuild a healthy
  window. The identity is now the environment of the pane's own root process
  (`#{pane_pid}`, the wrapper tmux spawned with the window's `-e` values);
  only when that environ is unreadable do the root's direct children stand in,
  in pid order and never deeper.
- A deleted sidebar or plan cwd rebuilt the whole window. The incident trigger
  was exactly this: `plan-set` had respawned the plan pane with the worktree as
  its cwd, the worktree was deleted by merge cleanup, and the plan pane's dead
  cwd took the agent pane down with it. Repair now observes which pane lost its
  cwd and respawns only sidebar/plan panes in place; a rebuild is reserved for
  the agent pane or an untagged pane nothing can relaunch.
- Respawned panes inherited the tmux session environment, which keeps the
  `HIVE_IDE_SESSION_ID` of whichever window first started the server, so a pane
  relaunched by `respawn_agent`, the sidebar refresh, the plan refresh or
  `current_plan` carried another session's identity and later tripped the
  stale-environment rebuild. Every `respawn-pane` and `split-window` the frame
  issues now passes the record's own `HIVE_IDE_*` environment (`sleep_agent`
  already did). The repair-driven respawn helpers (`respawn_agent`,
  `respawn_role_pane` and the sidebar/plan refreshes built on it, and the
  `current_plan` reopen) kill a pane only when it is provably not the caller's
  own; `sleep_agent` is deliberately exempt, because sleeping the agent from its
  own pane is the explicit request.
- A failed `list-panes` read as "every pane role is missing" and could authorize
  a rebuild. Pane observation now distinguishes unobservable (`None`) from
  absent (`{}`); when the roles cannot be observed repair warns "could not
  observe panes of window X; no rebuild" and skips every rebuild and respawn
  branch for that window (the sidebar refresh still runs its own, separate
  observation and respawns only on a successful one).
- A `kill-window` that failed after the replacement was built went unnoticed.
  `rebuild` now raises, naming both windows, so the caller never believes the
  old window is gone.

### Added

- A per-session repair log in the `repairs` state collection (newest 50 entries):
  every destructive repair step — a rebuild, a deleted-cwd respawn, an exited
  driver respawn, a stale sidebar refresh — is recorded as `planned` before its
  tmux call and then once more as `completed`, `deferred`, `failed` or `skipped`,
  with the caller pane, the caller-location verdict, the observed pane roles and
  cwds, and the run's actions, warnings and errors. A run with no destructive
  step records one `skipped` entry. Only identity environment keys are ever
  logged. The append runs under the workspace mutation lock, which is now
  owner-aware and fork-safe: the thread holding it may nest, any other thread
  waits for the real `flock`, a forked child gets a fresh guard and table (an
  `os.register_at_fork` hook, so a guard a sibling thread held at fork time
  cannot deadlock the child), and a child that unwinds out of a context the
  parent entered closes only its own fd copy — never `LOCK_UN`, which would
  release the parent's lock. `plan` joined the commands that hold it.
- `repair` results gain `deferred` (the reasons a rebuild was put off) and
  `rebuilt`.

### Changed

- Python API, for callers outside this package: `Frame.rebuild()` now returns
  `{"rebuilt", "deferred", "reason", "window"}` instead of `None`, and
  `Frame.role_panes()` returns `None` (not `{}`) when the window's panes cannot
  be listed. Older Hive skill wrappers keep working on the JSON surface, but a
  wrapper that treats a missing `rebuilt` key as "not rebuilt" reports an older
  package's completed rebuilds as not rebuilt; read `actions` when `rebuilt` is
  absent.

## [1.0.85] - 2026-10-02

### Fixed

- A session's activity, status dot and conversation id could land on a session
  in a different workspace. A hook's `HIVE_IDE_*` identity is inherited from the
  process that starts the agent, and Codex runs every TUI's commands and hooks
  as children of one shared `app-server --managed-daemon` that keeps the
  environment of whichever pane first started it. An event is now routed by its
  conversation reference, which the agent mints per event: an event for a
  conversation some session already owns goes to that owner, in whatever
  workspace it lives, and a new conversation whose recorded origin lies outside
  the named session's workspace is refused rather than claimed. An unknown
  origin changes nothing.
- A relayed hook re-ran identity discovery. The relay resolves identity on the
  originating hop and passes it explicitly, then runs the hook through
  `tmux run-shell` on the IDE server, whose own environment can carry an
  unrelated `TMUX_PANE` — which then overrode the identity the relay was told to
  write. Relayed events use the explicit identity only.
- The hook's pane lookup named no tmux server. A pane id is unique only within
  one server and every workspace runs its own, so a `TMUX_PANE` inherited from
  another server's pane resolved to a real but unrelated window. The lookup now
  targets the marked server, and a pane id is addressable only when the process
  is attached to that same server.
- A `dev` source refused any package-version drift, which left a dev-pinned
  session unopenable after every release: an editable install does not restamp
  its metadata when the checkout's version changes, so the pin drifted with
  nothing broken. A dev source now floats like a stable one. Protocol and schema
  remain the compatibility gate, and an explicit source stays strict.
- Adoption searched only the local workspace, and only each record's active
  driver reference, so it could create a second wrapper for a conversation
  another workspace already owned or that was parked on a session which had
  since switched driver. It now asks the same question the ownership check does,
  over the same ground.

## [1.0.84] - 2026-09-28

### Fixed

- The session options menu opened from the sidebar crashed as soon as it drew,
  so the popup flashed and closed. 1.0.83 read the linked plan as a mapping,
  but the menu loads sessions with the plan as a path string.

## [1.0.83] - 2026-09-28

### Added

- The session options rename prompt now has an "also rename driver" checkbox
  (Tab toggles) that sends `/rename` to the live agent in the same step. It
  defaults on for Claude and off for Codex, which a mid-turn `/rename` can stop.
- A "clear plan" session option unlinks the session plan and reloads the plan
  pane, shown only when a plan is linked.

### Fixed

- A session whose saved Claude or Codex conversation no longer exists now
  starts a fresh conversation when its agent pane opens, instead of a pane
  that exits on `--resume`. The same check runs in `repair`, whose preview
  reports the change without writing it. Only a conversation the driver's own
  store confirms is gone is dropped; an unreadable or unrecognised reference
  is left alone.
- An archived Codex conversation is kept and reported with the
  `codex unarchive <id>` remedy, since Codex refuses to resume it as-is.
- `attach-conversation` refuses a gone or archived conversation, and a
  conversation already owned by a session in any other workspace.
- Renaming a session now retitles the agent pane titlebar, not just the window.
- Changing or clearing a session plan with `plan-set` now reloads the plan pane
  and its title instead of leaving the previous plan on screen.
- Sidebar keep-alive loops now bound their tmux visibility probe, so a wedged
  tmux server cannot accumulate stuck `display-message` clients and make an IDE
  frame stop reacting after resize or stale-socket failures.

## [1.0.82] - 2026-09-09

### Fixed

- Activity markers now prefer the live tmux pane tags over stale inherited
  process environment, so release and procedure work keeps the correct sidebar
  icon when a long-lived chat pane was renamed, rebuilt, or adopted in place.

## [1.0.81] - 2026-09-09

### Fixed

- Terminal titles now always include the IDE host label, including local frames,
  so titles consistently render as `workspace IDE workstation` rather than only appending
  the host for SSH-opened sessions.

## [1.0.80] - 2026-09-09

### Fixed

- The package release now carries the `1.0.79` mouse-binding repair and
  visible-pane hook adoption fixes to PyPI after the tag-only `1.0.79` attempt
  failed before upload.
- CI now verifies tmux's default `MouseDown1Pane` repair without depending on
  tmux's column spacing in `list-keys`, unblocking the package publish after the
  tag-only `1.0.79` release attempt failed before PyPI upload.

## [1.0.79] - 2026-09-09

### Fixed

- `hive-ide open` now restores tmux's default `MouseDown1Pane` binding
  (`select-pane -t = ; send-keys -M`) after the `1.0.77` sidebar mouse
  regression, so refreshing an existing frame repairs a damaged live tmux
  key table instead of merely avoiding the bad binding for new frames.
- Agent status hooks now prefer the visible tmux pane's immutable
  `@hive_ide_session_id` over inherited `HIVE_IDE_SESSION_ID`, so a live chat pane
  whose shell environment is stale still updates and adopts the correct IDE
  session after `/clear` or an in-place restart.

## [1.0.78] - 2026-09-09

### Fixed

- Removed the frame-level `MouseDown1Pane` override introduced in `1.0.77`.
  Sidebar clicks now use the sidebar process's normal SGR mouse mode again, so
  left-click session selection is not intercepted by tmux before it reaches the
  sidebar.

## [1.0.77] - 2026-09-09

### Fixed

- `hive-ide repair` now reapplies live frame column widths for healthy
  existing windows, so a repair fixes drifted sidebar and plan pane geometry
  without rebuilding or respawning panes.
- Claude `/clear` sessions now stay attached to their IDE session: Claude
  `SessionStart` hooks are installed, and unowned new Claude session IDs
  reported from the active IDE driver pane replace the old resume reference.
- Sidebar mouse clicks now route through a frame-level tmux binding for Hive
  sidebar panes, so session switching does not depend on fragile per-pane
  application mouse mode after terminal, tmux, or resize state changes.

## [1.0.76] - 2026-08-31

### Fixed

- Post-restart `hive-ide open` now prebuilds sleeping session windows with
  shell-only agent panes, so first selecting an asleep session does not cause a
  delayed layout rebuild or wake the agent.

## [1.0.75] - 2026-08-31

### Fixed

- `hive-ide open` no longer wakes sleeping sessions after a machine restart.
  Missing sleeping windows are skipped during startup, and the all-sleeping
  case opens a single shell-only sleeping placeholder instead of launching an
  agent.

## [1.0.74] - 2026-08-27

### Fixed

- Sidebar click/Enter no longer wakes sleeping sessions or repairs missing
  sleeping windows. `hive-ide chat` remains the deliberate wake action.

## [1.0.73] - 2026-08-24

### Fixed

- Sleeping sessions now stay below awake sessions in the active sidebar order
  even when the sleep action just stamped a fresh activity time.
- Sidebar relative ages no longer count seconds; new activity stays blank until
  the first minute, then advances by minute/hour/day buckets.

## [1.0.72] - 2026-08-21

### Fixed

- Old workspace config snapshots that still contain the former sleeping-session
  crescent glyph now migrate to the current `💤` default at render time.

## [1.0.71] - 2026-08-21

### Fixed

- Sidebar panes now carry a source/version marker, so `repair` refreshes live
  sidebars after a package source upgrade instead of leaving old sidebar code
  visible until a manual pane respawn.

## [1.0.70] - 2026-08-21

### Changed

- Sleeping sessions now use the `💤` status emoji in the sidebar instead of the
  thin crescent glyph.

## [1.0.69] - 2026-08-21

### Added

- Added `hive-ide sleep` to stop a live agent process while keeping the session
  in the active sidebar list, with `hive-ide chat` as the deliberate wake path.
- The session options menu now offers `sleep agent` for agent-backed sessions.
- Documented and pinned absolute plan path support so standalone/non-Hive
  sessions can attach personal plan files outside the workspace root.

### Fixed

- Repair now preserves intentionally sleeping shell agent panes instead of
  treating them as crashed agents that should be respawned.

## [1.0.68] - 2026-08-17

### Fixed

- External release activity markers remain visible in package sidebars by
  bridging legacy activity state; active release markers now outrank
  compacting markers so deploy rows show the rocket instead of a stale brain.
- `source-set` no longer creates detached duplicate tmux frames when it only
  needs to update session source metadata; it repairs only an already-open
  matching window.

## [1.0.67] - 2026-08-17

### Fixed

- Frame startup and snap relayout now force tmux `aggressive-resize` off on
  existing IDE windows as well as future windows, preventing attached-client
  resizes from widening the fixed sidebar column again.
- Hidden session sidebars now exit instead of keeping one Python renderer alive
  per inactive IDE window; repair refreshes only stale sidebar wrappers so the
  new hidden-aware loop lands without rebuilding chat or plan panes.

## [1.0.66] - 2026-08-17

### Fixed

- `hive-ide monitor` no longer counts tmux frame server memory as session
  sidebar memory, so session info reports actual sidebar RSS instead of
  workspace frame overhead.
- The session info modal now includes live memory usage from `hive-ide monitor`,
  including total RSS/process count and agent/sidebar split when available.
- `hive-ide monitor` now supports macOS by reading RSS from `ps` and
  attributing agent processes through driver resume references when `/proc`
  environment data is unavailable.

## [1.0.65] - 2026-08-17

### Added

- Added `hive-ide monitor` / `hive-ide top` to report live local Hive IDE
  agent/sidebar memory grouped by session, with unmatched agent processes called
  out separately.

### Fixed

- `hive-ide archive` now closes a live tmux window before moving the session to
  archive state, reports whether memory was released, and refuses to hide a
  session if the live window exists but cannot be killed.

## [1.0.64] - 2026-08-16

### Fixed

- Snap relayout now clears tmux's per-window `window-size manual` override after
  correcting stale geometry, so the IDE keeps following attached client resizes.
- Removed IDE-managed Micro `repopath.maxwidth` updates; the Micro plugin owns
  statusline fitting again, independent of tmux hooks and relayout.
- Restored tmux pane titlebars with the IDE-owned `#{@hive_ide_title}` format.
- Reduced `client-resized` relayout back to a targeted current-window snap and
  kept Micro/statusline work out of that path, so Niri/Ghostty resize storms do
  not run package helpers across every IDE window.
- Resize relayout now prefers the latest attached tmux client geometry after
  debounce instead of trusting the hook's stale intermediate `window_width`.
- Removed the duplicate-geometry snap skip; tmux can leave panes proportionally
  drifted at the same final window size, so equal `window_width` is not proof
  that the sidebar and plan columns are already repaired.
- Removed the narrow-frame `after-select-pane` relayout hook and the sidebar
  heartbeat geometry repair path; sidebars render/input only and no longer race
  normal agent switching or chat pane redraws with their own tmux resize calls.

## [1.0.63] - 2026-08-16

### Fixed

- Disabled tmux pane titlebar rows in the IDE frame after rapid Ghostty/Niri
  window resizes proved they can block the tmux server for tens of seconds even
  with resize hooks removed.
- `hive-ide open` now preserves an existing saved tmux socket when refreshing a
  workspace, preventing detached duplicate IDE servers during package upgrades.
- Hidden sidebar panes now require both active window and active pane before
  treating themselves as focused, reducing background tmux polling from
  inactive session windows.

## [1.0.62] - 2026-08-16

### Fixed

- Resize relayout hooks now pass tmux window geometry directly, avoiding extra
  client/status geometry queries while tmux is already handling a resize burst.
- Relayout tmux subprocess calls now have short timeouts, so a stuck tmux
  `display-message` cannot leave long-lived background helpers that make the IDE
  feel frozen.

## [1.0.61] - 2026-08-15

### Fixed

- Relayout now removes redundant desktop `client-active` and `client-focus-in`
  snap hooks, leaving resize snaps on real client resizes and mobile-only focus
  snaps on narrow frames.
- Snap relayout now skips duplicate same-geometry events before entering the
  all-window tmux resize loop, and skipped debug trace entries no longer query
  tmux for expensive per-window state.

## [1.0.60] - 2026-08-15

### Fixed

- Current-plan handling now detects shell-wrapped live `micro` plan panes from
  the descendant process tree, so opening or repairing a plan can set read-only
  state in place without respawning the pane or interrupting adjacent chats.
- Hive IDE relayout now syncs the Micro `repopath.maxwidth` option from tmux
  pane geometry with `setlocal`, keeping responsive breadcrumbs pane-local and
  preventing statusline width updates from dirtying `settings.json`.

## [1.0.59] - 2026-08-15

### Fixed

- Plan panes now open known editors in read-only mode by default (`micro -readonly true`,
  `vim`/`nvim`/`vi`/`gvim -R`) so long-lived monitoring buffers cannot overwrite newer
  plan content. Existing live `micro` plan panes are switched to read-only in place
  instead of being respawned. Plan, task, and scratchpad popups remain editable.
- Repair now scans the full descendant process tree before treating a shell-wrapped
  agent pane as exited, preventing live Codex/Claude chats from being respawned when
  the driver is nested below an intermediate wrapper.
- Repair no longer rebinds frame keys and hooks as a side effect of checking or healing
  one session, so a healthy repair leaves the active chat pane alone.

## [1.0.58] - 2026-08-14

### Fixed

- Repair now preserves live shell-wrapped agent panes even when their IDE
  environment marker is stale, so repairing one session cannot interrupt an
  active Codex/Claude driver that is still running under the pane.

## [1.0.57] - 2026-08-14

### Fixed

- Repair now refreshes stale live pane titles for existing windows, so updated
  titlebar/chrome settings do not leave panes untitled after a package upgrade.
- Repair now preserves agent panes whose shell wrapper still has a live driver
  child process, avoiding accidental Codex/Claude interruption.

## [1.0.56] - 2026-08-14

### Fixed

- Sidebar and tmux pane chrome now keep workspace/session/plan labels in pane
  titlebars, keep the filter/archive/create footer visible at the bottom, and
  avoid one-row chat truncation by sizing windows from client height after tmux
  status rows are accounted for.
- Repair now treats a non-terminal agent pane that has fallen back to
  `sh`/`bash`/`fish`/`zsh` as an exited driver pane and respawns only that
  agent pane, while leaving real terminal sessions untouched.

## [1.0.55] - 2026-08-13

### Fixed

- Repair now validates that a session's pinned source interpreter can import
  `hive_ide`, so a broken dev environment is reported as a repair error instead
  of leaving the sidebar keepalive loop to print command fragments into the pane.

## [1.0.54] - 2026-08-13

### Added

- Added `hive-ide scratchpad` and the default `<prefix> s` shortcut to open a
  plan Scratchpad popup in `micro`, creating `## Scratchpad` before `## Tasks`
  when needed.
- Added plan and tasks popup actions to the session options modal; tasks opens
  at the first unfinished task when a `## Tasks` section exists.
- Grouped the session options modal into Open, Session, and Maintenance actions.

### Fixed

- Sidebar redraws now clear the visible pane before repainting, preventing stale
  path or header rows from surviving after resize, relayout, or a failed draw.

## [1.0.53] - 2026-08-11

### Fixed

- Each sidebar now treats its own session window as the current row instead of
  polling tmux for a global active session, eliminating delayed or wrong active
  highlights after switching sessions.

## [1.0.52] - 2026-08-10

### Fixed

- Relative plan links now resolve against the workspace root before a session
  worktree, so plan volume rolls can relink and respawn worktree-attached IDE
  sessions whose authoritative plan file exists only in the main checkout.

## [1.0.51] - 2026-08-10

### Fixed

- Rebuilding an inactive session now wakes the rebuilt agent pane and restores
  the previously selected pane, preventing Codex panes from staying visually
  blank until the session is manually selected.

## [1.0.50] - 2026-08-10

### Fixed

- Terminal title normalization now stamps both the dedicated tmux server's
  global title format and the active IDE session title format, so user tmux
  config cannot slowly restore a path-based title after relayout.

## [1.0.49] - 2026-08-10

### Fixed

- SSH-opened terminal titles now append the IDE host name, not the SSH client
  name, so a `laptop` terminal connected to `workstation` shows `workspace IDE workstation`.

## [1.0.48] - 2026-08-10

### Fixed

- Terminal titles append an SSH context label when the IDE is opened from a
  different machine, without changing tmux session or window labels.

## [1.0.47] - 2026-08-09

### Fixed

- Sidebar session activation now wakes the target window's sidebar process
  immediately after switching panes, so the active-row background tracks the
  chat pane without waiting for the idle refresh tick.

## [1.0.46] - 2026-08-08

### Fixed

- Repair now detects a live agent pane whose process environment belongs to a
  different IDE session and rebuilds the window, preventing hooks from updating
  the wrong sidebar row after a stale shell snapshot restores old
  `HIVE_IDE_*` variables.
- Session writes and repair now remove the dead `host.hive.legacy_record.plan`
  key while preserving the live legacy sidebar fields for plan status,
  subagent count, and merged-worktree state.

## [1.0.45] - 2026-08-06

### Fixed

- Driver conversation references are now owned by one active IDE session per
  driver. Switching agents no longer resumes another session's Claude/Codex
  chat when a stale parked resume id points at a conversation already attached
  elsewhere; repair removes those duplicate parked refs.

## [1.0.44] - 2026-08-06

### Fixed

- Driver handoff now passes the handoff prompt into resumed Claude and Codex
  sessions instead of only printing it before launch.
- Agent panes now leave a visible `hive-ide` error message when the driver
  command exits nonzero.

## [1.0.43] - 2026-08-06

### Fixed

- Plan jump now targets the last completed checkbox when every checkbox in the
  linked plan is already done.
- Crowded sidebars now render a fitting viewport instead of scrolling the repo
  header off-screen when there are more sessions than visible rows.

## [1.0.42] - 2026-08-05

### Fixed

- Switching drivers now rehomes the session working directory to the workspace
  root before resolving and rebuilding the new driver, so a previous worktree
  cwd cannot leak into the new Claude or Codex session.

## [1.0.41] - 2026-08-05

### Fixed

- Claude driver commands now propagate the IDE session display name with
  `--name`, including new sessions, adopted conversations, driver switching,
  rename, repair, and fresh fallback launches after a stale resume.
- The session options modal now exposes an explicit driver-name sync action for
  Claude and Codex that sends `/rename <IDE session name>` to the live agent
  pane when the user knows it is idle.

## [1.0.40] - 2026-08-04

### Fixed

- Relayout now repairs swapped sidebar/agent panes by live pane index with
  bounded retries, avoiding tmux-version-dependent pane ordering during
  resize and snap repair.

## [1.0.39] - 2026-08-04

### Fixed

- Codex and Claude subagent lifecycle hooks without a structured child ID now
  maintain a bounded anonymous running count, so IDE sidebar counts still update
  when a driver emits start/stop events without a payload.

## [1.0.38] - 2026-08-04

### Fixed

- Read-only popups now close on any keypress instead of mixing Enter-only and
  any-key behavior across info/help/error modals.
- The session options modal now includes archive and supports mouse clicks on
  action rows.

## [1.0.37] - 2026-08-04

### Fixed

- `repair` now refreshes a session driver's stored resume command after a
  working-directory repair, so Codex resumes do not keep `-C` pointed at a
  deleted worktree after the session is re-homed.
- `working-dir-set` now updates the saved driver resume command through the
  configured driver registry instead of leaving stale launch arguments behind.
- `repair` now rebuilds windows whose live panes are sitting in a deleted cwd,
  rather than preserving panes that cannot accept new turns.

## [1.0.36] - 2026-08-01

### Fixed

- Real tmux integration tests now clean up pytest-owned tmux/sidebar/agent
  children by test temp path and at pytest session finish, preventing failed or
  interrupted release gates from leaving CPU-burning sidebar loops alive.
- macOS install documentation now defaults to `pipx` so Homebrew-managed Python
  environments do not fail on PEP 668 externally managed package installs.

## [1.0.35] - 2026-08-01

### Added

- Enriched optional driver handoff packages with a target-driver prompt that
  summarizes the IDE session, working directory, plan, active task, and previous
  driver reference for the newly selected agent.
- Relayout tracing is now a normal config-backed diagnostic:
  `{"diagnostics": {"relayout_trace": true}}` writes JSONL records with client
  geometry, tmux chrome options, and pane geometry before/after each relayout.

### Changed

- Moved driver handoff payload construction into a dedicated `HandoffPackage`
  class so the switch-driver command no longer owns that state-shaping logic.
- The change-agent modal now renders the switch mode as an explicit
  `quick switch` / `handoff package` selector instead of a vague on/off toggle.

## [1.0.34] - 2026-08-01

### Added

- Added opt-in relayout debug tracing. Creating `layout.json.debug.enable`
  beside a workspace's layout state, or setting `HIVE_IDE_RELAYOUT_DEBUG=1`,
  writes JSONL records with hook, client, active-window, latest-client, and
  per-window geometry decisions so transient tmux resize jitter can be
  diagnosed without affecting normal users.

### Fixed

- Coalesced bursty snap relayout hooks so transient one-row client height
  changes do not resize every IDE window at intermediate heights.

## [1.0.33] - 2026-07-31

### Fixed

- `repair --dry-run` now reports live pane cwd drift, including sidebar panes
  still running from deleted worktree directories, instead of only detecting it
  on mutating repair runs.
- `repair` now warns when status-hook timestamps lag behind session activity or
  omit the remembered conversation reference, making stale/partial hook state
  visible without using tmux focus as activity.

## [1.0.32] - 2026-07-31

### Fixed

- `repair` no longer stamps `last_active` when it only re-homes broken session
  metadata, so clicking a broken session does not make it sort as recently
  agent-active.
- `repair` now reports a warning when a live agent pane has no status-hook
  state, making stale hook setups visible without scraping chat transcripts or
  treating tmux focus/redraw as activity.

## [1.0.31] - 2026-07-31

### Fixed

- `repair --name` now targets the named session instead of being overridden by an
  ambient `HIVE_IDE_SESSION_ID` from the current pane.

## [1.0.30] - 2026-07-31

### Added

- Added optional driver-switch handoff support. `switch-driver --handoff` now
  records the previous and target driver references, current plan, active task,
  and working directory, exposes the payload as `HIVE_IDE_HANDOFF_JSON`, and
  prints a short handoff preamble in the new driver pane.
- The change-agent modal can toggle the handoff package with left/right before
  switching drivers.

### Fixed

- Handoff payloads are now consumed after a successful agent-pane rebuild or
  respawn, so later repairs do not replay stale handoff context.

## [1.0.29] - 2026-07-31

### Added

- Added `hive-ide map`, a read-only local workspace/session tree that can
  filter by root or exact workspace and marks missing workspace/session
  directories.

### Changed

- Simplified the public session reopen commands to `hive-ide plan` and
  `hive-ide chat`, and updated TUI bindings to use those command names.

## [1.0.28] - 2026-07-31

### Fixed

- Publish verification is now CI-safe for the driver-switch resume regression;
  the test stubs driver availability instead of requiring Claude Code on the
  GitHub runner.
- Stable sessions pick up the existing `current-plan --focus` CLI support once
  refreshed, fixing plan-pane focus commands that failed on older package builds.

## [1.0.27] - 2026-07-31

### Fixed

- Agent switches now preserve per-driver resume ids, so switching from Claude to
  another driver and back resumes the original Claude Code conversation instead
  of starting a new one.

## [1.0.26] - 2026-07-30

### Changed

- Replaced the public `rebuild` command with explicit `force-rebuild`; normal
  recovery stays on `repair`, and the internal `ensure` command is no longer
  exposed through the package CLI.
- `source-set` and `working-dir-set` now update session metadata and run safe
  repair without rebuilding the live window; `force-rebuild` is required for an
  intentional process restart.

### Fixed

- `repair` now restores live windows that are missing required sidebar, chat, or
  plan panes, so a broken session does not require a separate rebuild command.
- `repair` no longer rebuilds a live window just because pane cwd differs from
  session metadata, preventing `on_merged` and worktree cleanup from killing the
  active Codex/Claude chat.
- `repair` restores missing sidebar or plan panes around an existing agent pane
  instead of killing the window; only a missing agent pane permits a full rebuild.

## [1.0.25] - 2026-07-30

### Fixed

- Claude and Codex hook setup now installs `SubagentStart` and `SubagentStop`
  receivers and tracks active subagents by structured `agent_id` hook payloads.
- Sidebar subagent counts now come from explicit hook status metadata only; the
  package does not scrape chat panes or transcripts for worker counts.
- `<prefix> g` now jumps directly to the first unfinished checkbox line instead
  of stopping at the containing section heading.

## [1.0.24] - 2026-07-30

### Fixed

- `current-plan` now runs safe session repair before opening the plan pane, so a
  deleted worktree cannot kill the command before the session is re-homed.
- Relative plan paths now resolve from the workspace root when a session's saved
  working directory is missing, preventing plan relinks from failing on stale
  worktree paths.
- Plan pane respawns now use a safe existing directory instead of blindly using
  stale session `working_dir` metadata.

## [1.0.23] - 2026-07-30

### Added

- Added `hive-ide repair` for safe session self-healing, including missing working
  directory re-home, missing-window ensure, pane-cwd rebuild, and session error
  recording when recovery needs operator attention.

### Fixed

- `hive-ide open`, `ensure`, and `rebuild` now run safe repair first, so a
  removed worktree no longer makes the session unclickable or blocks the whole
  frame from opening.
- `<prefix> r` now runs session repair before relayout.
- Session info cards now show the latest recorded session error and recovery hint.
- Session options rename now handles Backspace/Delete and preserves typed case.
- The session options modal now exposes `repair` as the normal recovery action
  instead of asking users to choose between repair and rebuild.
- Terminal titles now use the shorter folder-first form, for example
  `repo IDE`.
- Sidebar rows now show a tmux bell marker when a session window has a pending
  tmux bell/activity alert.

## [1.0.22] - 2026-07-30

### Fixed

- Relayout now uses the most recently active tmux client geometry and resizes
  both width and height, so switching between desktop and mobile clients restores
  the frame to the correct size instead of leaving stale desktop-height panes.
- Mobile sidebar, chat, and plan pane switching now synchronously transfers tmux
  zoom ownership to the selected pane, preventing the sidebar from getting stuck
  active in a one-column strip.
- Mobile popups now open near full-screen on narrow clients.
- Sidebar focus recovery now keeps a real `after-select-pane` relayout hook, so
  transient unzoomed mobile pane states self-correct on the next focus event.

## [1.0.21] - 2026-07-29

### Fixed

- Sidebar subagent counts now use only explicit `subagents.running` status
  metadata from hooks or commands. The sidebar no longer scrapes visible agent
  pane text, avoiding false positives from unrelated Claude background-session
  messages and other transcript text.
- Claude sessions now launch with the normal recorded `claude --resume <id>`
  command. Failed resume no longer falls through to `claude agents`; outside the
  frame, the fallback is a plain `claude` session.

## [1.0.20] - 2026-07-29

### Fixed

- Sidebar click and Enter activation now end sidebar browse focus after the
  target chat pane is selected, so the highlighted row follows the active
  session instead of leaving a stale focused item in the sidebar.
- Sidebar command execution is now routed through `SidebarCommandRunner`, giving
  tmux window selection, agent-pane focus, missing-window ensure, archive resume,
  and CLI mutation calls one tested boundary.
- Sidebar cursor reconciliation now uses `SidebarCursorState`, keeping selection
  identity, reorder behavior, and activation focus transitions isolated from the
  render loop.
- `relayout` help is pinned as a frame-level command and must not advertise
  per-session targeting.

## [1.0.19] - 2026-07-29

### Fixed

- Claude resume commands now fall back to `claude agents` when a resumed
  conversation is parked as a Claude Code background agent, so the pane offers
  Claude's attach UI instead of dropping to a dead shell.
- Claude resume commands now fall back to a plain `claude` launch when both the
  saved resume ID and `claude agents` are unavailable, so stale conversation IDs
  do not strand the session at a failed shell.
- `current-chat` now focuses or launches a plain agent command even before a
  conversation ID has been observed, which keeps freshly reset Claude sessions
  usable.
- Agent hooks no longer replace an existing session resume reference with a
  different hook-reported ID, preventing Claude background-agent IDs from
  poisoning the IDE session's resumable chat.
- Standalone `adopt` now requires an explicit `--reference` or `--limit` for
  non-dry-run imports, so a discovery command cannot accidentally create a
  sidebar full of adopted conversations.
- Sidebar keyboard focus now follows the selected session ID across automatic
  list reorders instead of staying on the old row index.
- Sidebar panes now derive the current/highlighted session from tmux's active
  IDE window, so the focused/current row stays synchronized across sessions.
- Selected current rows keep rendering their status glyph, making `▶` and
  waiting/error markers visible on green or teal backgrounds.
- Sidebar terminal-cell measurement now ignores ANSI color escapes, keeping
  styled relative timestamps separated from right-edge subagent counts.

## [1.0.18] - 2026-07-29

### Fixed

- `rebuild` now creates the replacement window before killing the old one, so an
  interrupted or failed rebuild cannot leave a live session record without a
  tmux window.
- Sidebar clicks and Enter activation focus the target session's agent pane
  instead of leaving focus in the sidebar.
- Current rows keep rendering their waiting/working status glyphs, including
  the configured `▶` working marker.
- Hook setup and verification now honor the configured stable interpreter
  instead of checking the retired managed stable environment path.
- The checkout slot now prefers live Git checkout inspection over historical
  merged-worktree metadata, so sessions re-homed to main no longer all show a
  green merged check.
- Live subagent fallback parsing no longer counts ordinary Claude transcript
  bullets as Codex rows, and subagent counts reserve a clearer gap from the
  relative timestamp.
- `--quiet` is accepted after a subcommand as well as before it, preventing
  wrapper/TUI argument ordering from dumping CLI JSON or argparse errors.

## [1.0.17] - 2026-07-29

### Fixed

- `current-plan` and `current-chat` are now quiet on success by default, so
  interactive pane actions open/focus their target without dumping JSON into the
  agent shell.

## [1.0.15] - 2026-07-29

### Fixed

- Sidebar subagent counts now persist live-pane fallback observations into
  session status and reserve a stable right-edge column, keeping counts visible
  for inactive rows and dense one-row layouts. Subagents render as a plain count,
  with no symbolic fallback icon.
- The default checkout busy marker now uses an hourglass emoji instead of an
  ellipsis, avoiding a visual clash with truncated text.
- The default working status marker is now `▶`, making active work read like a
  play/running indicator instead of another dot.
- The archive footer control now uses the larger one-cell `▼` marker.
- Relayout now repairs sidebar/agent/plan pane order by role tags before resizing,
  so manual or tmux-induced pane swaps do not leave the sidebar in the agent column.

## [1.0.14] - 2026-07-29

### Fixed

- Sidebar subagent counts now fall back to the visible live agent pane when
  hooks do not emit a count, covering Codex child-agent rows and Claude
  background-agent messages.
- Subagent counts now render even on the current row when there is no visible
  waiting/working status dot.

## [1.0.13] - 2026-07-29

### Fixed

- Creating or adopting a session from the new-session modal now switches to the
  newly created IDE window before focusing the agent pane.
- Restoring an archived session now repairs/ensures the tmux window, reapplies
  key bindings, and selects the restored session.
- The right-click session options menu now labels the existing info popup as
  `session info`.

## [1.0.12] - 2026-07-29

### Fixed

- Foreground workspace commands now opportunistically self-heal stale stable
  source version pins across active and archived sessions without rebuilding
  panes, so ordinary PyPI patch upgrades no longer require a manual
  `source-set` sweep.

## [1.0.11] - 2026-07-29

### Fixed

- Claude and Codex adoption candidates now show the conversation title or first
  useful message as the row label, with a compact relative timestamp and message
  preview instead of raw driver prefixes or conversation IDs.

## [1.0.10] - 2026-07-29

### Added

- Sidebar status can now show a running subagent count under the right-side
  status dot when hooks report `subagents.running` or `subagents_running`.
- The session options modal opens from the configured shortcut or right-clicking
  a sidebar session, with actions for chat, plan, agent switch, rename, rebuild,
  and session card.

### Fixed

- Merged-worktree checkout icons no longer show the green merged check while the
  session still reports running subagents.
- Stable sessions now self-refresh their stored package patch version when the
  installed package still matches the same protocol/schema, so missing-window
  recovery does not break after a normal package upgrade.

## [1.0.9] - 2026-07-29

### Added

- The new-session adoption picker now shows a short conversation preview and
  searches that preview text, making existing Claude and Codex conversations
  identifiable before adoption.
- The package CLI help now includes readable command summaries, global option
  descriptions, aliases, and examples.

### Fixed

- `hive-ide current-chat` now focuses an existing live agent pane instead of
  respawning it, avoiding accidental interruption of active Codex or Claude
  sessions.
- Codex resume commands now pass the session working directory with `-C`, so
  Codex no longer asks which directory to use when a conversation was last
  recorded from another cwd.
- The package CLI now supports `--quiet` for wrapper/TUI commands that should
  perform an action without printing JSON into the pane.
- Sidebar browse selection now uses the legacy high-contrast green/teal palette
  for focused rows.

## [1.0.8] - 2026-07-29

### Fixed

- The new-session modal now keeps the New/Adopt choice on the agent selection
  screen and uses left/right arrows to change it.

## [1.0.7] - 2026-07-29

### Added

- The new-session modal now supports a visual new/adopt toggle for Claude and
  Codex sessions. Adopt mode opens a searchable picker and creates the IDE
  session from the highlighted conversation.
- Codex CLI conversations for the current directory can now be adopted into
  `hive-ide` sessions.

## [1.0.6] - 2026-07-29

### Added

- Existing Claude Code conversations for the current directory can now be adopted
  into `hive-ide` sessions with `hive-ide adopt --driver=claude`; `create
  --driver=claude --adopt` imports the most recent one.

## [1.0.5] - 2026-07-29

### Fixed

- `hive-ide open` now bootstraps an empty workspace by creating one default
  terminal session named from the current folder, so a first-time user no longer
  needs to run `create` or choose a display name before opening the IDE.
- Bare `hive-ide create` now uses the configured default driver or `term`
  instead of silently defaulting to Claude.

## [1.0.4] - 2026-07-28

### Fixed

- Stable sidebar panes now tolerate package patch upgrades instead of exiting
  repeatedly when the installed `hive-ide` version changes under a live frame.

## [1.0.3] - 2026-07-28

### Fixed

- Session source repair can now update stale session records without requiring
  the session working directory to still exist.
- Source repair supports a quiet no-rebuild mode for metadata-only maintenance
  without disrupting live panes.
- The `<prefix> g` plan-jump binding no longer paints CLI JSON output into the
  plan pane while jumping to the first unfinished task.

## [1.0.2] - 2026-07-28

### Fixed

- Normal user-site, global, pipx, venv, and other standard Python installs now
  work without a managed `hive-ide` environment because internal helpers launch
  through the selected Python environment instead of isolated mode.
- Internal `python -m hive_ide...` command construction is centralized behind a
  single `PythonCommand` helper.

## [1.0.1] - 2026-07-28

### Fixed

- Opening a workspace now isolates sessions with missing directories or invalid
  package sources, records a session-scoped error, and continues building every
  healthy window instead of aborting the entire IDE.
- Relayout no longer crashes when every detached window starts at mobile size;
  the attached window's geometry is propagated across the frame, clearing stale
  zoom state, and package-source maintenance no longer changes session recency.
- Reopening an existing frame preserves its selected session instead of jumping
  to a record touched by maintenance.
- Clicking the sidebar `show archive` footer now opens the archived-session view.
- The change-agent modal now targets the active tmux socket and shows switch
  failures instead of silently closing.

## [1.0.0] - 2026-07-28

### Added

- Standalone, directory-scoped session storage keyed by immutable session IDs.
- A tmux frame with responsive sidebar, agent pane, plan pane, and configurable keys.
- Claude Code, Codex, Antigravity, and terminal drivers behind plugin entry points.
- Configurable sidebar state and icon-slot providers.
- Stable and editable development environments with per-session source switching.
- Agent status and compaction lifecycle hooks.
