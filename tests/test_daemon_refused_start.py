"""A start that `RealHerdr.start_agent` refuses because the agent sits in a
dialog (fleet#3) leaves claude running in that dialog, with its worktree.

herdr reports such an agent as `blocked`, which fleet reads as `dirty`. This
pins what reaps it: the next tick sees a dirty agent on a claimed row, fails the
task, and the stop removes the agent and the worktree, so a refused start
cannot hold a slot or a checkout. Review finding on #6.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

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
    dialog: the agent exists (herdr lists it, blocked) and the start raises."""

    def start_agent(self, task: int, role: str, prompt: str) -> None:
        if task not in self.worktrees:
            raise HerdrError(f"task {task} has no herdr workspace")
        self.add_agent(task, "dirty", change_seq=1)
        raise HerdrError(f"agent fleet-{task} is waiting in a dialog; no prompt sent")


def test_a_start_refused_for_a_dialog_is_reaped_with_its_worktree(tmp_path):
    cfg = dataclasses.replace(
        load_config(FIXTURE_POLICY),
        answers_dir=tmp_path / "answers",
        runlog_path=tmp_path / "run.jsonl",
    )
    gh, herdr = FakeGh(), DialogHerdr()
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
    assert [a.task for a in herdr.agents()] == [task]

    daemon.tick(T0 + timedelta(minutes=1))
    assert herdr.agents() == []
    assert task not in herdr.worktrees
