# Fixes from the fairvalue night run of 2026-12-20

Three bugs from run `2026-12-20T20-44-25Z` (tig-adi, fleet `8d04991`): fleet#2, fleet#3,
fleet#4. Each is fixed on its own branch off `origin/main` by one agent, in its own worktree.
The orchestrator pushes, opens the PRs and verifies on the box; agents do not push.

Baseline at `origin/main` (MEASURED, 2026-12-21): `make check` passes, 1119 tests, 19.35 s.

## Rules for all three tasks

- Read `AGENTS.md` and `CLAUDE.md` first. Do not edit any path in the Non-dispatchable table
  of `docs/agent/ownership.md` (`labels.py`, `packet.py`, `commands.py`, `schemas.py`,
  `Makefile`, `.github/**`, `fixtures/**`, `pyproject.toml`, `uv.lock`). If the fix needs one,
  stop and report why.
- Tests are offline. Use `FakeGh`, `FakeHerdr` and the existing test helpers; never call
  `herdr`, `gh` or a model. Inject time and sleep; no wall-clock waits in tests.
- Test first: write each new test, run it, see it fail for the reason stated, then fix.
- `make check` passes before you report. Commit on your branch with explicit `git add <paths>`
  (never `-A` or `.`). Do not push.
- Deadline: 45 minutes from start. At the deadline, commit what works, and report what is
  left rather than continuing.
- Report (this is what counts as done): branch, head SHA, `make check` last 3 lines, the test
  count before and after, and for each new test the one-line mutation of the fix it catches.

## Task A — fleet#2: a start that keeps producing no agent is escalated

Worktree `~/.worktrees/fleet-2`, branch `fix/start-failure-escalates`.

What happened: task 18 was dispatched 63 times; each next tick saw no agent and emitted
`Release(reason="no_agent")` with the attempt held at the cap (`decide.py`, the `agent is None`
branch near line 452), so it never escalated. Task 13 (state `review`) was continued 129 times;
every start failed (`worktree create` refused a leftover path) and nothing counted the
failures. `HerdrExecutor._begin`'s docstring claims the loop escalates at `max_attempts`; the
code does not.

`FleetState.dispatched` records only continuations (`decide.py` near line 838), so decide
cannot currently tell "we started this task last tick and it has no agent" for a Dispatch.

Required behaviour:
1. decide keeps a run-scoped count per task, in `FleetState`, of failed starts: a start is
   failed when this run started the task (by `Dispatch` or `Continue`) on one tick and the
   next tick's agent list has no agent for it. The count resets only when an agent for the
   task is observed, or when the task is escalated or closed. It does NOT reset when the task
   is released: for #18 every cycle was Dispatch (tick n) -> no agent -> Release to `ready`
   (tick n+1) -> Dispatch again, so a count that reset on leaving `claimed` would never pass 1.
   Today `FleetState.dispatched` records only continuations, so this needs a new field.
2. When that count reaches `max_attempts` (the effective cap from `model.effective_caps`),
   decide emits `Escalate(reason="start_failed", detail=...)` for the task instead of another
   `Release` or `Continue`, and does not start it again in the same tick. The detail says how
   many starts produced no agent and points the operator at `fleet status` failures and the
   run log. Add `start_failed` to `escalation.REASON_TEXT` (`src/fleet/escalation.py`);
   `tests/test_escalation.py::test_every_decide_reason_has_text` fails without it.
3. A claimed task with no agent that this run did NOT start (empty `FleetState`, as after a
   daemon restart) is still released as today, attempt held at the cap. The existing tests for
   that case keep passing unchanged.
4. Fix the `_begin` docstring in `herdr_executor.py` so it describes what the code now does.
   Only the docstring; Task B owns that file's code.

Tests (each must fail on `origin/main`):
- Dispatch-loop: drive decide tick by tick through Dispatch -> no agent -> Release -> Dispatch
  -> no agent, feeding each tick's `FleetState` and relabelled ledger into the next. After
  `max_attempts` failed starts the intent is `Escalate(start_failed)`, not `Release`. Mutation
  caught: deleting the new escalate branch, and resetting the count on Release.
- Continue-loop: a `review` task continued by this run whose agent never appears escalates
  with `start_failed`. Mutation caught: counting only Dispatch starts.
- Reset: a start that fails once and then produces an agent does not escalate later on a
  single further miss. Mutation caught: never resetting the count.
- Restart: with an empty `FleetState`, a claimed task with no agent yields
  `Release(no_agent)`, not `Escalate`. Mutation caught: escalating any agentless claimed task.
