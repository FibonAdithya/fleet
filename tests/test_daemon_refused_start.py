"""A start that `RealHerdr.start_agent` refuses because the agent sits in a
dialog (fleet#3) leaves claude running in that dialog, with its worktree.

herdr reports such an agent as `blocked` (the trust dialog), which fleet reads
as `dirty`, or as `idle` (a one-time settings dialog), which fleet reads as
`done`. A done agent with no packet is left to wait for its packet until the
stall timer, so the next tick's ordinary reap does not cover both. This pins
that `HerdrExecutor._begin` reaps the refused start itself, in the same tick,
whatever herdr says the agent is doing. Review findings on #6.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from conftest import FIXTURE_POLICY
from fleet import policy as policy_module
from fleet.config import load_config
from fleet.daemon import Daemon
from fleet.gh import FakeGh
from fleet.herdr import FakeHerdr, HerdrError
from fleet.herdr_executor import HerdrExecutor
from fleet.runlog import RunLog

T0 = datetime(2026, 8, 18, 2, 0, tzinfo=UTC)
READY = ["fleet:ready", "area:eval", "class:patch", "fleet:auto-ok"]


class DialogHerdr(FakeHerdr):
    """`start_agent` as RealHerdr behaves on a box where claude opens in a
    dialog: the agent exists (herdr lists it as `status`) and the start raises."""

    def __init__(self, status: str) -> None:
        super().__init__()
        self.status = status

    def start_agent(self, task: int, role: str, prompt: str) -> None:
        if task not in self.worktrees:
            raise HerdrError(f"task {task} has no herdr workspace")
        self.add_agent(task, self.status, change_seq=1)
        raise HerdrError(f"agent fleet-{task} is waiting in a dialog; no prompt sent")


@pytest.mark.parametrize("status", ["dirty", "done"], ids=["blocked", "idle"])
def test_a_start_refused_for_a_dialog_is_reaped_with_its_worktree(tmp_path, status):
    """Catches leaving the reap to the next tick's rules: an idle (`done`)
    agent with no packet holds its slot and worktree until `stall_minutes`."""
    cfg = dataclasses.replace(
        load_config(FIXTURE_POLICY),
        answers_dir=tmp_path / "answers",
        runlog_path=tmp_path / "run.jsonl",
    )
    gh, herdr = FakeGh(), DialogHerdr(status)
    executor = HerdrExecutor(herdr, gh, cfg, owner="FibonAdithya")
    daemon = Daemon(
        cfg,
        policy_module.load(cfg),
        gh,
        executor,
        RunLog(cfg.runlog_path, run_id="r1"),
        run_id="r1",
    )
    task = gh.create_issue("t", "b", READY)

    daemon.tick(T0)
    assert any("waiting in a dialog" in f for f in daemon.snapshot.failures)
    assert herdr.agents() == []
    assert task not in herdr.worktrees
    assert task in herdr.stopped

    # The next tick sees a claimed row with no agent and releases it, which
    # burns an attempt: a box that refuses every start escalates at the cap.
    daemon.tick(T0 + timedelta(minutes=1))
    labels = set(gh.get_issue(task)["labels"])
    assert "fleet:claimed" not in labels, labels
