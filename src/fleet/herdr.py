"""The herdr seam. RealHerdr shells out; FakeHerdr is in memory.

Same shape as `gh.py`, for the same reason: four of M0-M1's defects were cases
where the fake was subtly more permissive than the real client, and every one of
them passed the whole offline suite (docs/m2-inputs.md §6).

A task's agent is identified by its worktree path, not by anything herdr stores:
the snapshot carries no issue number. The executor chooses the path, so the
daemon can parse it -- which is what makes a restart cheap, because the answer to
"who is working on #1" is a directory on disk plus a label on GitHub, and both
survive kill -9.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Protocol

from fleet.cost import (
    ClaudeProvider,
    CodexProvider,
    Provider,
    Reading,
    UnpricedModel,
    UnpricedTranscript,
)
from fleet.model import MULTIPLE_MODELS, AgentSpec, AgentState

# herdr's five statuses to AgentState's three.
#
# `blocked` is dirty rather than working: it means the agent is waiting for input
# nothing will give it -- a permission prompt, which parent §8 names as the most
# common cause of a stall. Waiting stall_minutes to notice what herdr has already
# told us is ten wasted minutes per occurrence.
#
# `idle` is done: the dispatcher submits exactly one prompt, so an agent back at
# idle has finished that turn and written whatever packet it was going to write.
#
# `unknown` is working: herdr saying it cannot tell is not evidence of failure.
# Treating it as one would release healthy agents; a real hang is still caught by
# the stall timer, which is what that timer is for.
STATUS = {
    "working": "working",
    "unknown": "working",
    "idle": "done",
    "done": "done",
    "blocked": "dirty",
}

#: herdr statuses that mean the agent has taken a prompt, and so has run its
#: SessionStart hook. `idle`, `blocked` and `unknown` can all precede the first
#: prompt: the captured just-started record is `blocked` with no session.
RAN_STATUSES = frozenset({"working", "done"})

_LEADING_NUMBER = re.compile(r"^(\d+)(?:-|$)")


class HerdrError(RuntimeError):
    """Anything the herdr client could not do.

    `code` is herdr's own machine-readable error code when there is one --
    `agent_not_found`, `invalid_key`, `dirty_worktree_requires_force` -- and
    None for a failure that carried no JSON body. It exists because
    `_subprocess` otherwise collapses every non-zero exit into one exception,
    and some callers have to tell one failure from another: the executor
    deletes a stopped agent's worktree, and doing that after a stop that failed
    for any reason OTHER than the agent already being gone deletes a running
    agent's checkout out from under it.

    Defaulted rather than required so that `.code` is always present. An
    attribute that exists on some instances and not others is an AttributeError
    inside an except clause, which is the worst place to find one.
    """

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


#: Codes that mean "the agent this call addressed is not running". The whole
#: point of reading a code at all -- see HerdrError.
AGENT_ABSENT_CODES = frozenset({"agent_not_found"})

#: Seconds any one herdr or git call may take before it is killed.
#:
#: This bound is the tick loop's. `agents()` runs `herdr api snapshot` at the
#: top of every tick and `create_worktree` runs `git fetch origin <base>` on
#: every dispatch; an unbounded one of those blocks the loop for as long as the
#: kernel allows while the state socket keeps serving the LAST snapshot from
#: its own thread -- so `fleet status` renders a healthy fleet all night and
#: only the frozen `at` says otherwise.
#:
#: 120 rather than something tighter: the slowest legitimate call here is
#: `herdr worktree create`, which does a real checkout, and killing one part
#: way through leaves a half-made worktree that fails the next dispatch on an
#: occupied path. Two poll intervals at the default `poll_seconds = 60` is the
#: most a hung call may cost, and that is the trade being made.
SUBPROCESS_TIMEOUT_SECONDS = 120

#: How long `start_agent` waits, in milliseconds, for a new agent to block
#: before deciding it did not. Measured on tig-adi 2026-12-21: in an untrusted
#: repo `herdr agent wait --until blocked` returned 0.82 s after `agent start`.
SETTLE_MS = 5000

#: The longest settle time `RealHerdr` accepts: half the subprocess timeout,
#: so the `wait` call ends on herdr's own timeout and not on ours.
SETTLE_MS_MAX = SUBPROCESS_TIMEOUT_SECONDS * 1000 // 2

#: Text that means claude is showing a dialog, which a prompt's Enter would
#: answer with its default. Claude Code UI text, measured on 2.1.280 in the
#: trust dialog (`enter to confirm · esc to cancel`) and in a one-time model
#: dialog (`enter to confirm · esc to close`); it may change in a later
#: release. The one-time dialog leaves herdr's status at `idle`, so the screen
#: is the only place it shows.
DIALOG_MARKERS = ("enter to confirm",)

#: How many screen lines `read_screen` asks for.
SCREEN_LINES = 40


def error_code(stderr: str) -> str | None:
    """herdr's `{"error":{"code":...}}` out of a stderr buffer, or None.

    Not every failure is JSON: an unrecognised flag answers `unknown option:
    --cwd` and exit 2 as plain text. None for those, because inventing a code
    would let a caller act on a failure it has not actually recognised.

    The last non-empty line as well as the whole buffer, since a warning
    printed before the body is ordinary and would otherwise take the code with
    it.

    Every shape that is not exactly `{"error": {"code": "<name>"}}` answers
    None rather than raising, and the type checks below are not defensive
    decoration. This function is called from inside `_subprocess`'s `except
    CalledProcessError`, while building the HerdrError -- so an exception here
    means no HerdrError is ever raised, and whatever escapes instead sails past
    every `except HerdrError` in the executor and takes down the whole tick.
    `{"error": "boom"}` was enough to do it: `.get` on a str. None is also the
    right answer on its own terms, because no code means the cautious path --
    leave the worktree alone rather than delete it under an agent that may
    still be running.
    """
    for candidate in (stderr.strip(), stderr.strip().splitlines()[-1] if stderr.strip() else ""):
        try:
            payload = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        error = payload.get("error")
        if not isinstance(error, dict):
            continue
        code = error.get("code")
        # A str, and not `str(code)` on whatever turns up: a number or a nested
        # object is a shape herdr's vocabulary has no meaning for, and
        # stringifying it would put something that reads like a real code into
        # the runlog and into every comparison against AGENT_ABSENT_CODES.
        if isinstance(code, str) and code:
            return code
    return None


def task_of(checkout_path: str, worktree_root: Path) -> int | None:
    """`<worktree_root>/<n>-<slug>` -> n, else None.

    None for every workspace outside the fleet's own worktree root. A human's
    herdr session on the same box must not be read as a fleet agent: it would be
    counted against `slots` and REAP would try to stop it.
    """
    try:
        relative = Path(checkout_path).resolve().relative_to(Path(worktree_root).resolve())
    except ValueError:
        return None
    if not relative.parts:
        return None
    match = _LEADING_NUMBER.match(relative.parts[0])
    return int(match.group(1)) if match else None


def _read(provider: Provider, path: Path, prices: dict[str, dict[str, float]]) -> Reading:
    """One transcript, decoded by its own provider.

    Split out only because `parse_snapshot` now reads several files per agent
    instead of one, and repeating the read-then-decode pair per file is how
    the parent and its children would drift into being read under different
    rules.
    """
    return provider.read(path.read_text(encoding="utf-8").splitlines(), prices)


def _child_cost(provider: Provider, path: Path, prices: dict[str, dict[str, float]]) -> float:
    """One subagent transcript's spend, refused under exactly its parent's rules.

    Re-raised, never swallowed -- swallowing a child's refusal rebuilds the
    silent under-billing this whole path exists to fix -- but re-raised NAMING
    the transcript that refused. Without that, a child on an unpriced model
    produces the bare `no price for model 'claude-sonnet-5'`, character for
    character the message the PARENT produces when a model changes under it
    mid-session. Those are opposite events: the second is a substitution, which
    `decide._model_mismatch` exists to catch, and the first is delegation,
    which it deliberately ignores.

    The first is also far commoner. Of the 67 local sessions with subagents, 43
    run a child model the parent never ran, and every child-only model on this
    box is `claude-sonnet-5` or `claude-haiku-4-5-20251001` -- models a policy
    declares nowhere, so no `[prices]` row written from the Role | Agent |
    Model table covers them. The undecorated message sends the operator hunting
    a substitution that did not happen, off a fleet that has already stopped.
    """
    try:
        return _read(provider, path, prices).cost_usd
    except (UnpricedModel, UnpricedTranscript) as exc:
        raise type(exc)(f"in subagent transcript {path.name}: {exc}") from exc


def parse_snapshot(
    raw: dict,
    worktree_root: Path,
    providers: dict[str, Provider] | None = None,
    prices: dict[str, dict[str, float]] | None = None,
    unpriced: set[str] | None = None,
) -> list[AgentState]:
    """herdr's snapshot JSON -> AgentState, cost joined.

    `cwd` rather than the workspace's `worktree.checkout_path`: the agent record
    carries it directly, and going via `workspace_id` would silently drop an
    agent whose workspace is missing from the same snapshot.

    Resolution order for the path is `cwd` first, `foreground_cwd` as a
    fallback when `cwd` yields no task. `cwd` is preferred because it is the
    pane's own directory and cannot be moved by an agent wandering with `cd`;
    `foreground_cwd` alone or first would let a wandering agent be
    misattributed to whatever fleet worktree it happened to `cd` into. The
    fallback exists because this box's own captured snapshot
    (fixtures/herdr/snapshot-fleet.json) shows a real case of an agent
    working inside a nested worktree while `cwd` stayed pinned at the main
    checkout and only `foreground_cwd` tracked the worktree -- if fleet's own
    agents behave the same way, reading `cwd` alone would silently drop a
    genuinely running fleet agent with no exception, which is worse than a
    crash (a stale slot, and a possible duplicate dispatch into an occupied
    worktree). That evidence is from a *different* tool's worktree handling,
    not fleet's.

    Task 10 left the fleet-specific case as an open gate item; Task 11 closed
    it by measurement. A real agent started the way `RealHerdr.start_agent`
    starts one -- `herdr worktree create` for the checkout, then `herdr agent
    start ... --kind claude --pane <id>` -- reports the *worktree* in `cwd`,
    with `foreground_cwd` identical. The capture is
    fixtures/herdr/agent-fleet-worktree.json and
    test_a_real_fleet_agent_reports_its_worktree_in_cwd pins it. So `cwd`
    first is the right order for fleet's own agents, and the `foreground_cwd`
    fallback is now belt-and-braces for the nested-worktree shape rather than
    the primary path.

    Dispatches on the snapshot's own `agent` field to pick a `Provider` out of
    `providers` (a Claude-only map is no longer derivable from a bare path, so
    `providers` replaces the old `projects_dir` parameter outright). An agent
    kind with no registered provider is not read as free: with a collector it
    is added there, matching how an unpriced model is handled two lines below;
    with no collector it raises, for the same reason.

    Pricing an unpriced model is never silently defaulted to zero, and how it
    is reported depends on whether anyone is collecting. `Provider.read`
    raises `UnpricedModel` (or `UnpricedTranscript`) on purpose -- a zero
    price switches the budget ceiling off with nothing to notice.

    * With no `unpriced` collector the exception propagates, unchanged. A caller
      that forgot the argument must not get a fleet of free agents; the loud
      failure is the correct one, and `RealHerdr.agents` is the only caller in
      the tree that passes one.
    * With a collector the message is recorded and that agent's cost reads 0.0,
      because raising from inside the READ takes down the whole tick -- REAP
      included -- when the correct response is to drain: in-flight agents
      finish, nothing new starts. It also erases every OTHER agent in the same
      snapshot, which is a worse reading of the ledger than a stale one.

    The zero is not a measurement, and nothing downstream may treat it as one.
    It is safe only because the collector is non-empty in exactly the same
    ticks, and `Daemon.tick` turns a non-empty collector into a Drain that
    stops every Dispatch and every Continue.

    `model` mirrors that same caution: it is the single model the transcript
    named, None when none is known yet (no transcript, or no transcript naming
    a model that carried tokens -- `<synthetic>` for instance), and
    `MULTIPLE_MODELS` -- never None -- when more than one is. Collapsing the
    multi-model case into None would make a mid-session substitution pass the
    later mismatch check vacuously, because that check deliberately ignores
    None.
    """
    agents = (raw.get("result") or {}).get("snapshot", {}).get("agents", [])
    out: list[AgentState] = []
    for agent in agents:
        task = task_of(agent.get("cwd") or "", worktree_root)
        if task is None:
            task = task_of(agent.get("foreground_cwd") or "", worktree_root)
        if task is None:
            continue
        status = STATUS.get(agent.get("agent_status"), "working")
        session = (agent.get("agent_session") or {}).get("value")
        cost = 0.0
        model: str | None = None
        transcript_bytes = 0
        # `prices is not None`, NOT `prices` -- an empty dict is falsy, and
        # `and prices` made a MISSING [prices] table skip the join entirely:
        # every agent read as free, `unpriced` stayed empty, the daemon never
        # drained, and `per_task_usd` could never fire either. An empty table
        # prices nothing, which is precisely what `UnpricedModel` names, so it
        # is left to `Provider.read` to raise and to the collector below to
        # arm the drain -- the same treatment an unknown model gets.
        if session and providers is not None and prices is not None:
            kind = agent.get("agent")
            provider = providers.get(kind)
            if provider is None:
                message = (
                    f"agent kind {kind!r} has no transcript reader, so its spend "
                    "cannot be counted. Reading it as free would leave the ceiling "
                    "off for this agent."
                )
                if unpriced is None:
                    raise UnpricedModel(message)
                unpriced.add(message)
            else:
                found = provider.session(session)
                if found is not None:
                    # Stall detection's progress signal (issue #10). Taken
                    # before the read, so an unpriced model -- which arms a
                    # drain that still reaps -- does not leave the stall timer
                    # on the sequence alone.
                    transcript_bytes = sum(
                        path.stat().st_size for path in (found.parent, *found.children)
                    )
                    try:
                        reading = _read(provider, found.parent, prices)
                        # Subagent spend is spend. Summed rather than ignored
                        # because ignoring it is silent: the parent prices
                        # fine, so nothing reaches `unpriced`, no Drain arms,
                        # and both ceilings are simply short. Measured over
                        # the 66 local sessions carrying both halves, 46.7%
                        # of all tokens were in the half nothing read.
                        #
                        # Deliberately NOT wrapped in its own handler: a child
                        # naming an unpriced model must refuse the session the
                        # same way its parent would. Swallowing here would
                        # rebuild the exact under-billing this fixes.
                        total = reading.cost_usd + sum(
                            _child_cost(provider, child, prices) for child in found.children
                        )
                    except (UnpricedModel, UnpricedTranscript) as exc:
                        if unpriced is None:
                            raise
                        unpriced.add(str(exc))
                    else:
                        cost = total
                        # From the PARENT's reading alone. 43 of those same 66
                        # sessions run a model in a child the parent never ran
                        # -- opus delegating to sonnet -- and the check this
                        # feeds asks whether the agent the POLICY DECLARED was
                        # substituted. That agent is the parent; a child on
                        # another model is delegation, not substitution, and
                        # unioning the sets would escalate two thirds of every
                        # task that spawns one.
                        if len(reading.models) == 1:
                            model = next(iter(reading.models))
                        elif len(reading.models) > 1:
                            # NOT None. None means "not known yet" and is
                            # deliberately ignored by the mismatch check, so
                            # collapsing this case into it would make a fallback
                            # substitution mid-session -- the very thing a later
                            # task's check exists to catch -- pass vacuously.
                            model = MULTIPLE_MODELS
        elif (
            providers is not None
            and prices is not None
            and agent.get("agent_status") in RAN_STATUSES
            and providers.get(agent.get("agent")) is not None
        ):
            # herdr learns a session id from the agent's SessionStart hook, which
            # runs before the agent takes its first prompt. Working or done means it
            # has taken one, so no id here is a missing hook, not a new agent, and
            # reading it as free switches the ceiling off for the whole night.
            kind = agent.get("agent")
            message = (
                f"herdr reports no session id for the {kind} agent in "
                f"{agent.get('cwd')} (status {agent.get('agent_status')}), so its "
                "transcript and spend cannot be read. Reading it as free would leave "
                "the ceiling off. herdr learns the id from its hook in the agent's "
                f"settings; register it with `herdr integration install {kind}` "
                "(`herdr integration status` checks only the hook script)."
            )
            if unpriced is None:
                raise UnpricedModel(message)
            unpriced.add(message)
        out.append(
            AgentState(
                task=task,
                status=status,
                change_seq=int(agent.get("state_change_seq", 0)),
                cost_usd=cost,
                model=model,
                transcript_bytes=transcript_bytes,
            )
        )
    return sorted(out, key=lambda a: a.task)


class Herdr(Protocol):
    def agents(self) -> list[AgentState]: ...
    def unpriced(self) -> set[str]: ...
    def create_worktree(self, task: int, slug: str, base: str) -> Path: ...
    def remove_worktree(self, task: int) -> None: ...
    def start_agent(self, task: int, role: str, prompt: str) -> None: ...
    def stop_agent(self, task: int) -> None: ...
    def read_screen(self, task: int) -> str: ...


class FakeHerdr:
    """In-memory, with the same surface. The only client tests use.

    Where `RealHerdr` raises, this raises too. That is not politeness: it is
    the rule from docs/m2-inputs.md §6, where four M1 defects were all cases of
    a fake being subtly *more* permissive than the real client, and every one
    of them passed the whole offline suite and failed against the live service.
    A fake must be less permissive than the real client, never more, so that a
    production failure becomes an offline one.

    The three guards below each mirror a specific `RealHerdr` failure, named at
    the guard.
    """

    def __init__(self, worktree_root: Path | None = None) -> None:
        self.root = Path(worktree_root or "/fake/worktrees")
        self._agents: dict[int, AgentState] = {}
        self.worktrees: dict[int, Path] = {}
        self.started: list[tuple[int, str, str]] = []
        self.stopped: list[int] = []
        self.removed: list[int] = []
        #: Seeded by a test. Empty means "every model this snapshot names has a
        #: price", which is what an in-memory herdr with no transcripts can
        #: honestly say -- a fake that invented one would drain every test.
        self.unpriced_models: set[str] = set()
        #: Seeded by a test: what `read_screen` returns for a task.
        self.screens: dict[int, str] = {}

    def add_agent(self, task: int, status: str, change_seq: int, cost_usd: float = 0.0) -> None:
        if status not in ("working", "done", "dirty"):
            # A typo would otherwise script a working agent and the test would
            # pass while proving nothing -- the same guard FakeExecutor.script has.
            raise ValueError(f"unknown status {status!r}")
        self._agents[task] = AgentState(
            task=task, status=status, change_seq=change_seq, cost_usd=cost_usd
        )

    def agents(self) -> list[AgentState]:
        return sorted(self._agents.values(), key=lambda a: a.task)

    def unpriced(self) -> set[str]:
        # A copy, like `RealHerdr.unpriced`. The daemon reads this every tick to
        # decide whether to drain, and handing out the live set would let a
        # caller clear the one fact that stops the fleet spending.
        return set(self.unpriced_models)

    def create_worktree(self, task: int, slug: str, base: str) -> Path:
        # Real herdr fails a create onto an existing path or branch. Silently
        # overwriting the map entry would make a duplicate dispatch into an
        # already-occupied worktree look like a clean create. Removal frees the
        # task again, because it frees the path.
        if task in self.worktrees:
            raise HerdrError(f"task {task} already has a worktree at {self.worktrees[task]}")
        path = self.root / f"{task}-{slug}"
        self.worktrees[task] = path
        return path

    def remove_worktree(self, task: int) -> None:
        # Deliberately NOT guarded: `RealHerdr.remove_worktree` is a successful
        # no-op when there is nothing to remove, so raising here would make the
        # fake stricter than the real client in the one direction that is also
        # wrong -- it would reject a call the real client accepts.
        self.worktrees.pop(task, None)
        self.removed.append(task)

    def start_agent(self, task: int, role: str, prompt: str) -> None:
        # `RealHerdr.start_agent` resolves a pane through the task's workspace
        # and raises `task <n> has no herdr workspace` when there is none. The
        # ordering bug this catches -- start_agent before create_worktree --
        # would otherwise pass every offline test.
        if task not in self.worktrees:
            raise HerdrError(f"task {task} has no herdr workspace")
        self.started.append((task, role, prompt))
        self.add_agent(task, "working", change_seq=len(self.started))

    def stop_agent(self, task: int) -> None:
        # `RealHerdr.stop_agent` shells `herdr agent send-keys fleet-<task>`,
        # which answers `agent_not_found` and rc=1 for a target that is not
        # there, so it raises. A double-stop must not be silently fine here
        # when it is an exception on the box.
        #
        # With the code, because the executor branches on it: a stop that fails
        # because the agent is already gone is safe to follow with a worktree
        # removal, and any other failure is not. A fake that raised without one
        # would send every stop down the cautious path and leak a worktree per
        # task, in a way no offline test could see.
        if task not in self._agents:
            raise HerdrError(f"agent fleet-{task} not found", code="agent_not_found")
        self._agents.pop(task)
        self.stopped.append(task)

    def read_screen(self, task: int) -> str:
        # `RealHerdr.read_screen` falls back from the agent to the task's pane,
        # and a task with no workspace has neither, so herdr answers
        # `agent_not_found`. Returning "" here instead would hide the read
        # failure path in `HerdrExecutor._stop` from every offline test.
        if task not in self.worktrees:
            raise HerdrError(f"agent fleet-{task} not found", code="agent_not_found")
        return self.screens.get(task, "")


class RealHerdr:
    """Shells out to `herdr` and `git`. Never used in the offline suite.

    `_run` is an attribute rather than a method call site so a test can record
    argv without executing it: what this class BUILDS is the only thing an
    offline test can check, and a wrong flag is a failure that shows up at 2am.

    That makes the offline tests weak on their own, so every command below was
    also executed against the live `herdr` on this box at least once and the
    argv here is built from `--help` plus `herdr api schema`, not from memory.
    Five of the commands the plan proposed do not exist; the tests in
    `tests/test_herdr.py` name the error each one returned.

    A task is addressed three ways and they are not interchangeable:
    `worktree create` and `pane list` take a *workspace id*, `agent start`
    takes a *pane id*, and `agent send-keys`/`agent prompt` take an *agent
    name*. The ids are learned from `worktree create --json` and cached, but
    the cache is only a shortcut -- a restarted daemon has an empty one and
    recovers the workspace id from `herdr workspace list` by checkout path,
    which is the same path-is-identity rule the module header states.
    """

    def __init__(
        self,
        worktree_root: Path,
        projects_dir: Path,
        prices: dict[str, dict[str, float]],
        repo_root: Path,
        agents: dict[str, AgentSpec] | None = None,
        routing: dict[str, tuple[str, str]] | None = None,
        sessions_dir: Path | None = None,
        settle_ms: int = SETTLE_MS,
    ) -> None:
        # `agent wait` runs under SUBPROCESS_TIMEOUT_SECONDS like every other
        # call. A settle time near that bound is killed by the subprocess
        # timeout first, which carries no code, so every start would fail. Zero
        # is refused too, because it is not a wait.
        if not 0 < settle_ms <= SETTLE_MS_MAX:
            raise ValueError(
                f"settle_ms={settle_ms} must be above 0 and at most {SETTLE_MS_MAX}, "
                f"half of SUBPROCESS_TIMEOUT_SECONDS"
            )
        #: Milliseconds `start_agent` waits for a new agent to block.
        self.settle_ms = settle_ms
        self.root = Path(worktree_root)
        self.projects_dir = Path(projects_dir)
        #: codex's transcript root, `~/.codex/sessions` by convention. `None`
        #: by default -- a fleet with no codex sessions directory configured
        #: registers no `CodexProvider` at all, which is the honest state: an
        #: agent of kind `codex` then still falls through the unknown-kind
        #: branch in `parse_snapshot` and is collected into `unpriced` (or
        #: raises), the same as any other kind nobody wired a reader for. That
        #: is deliberately NOT papered over by inventing a default path here.
        self.sessions_dir = Path(sessions_dir) if sessions_dir is not None else None
        self.prices = prices
        self.repo_root = Path(repo_root)
        #: Launch mechanics per agent kind -- [agents.<kind>] from fleet.toml,
        #: mechanics only (Task 4). Empty by default so a herdr built for
        #: anything other than launching (worktree bookkeeping, cost reads)
        #: needs neither this nor `routing` populated.
        #:
        #: Named `agent_specs`, not `agents`: this class already has an
        #: `agents()` method (the snapshot poll), and `self.agents = {...}`
        #: would shadow it with a plain dict -- every caller of
        #: `herdr.agents()` would then get `TypeError: 'dict' object is not
        #: callable` instead of the fleet's live agent states.
        self.agent_specs = dict(agents or {})
        #: role -> (agent kind, model), from the policy layer's Role|Agent|Model
        #: table (Tasks 5-6). Looked up fresh per `start_agent` call rather than
        #: cached on self at construction, because it is the thing that decides
        #: which CLI a role's transcript can be attributed to.
        self.routing = dict(routing or {})
        self.worktrees: dict[int, Path] = {}
        self.workspaces: dict[int, str] = {}
        self.panes: dict[int, str] = {}
        #: Models the last `agents()` read could not price. Rebuilt by every
        #: read rather than accumulated: accumulated, a model priced at 02:05
        #: would keep the fleet drained until dawn, and the set would be a thing
        #: that only ever grows across a night's worth of ticks.
        self._unpriced: set[str] = set()
        self._run = self._subprocess

    def _subprocess(self, *args: str) -> str:
        try:
            return subprocess.run(
                args,
                capture_output=True,
                text=True,
                check=True,
                timeout=SUBPROCESS_TIMEOUT_SECONDS,
            ).stdout.strip()
        except subprocess.TimeoutExpired as exc:
            # No code. `HerdrExecutor._stop_agent` removes a worktree only when
            # the code says the agent has gone, and a call that timed out says
            # nothing at all about the agent -- it may be running, mid-write, in
            # that very checkout. None is the cautious path by construction
            # (see error_code), and inventing a `timeout` code would also claim
            # a name herdr may one day use for something else.
            raise HerdrError(
                f"{' '.join(args)} timed out after {SUBPROCESS_TIMEOUT_SECONDS}s"
            ) from exc
        except subprocess.CalledProcessError as exc:
            # Same reasoning as RealGh._run and git._git: CalledProcessError
            # carries argv and exit code but not stderr, which is where the
            # reason is -- herdr's are named codes like
            # `dirty_worktree_requires_force` and `invalid_key`, and losing
            # them turns every failure into "exit 1".
            #
            # The code is parsed out as well as printed. A caller branching on
            # a substring of the message would break on the first message herdr
            # rewords; the code is the part herdr means as an interface.
            stderr = (exc.stderr or "").strip()
            raise HerdrError(f"{' '.join(args)} failed: {stderr}", code=error_code(stderr)) from exc

    def _json(self, *args: str) -> dict:
        out = self._run(*args)
        try:
            return json.loads(out)
        except ValueError as exc:
            # herdr reports some failures as JSON on stdout and others as plain
            # text with a non-zero exit ("unknown option: --cwd", exit 2). A
            # bare JSONDecodeError out of the daemon tick names neither the
            # command nor what came back.
            raise HerdrError(f"{' '.join(args)} did not return JSON: {out[:200]!r}") from exc

    # -- reading ------------------------------------------------------------

    def agents(self) -> list[AgentState]:
        raw = self._json("herdr", "api", "snapshot")
        # A fresh set, swapped in only once the parse has finished. Passing
        # `self._unpriced` straight in would leave a half-filled record behind
        # if the read raised partway, and the daemon reads this immediately
        # after -- a drain armed by an aborted read is a drain nothing clears.
        unpriced: set[str] = set()
        # Built fresh from `self.projects_dir`/`self.sessions_dir` on every
        # read, not cached at construction: this is the one call site
        # `parse_snapshot`'s own docstring names as passing a collector, and
        # it is also the one place a real fleet's provider map is derivable
        # at all. Keyword arguments here on purpose -- `parse_snapshot`'s
        # third positional parameter used to be `projects_dir`; a bare `Path`
        # landing in `providers` by position would match no agent kind and
        # read every agent in the tick as free, silently.
        #
        # codex is registered only when `self.sessions_dir` is configured.
        # Leaving it out entirely for a fleet that never set one keeps a
        # codex-kind agent falling through to the unknown-kind branch in
        # `parse_snapshot` -- collected into `unpriced`, never priced at zero
        # -- rather than guessing a path nobody confirmed exists.
        providers: dict[str, Provider] = {"claude": ClaudeProvider(projects_dir=self.projects_dir)}
        if self.sessions_dir is not None:
            providers["codex"] = CodexProvider(sessions_dir=self.sessions_dir)
        parsed = parse_snapshot(
            raw,
            self.root,
            providers=providers,
            prices=self.prices,
            unpriced=unpriced,
        )
        self._unpriced = unpriced
        return parsed

    def unpriced(self) -> set[str]:
        """The models the last read could not price. Empty before the first one.

        A copy: this is the fact that stops the fleet spending, and a caller
        holding the live set can clear it.
        """
        return set(self._unpriced)

    # -- worktrees ----------------------------------------------------------

    def create_worktree(self, task: int, slug: str, base: str) -> Path:
        # Fetch first. Parent §8.2's fresh-base rule is this line: branching off
        # a stale local `integration` reproduces exactly the staleness the
        # integration branch exists to remove. `--base origin/<base>` and not
        # `--base <base>` for the same reason -- the fetch updates the
        # remote-tracking ref, so only that name carries what was fetched.
        try:
            self._run("git", "-C", str(self.repo_root), "fetch", "origin", base)
        except HerdrError as exc:
            # The fresh-base rule has a prerequisite, and this is where a repo
            # that has not met it finds out. NOTHING in this project pushes:
            # `git.py`'s whole seam is local reads, `integrator.md` has no push
            # step, and fixtures/seed/reset.sh resets a LOCAL `integration` ref.
            # So `origin/<base>` exists only because a human or the integrator
            # put it there, and a fixture repo that has never had one answers
            # git's `couldn't find remote ref integration` -- at 2am, on a gate
            # run, from inside herdr's argv. Naming the prerequisite here is the
            # difference between a five-minute fix and an hour of reading.
            raise HerdrError(
                f"could not fetch origin/{base} for task {task}: {exc}. "
                f"The fresh-base rule branches every new worktree off origin/{base}, "
                f"so that ref has to exist on the remote before a run starts -- "
                f"the integrator pushing `{base}` is a prerequisite of it, not a "
                f"consequence (docs/m3-inputs.md). Push it, or point "
                f"[repo] integration_branch at a branch that is on the remote.",
                code=exc.code,
            ) from exc
        existing = self._existing_branch(task)
        branch = existing or f"fleet/{task}-{slug}"
        # The checkout is named after the branch it is on, so the two cannot
        # drift apart when the issue is retitled between stages.
        path = self.root / branch.split("/", 1)[1]
        args = ["--cwd", str(self.repo_root), "--branch", branch]
        if existing is None:
            # `--base` only when the branch is new. Every stage after the first
            # arrives here on a branch that already exists -- the reviewer's
            # continuation, and a re-dispatch after a rebase handback -- and
            # re-basing it on `origin/<base>` would silently discard the commits
            # that are the entire reason the next stage was started.
            args += ["--base", f"origin/{base}"]
        args += [
            "--path",
            str(path),
            "--label",
            f"fleet-{task}",
            # Six unattended dispatches that each yank the operator's terminal
            # to a new workspace is a tool fighting its user.
            "--no-focus",
            # The only place herdr hands back the workspace id at creation
            # time, and that id is the only handle `worktree remove` accepts.
            "--json",
        ]
        created = self._json("herdr", "worktree", "create", *args)
        result = created.get("result") or {}
        workspace = (result.get("workspace") or {}).get("workspace_id")
        if not workspace:
            # Not a successful create, and it must not look like one. The
            # worktree is on disk by now, and the id is the only handle that
            # removes it -- returning the path anyway would leave a checkout
            # nothing can clean up and a caller with no way to know. A herdr
            # field rename is exactly how this happens.
            raise HerdrError(
                f"herdr worktree create for task {task} returned no workspace id: {created!r}"
            )
        self.workspaces[task] = workspace
        pane = (result.get("root_pane") or {}).get("pane_id")
        if pane:
            self.panes[task] = pane
        self.worktrees[task] = path
        return path

    def _existing_branch(self, task: int) -> str | None:
        """This task's branch, found by the `fleet/<n>-` prefix. None if it has
        none yet.

        By prefix and not by the exact `fleet/<n>-<slug>` the caller just built,
        because the slug comes from the issue title and a title is mutable. A
        human sharpening the wording of an in-flight issue changes what
        `slug_of` returns; looked up by exact slug, the branch carrying the
        implementer's commits then reads as missing, the create takes the
        `--base origin/<base>` path, and the reviewer starts from an empty tree
        with the work stranded on a branch nothing checks out again. That is
        verbatim the failure the `--base` guard exists to prevent. The task
        number is the identity here, exactly as it is for the checkout path.

        `refs/heads/fleet/<n>-*` and not a bare name: a *tag* called
        `fleet/1-lid` must not answer for a branch, and the trailing dash in the
        pattern is what stops `fleet/1-*` from matching `fleet/12-lid`.

        Sorted by committer date so that two branches for one task -- two
        retitles -- resolve to the one carrying the most recent work, and
        resolve to the SAME one every tick. Alphabetical order would flip the
        next stage onto an abandoned branch on a rename.

        A `for-each-ref` that fails outright says nothing about the branch, and
        the safe reading is "not there": a first dispatch then works, and the
        only cost on a re-dispatch is a create herdr refuses -- loudly, one
        task. Read the other way, a failing git would silently drop every
        task's `--base`.
        """
        try:
            out = self._run(
                "git",
                "-C",
                str(self.repo_root),
                "for-each-ref",
                "--sort=-committerdate",
                "--format=%(refname:short)",
                f"refs/heads/fleet/{task}-*",
            )
        except HerdrError:
            return None
        branches = [line.strip() for line in out.splitlines() if line.strip()]
        return branches[0] if branches else None

    def remove_worktree(self, task: int) -> None:
        """Removes the checkout. The branch survives -- verified live.

        Addressed by workspace id, not by path: `herdr worktree remove <path>`
        does not exist (it answers `unknown option: <path>` and exit 2). The id
        stays inside this class rather than in the `Herdr` protocol because the
        daemon and the executor know task numbers, `AgentState` carries no
        workspace id, and a restarted daemon would have no id to pass anyway --
        the lookup below has to exist regardless, which makes a parameter
        redundant at best and stale at worst.
        """
        workspace = self.workspaces.get(task) or self._workspace_of(task)
        if workspace is None:
            # Two very different situations answer None here, and collapsing
            # them is what makes a leak unobservable.
            checkout = self._checkout_of(task)
            if checkout is None:
                # Nothing to remove. A silent, successful no-op -- and note
                # that guessing an id instead would remove some other
                # workspace's checkout, and someone's uncommitted work.
                return
            # A checkout that exists with no workspace to remove it through.
            # Reporting it is not clearing it: the checkout stays, the task
            # goes back to READY, and its next dispatch fails on the occupied
            # path -- every tick, forever, with no counter moving. So the
            # git-level removal this used to tell a human to run is run here.
            #
            # Confined to fleet's own worktrees by construction: `_checkout_of`
            # resolves the path through `task_of`, which rejects anything
            # outside `self.root`. --force because a retired agent's worktree
            # is usually dirty, which is what being retired mid-turn means.
            try:
                self._run(
                    "git",
                    "-C",
                    str(self.repo_root),
                    "worktree",
                    "remove",
                    "--force",
                    str(checkout),
                )
            except HerdrError as exc:
                # Nothing left to try. The next dispatch will fail on the
                # occupied path, so the message has to name the path and the
                # command -- silence would make that later failure point at the
                # wrong thing entirely.
                raise HerdrError(
                    f"task {task} has a worktree checkout at {checkout} with no herdr "
                    f"workspace, and removing it with git failed too ({exc}); remove it "
                    f"by hand (git -C {self.repo_root} worktree remove --force {checkout})",
                    code=getattr(exc, "code", None),
                ) from exc
            self.worktrees.pop(task, None)
            return
        # --force because a retired agent's worktree is usually dirty -- that is
        # what being retired mid-turn means -- and herdr refuses a dirty removal
        # with `dirty_worktree_requires_force`. Without it REAP would fail on
        # exactly the worktrees it exists to clean up. `git worktree remove`
        # deletes the checkout, never the branch, so the work is still on
        # `fleet/<n>-<slug>` afterwards.
        self._run("herdr", "worktree", "remove", "--workspace", workspace, "--force", "--json")
        self.workspaces.pop(task, None)
        self.panes.pop(task, None)
        self.worktrees.pop(task, None)

    def _workspace_of(self, task: int) -> str | None:
        """A worktree this process did not create -- after a daemon restart, or
        an orphan whose task is no longer live. Found by asking herdr rather
        than from memory, for the same reason task identity is a path: memory
        does not survive a restart and the checkout does.

        `.get("worktree") or {}` and not `ws["worktree"]`: most workspaces in a
        real listing are ordinary ones with no worktree at all, and the source
        repo's own workspace (opened as a side effect of `worktree create
        --cwd`) has a checkout outside the worktree root. `task_of` rejects
        both.
        """
        listed = self._json("herdr", "workspace", "list")
        for workspace in (listed.get("result") or {}).get("workspaces", []):
            checkout = (workspace.get("worktree") or {}).get("checkout_path")
            if checkout and task_of(checkout, self.root) == task:
                return workspace.get("workspace_id")
        return None

    def _checkout_of(self, task: int) -> Path | None:
        """The git-level view, which `workspace list` cannot give.

        A worktree whose herdr workspace has been closed is gone from
        `workspace list` -- it is not a workspace any more -- but `herdr
        worktree list --cwd <repo> --json` still lists the checkout, with
        `open_workspace_id` simply absent. That difference is the only way to
        tell "nothing to remove" from "a checkout with nothing to remove it
        through", and it was captured live by creating a worktree and closing
        its workspace (fixtures/herdr/worktree-list-orphan.json).

        `--cwd self.repo_root` because `worktree list` is scoped to one repo:
        without it, herdr answers for whatever repo the daemon's own working
        directory happens to sit in.
        """
        listed = self._json("herdr", "worktree", "list", "--cwd", str(self.repo_root), "--json")
        for worktree in (listed.get("result") or {}).get("worktrees", []):
            path = worktree.get("path")
            if path and task_of(path, self.root) == task:
                return Path(path)
        return None

    # -- agents -------------------------------------------------------------

    def start_agent(self, task: int, role: str, prompt: str) -> None:
        """Start the agent in the task's pane and send it its one prompt.

        Between the start and the prompt we wait up to `settle_ms` for the
        agent to block, and then read its screen. `agent prompt` types the text
        and presses Enter, and Enter answers whatever dialog claude is showing
        with its default: at the trust dialog that is "No, exit", and at a
        one-time settings dialog it applies the setting. So when the agent
        blocked, or its screen shows a dialog, we raise `HerdrError` with the
        screen in the message and send nothing. We never send keys to answer
        the dialog, because each answer is the operator's decision.

        The wait blocks the tick for up to `settle_ms` per start, since a
        clean start never blocks and so always runs the wait out.
        """
        # Checked first, before any herdr call at all: a role the policy layer
        # never routed has no kind and no model to attribute a transcript to.
        # Starting it anyway -- on some default kind -- would produce a running
        # agent that the declared-vs-observed check a later task adds cannot
        # tell apart from one nobody meant to start.
        routed = self.routing.get(role)
        if routed is None:
            raise HerdrError(
                f"role {role!r} has no declared agent; the policy's role/agent "
                "table must name one. Starting it on a default kind would "
                "produce a transcript the fleet cannot attribute to a "
                "declared model."
            )
        kind, model = routed
        spec = self.agent_specs.get(kind)
        if spec is None:
            raise HerdrError(
                f"role {role!r} is routed to agent kind {kind!r}, but "
                f"fleet.toml has no [agents.{kind}] launch config for it."
            )
        pane = self.panes.get(task) or self._pane_of(task)
        # Exported into the pane BEFORE the agent starts: the CLI reads them at
        # the moment a packet is written, and an unset FLEET_AGENT attributes
        # that packet to 'manual' -- indistinguishable from a human at a
        # keyboard, which is what makes it a silent dispatch bug.
        #
        # `pane send-text` and not `agent send-keys`: the agent family addresses
        # a *registered agent*, and before `agent start` there is none, so the
        # live CLI answers `agent_not_found` and the export never lands.
        # send-text types but does not submit, so the Enter below is what
        # actually runs the line.
        self._run(
            "herdr",
            "pane",
            "send-text",
            pane,
            f"export FLEET_ROLE={role} FLEET_AGENT=fleet-{task}",
        )
        self._run("herdr", "pane", "send-keys", pane, "Enter")
        start = [
            "herdr",
            "agent",
            "start",
            f"fleet-{task}",
            "--kind",
            kind,
            "--pane",
            pane,
        ]
        # The separator is not decoration: without it herdr parses
        # `--permission-mode` as one of its own options and the start fails
        # before the CLI is ever launched. The model is appended unconditionally
        # as `[model_flag, model]`, on the CLI side of that separator, rather
        # than interpolated into `spec.args` -- a placeholder inside args is
        # something a config author can forget, and forgetting it would run the
        # operator's default model with no error at all.
        extra = [*spec.args, spec.model_flag, model]
        start += ["--", *extra]
        self._run(*start)
        self._refuse_a_dialog(task)
        # After the start, never before: `agent start` needs a pane sitting at
        # an interactive shell prompt, and `agent prompt` needs an agent herdr
        # has already detected. Reversed, the prompt is typed into a shell.
        self._run("herdr", "agent", "prompt", f"fleet-{task}", prompt)

    def _refuse_a_dialog(self, task: int) -> None:
        """Raise when the new agent is waiting in a dialog.

        `wait --until blocked` answers rc 0 when the agent blocks. When it does
        not block within the timeout herdr exits 1 with code `timeout`
        (measured on tig-adi 2026-12-21), which is the ordinary clean start.
        Any other failure, including `_subprocess`'s own timeout, which has no
        code, says nothing about the agent, so it propagates.
        """
        name = f"fleet-{task}"
        try:
            self._run(
                "herdr",
                "agent",
                "wait",
                name,
                "--until",
                "blocked",
                "--timeout",
                str(self.settle_ms),
            )
        except HerdrError as exc:
            if exc.code != "timeout":
                raise
            blocked = False
        else:
            blocked = True
        screen = self._run(
            "herdr", "agent", "read", name, "--source", "recent", "--lines", str(SCREEN_LINES)
        )
        if blocked or any(marker in screen for marker in DIALOG_MARKERS):
            last = "\n".join(screen.splitlines()[-SCREEN_LINES:])
            raise HerdrError(
                f"agent {name} is waiting in a dialog, so no prompt was sent "
                f"({'herdr reported it blocked' if blocked else 'its screen shows one'}); "
                f"a prompt's Enter would answer it with its default. Answer it by hand once "
                f"(docs/runbook.md#claude-dialogs-on-the-box). Last screen:\n{last}"
            )

    def read_screen(self, task: int) -> str:
        """The last `SCREEN_LINES` lines of the task's agent, or of its pane.

        The pane is the fallback because an agent that has exited is no longer
        a registered agent, and `agent read` then answers `agent_not_found`;
        the pane still holds what it last showed. A task with no workspace has
        no pane either, and then the `agent_not_found` is what propagates, the
        same code `FakeHerdr.read_screen` raises for it.
        """
        try:
            return self._run(
                "herdr",
                "agent",
                "read",
                f"fleet-{task}",
                "--source",
                "recent",
                "--lines",
                str(SCREEN_LINES),
            )
        except HerdrError as exc:
            if exc.code not in AGENT_ABSENT_CODES:
                raise
            absent = exc
        pane = self.panes.get(task)
        if pane is None:
            if (self.workspaces.get(task) or self._workspace_of(task)) is None:
                raise absent
            pane = self._pane_of(task)
        return self._run(
            "herdr", "pane", "read", pane, "--source", "recent", "--lines", str(SCREEN_LINES)
        )

    def _pane_of(self, task: int) -> str:
        """`herdr pane list --workspace <ID>`. There is no `--cwd` on `pane
        list` -- it answers `unknown option: --cwd` and exit 2 -- so a pane is
        reached through its workspace or not at all."""
        workspace = self.workspaces.get(task) or self._workspace_of(task)
        if workspace is None:
            raise HerdrError(f"task {task} has no herdr workspace")
        listed = self._json("herdr", "pane", "list", "--workspace", workspace)
        panes = (listed.get("result") or {}).get("panes", [])
        if not panes:
            raise HerdrError(f"workspace {workspace} for task {task} has no pane")
        return panes[0]["pane_id"]

    def stop_agent(self, task: int) -> None:
        """Stops the agent and leaves the worktree alone.

        Separate from remove_worktree on purpose: a released task's branch holds
        the work it did before it stalled, and fusing the two would delete a
        task's commits every time an agent was released.

        `C-c` twice, both measured rather than assumed. herdr's send-keys takes
        *named* keys: a literal `"\\x03"` is rejected with `invalid_key`, and so
        is `ctrl-c`. And one `C-c` into a live claude left it running and still
        in `herdr agent list`; the second exited it. A stop that silently did
        nothing would be worse than a failing one -- REAP writes the slot off
        while the agent keeps spending.
        """
        self._run("herdr", "agent", "send-keys", f"fleet-{task}", "C-c", "C-c")