- Off-by-one: with `max_attempts = 2`, one failed start does not escalate, the second does.
  Mutation caught: `>` instead of `>=` (or the reverse).

Files: `src/fleet/decide.py`, `src/fleet/model.py` (`FleetState`), `src/fleet/escalation.py`
(`REASON_TEXT`), the `_begin` docstring in `src/fleet/herdr_executor.py`,
`tests/test_decide_reap.py`, `tests/test_decide_dispatch.py`.
Commands: `uv run pytest tests/test_decide_reap.py tests/test_decide_dispatch.py tests/test_escalation.py -q`,
then `make check`.

## Task B — fleet#3: never prompt an agent that is sitting in a dialog

Worktree `~/.worktrees/fleet-3`, branch `fix/agent-start-dialogs`.

Measured on tig-adi, 2026-12-21, with herdr's CLI:
- Untrusted repo: `agent start` returns `agent_status: "idle"`; 0.82 s later
  `herdr agent wait <name> --until blocked --timeout 10000` returns rc 0 with status
  `blocked`. The screen shows `Trust this repository? ❯ No, exit / Yes, I trust this
  repository ... enter to confirm · esc to cancel`. `agent prompt` presses Enter, which picks
  "No, exit", and Claude exits.
- Trusted folder: the same `wait` times out after 10.03 s with rc 1 and
  `{"error":{"code":"timeout",...}}`; status stays `idle`, yet the screen shows a one-time
  dialog (`❯ Apply (all models) / Apply (Opus 5.5 only) / Keep 1M · enter to confirm · esc to
  close`). A prompt's Enter would apply a setting.
- `herdr agent read <name> --source recent --lines N` returns the screen text.

Required behaviour in `RealHerdr.start_agent` (`herdr.py`):
1. After `agent start` and before `agent prompt`, wait for the agent to settle: run
   `herdr agent wait fleet-<n> --until blocked --timeout <settle_ms>` (settle default 5000 ms,
   a constructor parameter). rc 0 means blocked. `RealHerdr._run` raises `HerdrError` on a
   non-zero exit with the code parsed by `error_code`; `code == "timeout"` means it did not
   block (measured: herdr writes `{"error":{"code":"timeout",...}}` to stderr with rc 1).
   Any other error, including `_subprocess`'s own `TimeoutExpired` (no code), raises
   `HerdrError` as today. `settle_ms` must stay well below `SUBPROCESS_TIMEOUT_SECONDS`;
   assert that in the constructor.
2. Then read the screen with `herdr agent read fleet-<n> --source recent --lines 40`. If the
   agent blocked, or the screen contains `enter to confirm`, raise `HerdrError` whose message
   says the agent is waiting in a dialog and includes the last screen lines. Do not send the
   prompt. Never send keys to answer the dialog.
3. Otherwise send the prompt as today.
4. In `HerdrExecutor._stop` (`herdr_executor.py`): before the worktree is removed, read the
   agent's or pane's last screen (best effort; a read failure must not block the removal) and
   write it to `cfg.runlog_path.parent / "screens" / f"{task}-{UTC time}.txt"` (the executor
   already holds `cfg`; the run log is `<target>/.fleet/run.jsonl` by default). Record the
   saved path in `failures`. This needs a new `Herdr` protocol method,
   `read_screen(task: int) -> str`, implemented by `RealHerdr` (`agent read fleet-<n>`,
   falling back to `pane read` on the task's pane when the agent is gone) and by `FakeHerdr`
   (returns a scripted string; raises `HerdrError(code="agent_not_found")` for a task with no
   workspace, as its other methods do).
5. Keep the dialog text in one named constant (`DIALOG_MARKERS = ("enter to confirm",)`) with a
   comment that it is Claude Code UI text measured on 2.1.280 and may change. The settle wait
   blocks the tick for up to `settle_ms` per start; say so in the docstring.
6. `docs/runbook.md`: one short section saying the target repo's main checkout must be
   trusted in Claude Code on the box once (`claude` in that directory, answer Yes), and that
   one-time Claude dialogs must be dismissed by hand once before a night, because fleet now
   refuses to start an agent that is in one.

Files: `src/fleet/herdr.py`, `src/fleet/herdr_executor.py`, `docs/runbook.md`,
`tests/test_herdr.py`, `tests/test_herdr_executor.py`.

Tests (`RealHerdr` tests record argv through the injectable `_run`; follow the existing
pattern):
- Blocked: `wait` answers rc 0 → `start_agent` raises `HerdrError` mentioning the dialog and
  never calls `agent prompt`. Mutation caught: ignoring the wait result.
- Dialog while idle: `wait` times out, `read` returns text containing `enter to confirm` →
  raises, no prompt. Mutation caught: dropping the screen check.
- Clean start: `wait` times out, screen has no dialog → `agent prompt` is called exactly once,
  after `wait` and `read`. Mutation caught: prompting before the checks, or not at all.
- Wait fails for another reason → raises. Mutation caught: treating every wait error as
  "not blocked".
- `_stop` saves the screen before `remove_worktree` and still removes the worktree when the
  read fails. Mutation caught: saving after removal, or a read failure skipping removal.
- `FakeHerdr.read_screen` raises for an unknown task. Mutation caught: a fake that returns
  "" for anything, which would hide a read failure path in `_stop`.

Commands: `uv run pytest tests/test_herdr.py tests/test_herdr_executor.py -q`, then `make check`.

## Task C — fleet#4: one unreadable ledger row does not stop the fleet

Worktree `~/.worktrees/fleet-4`, branch `fix/bad-ledger-row`.

What happened: issue 18 was left with both `fleet:claimed` and `fleet:ready`.
`ledger._state` raises `LedgerError("more than one state label")`, `read_ledger` (`reader.py`)
lets it propagate, and `Daemon.tick` failed on every tick for 88 ticks, so no task anywhere
progressed. The fleet log shows no error for the label removal that should have happened.

Required behaviour:
1. `read_ledger` reads each row independently. A row whose `read_one` raises `LedgerError`
   is left out of the returned tasks and reported to the caller (for example a second return
   value or a callback; choose the smaller change and update every caller).
2. `Daemon.tick` records each skipped row in the snapshot's bounded `failures` with the issue
   number and the error text, and logs it, so `fleet status` shows it.
3. After `decide`, `Daemon.tick` drops every intent that names a skipped task, the same way it
   already filters intents under a drain. This matters because decide's orphan pass
   (`decide.py` near line 504) emits `Retire` for any agent whose task has no live ledger row,
   so a skipped row that has a working agent would otherwise have its agent stopped and its
   worktree removed. Do not change `decide.py`; Task A owns it.
4. `ledger._state` keeps raising on two state labels; do not change `labels.py`.
5. In `HerdrExecutor.apply`'s `SetLabels` branch, if `remove_labels` raises, the error is
   recorded with the task number (so a half-done label move is visible) and then re-raised as
   today. Touch only that branch; Task B owns the rest of the file. Note: last night's fleet
   log shows no error at 23:16, so the removal may not have raised at all; this item makes a
   raising removal visible and does not claim to explain that event.

Files: `src/fleet/reader.py`, `src/fleet/daemon.py`, `src/fleet/herdr_executor.py` (SetLabels
branch only), `tests/test_reader.py`, `tests/test_daemon.py`, `tests/test_herdr_executor.py`.

Tests:
- A ledger with one two-state-label row and one healthy ready row: the tick does not raise,
  the healthy row is dispatched, the bad row is in `failures`. Mutation caught: re-raising in
  `read_ledger`.
- The bad row produces no intent at all. Mutation caught: reading it as `triage` or `ready`.
- A bad row whose task has a working agent in `FakeHerdr`: after the tick the agent is still
  running and its worktree still exists. Mutation caught: not filtering decide's orphan
  `Retire` for skipped tasks.
- `read_ledger` with only healthy rows returns the same tasks as before. Mutation caught:
  dropping rows that parse.
- A `FakeGh` whose `remove_labels` raises: the failure is recorded with the task number and
  re-raised. Mutation caught: swallowing it, or recording without the number.

Commands: `uv run pytest tests/test_reader.py tests/test_daemon.py tests/test_herdr_executor.py -q`,
then `make check`.

## Merge order and conflicts

A edits `decide.py`, `model.py` (`FleetState`), `escalation.py` and the `_begin` docstring in
`herdr_executor.py`. B edits `herdr.py`, `herdr_executor.py` (`_stop`) and `docs/runbook.md`.
C edits `reader.py`, `daemon.py` and the `SetLabels` branch of `herdr_executor.py`. No task
writes a file another task creates; all three touch different functions of
`herdr_executor.py`. Merge A, then C, then B, rebasing each on the last.

## Verification after merge (orchestrator)

- `make check` on the merged head.
- On tig-adi: start one agent through fleet's `RealHerdr.start_agent` in an untrusted
  throwaway repo and confirm it raises with the trust-dialog text and sends no prompt.
- With the owner's approval, trust `~/TIG/fairvalue` on tig-adi, then a short fleet run on
  fairvalue to see #18 get a working agent.
