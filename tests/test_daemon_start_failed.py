"""The daemon's half of fleet#2: a start the daemon drops is not a failed start.

Kept apart from `test_daemon.py`, which another change edits at the same time.
"""

from __future__ import annotations

from datetime import timedelta

from test_daemon import T0, _daemon, _kinds, cfg  # noqa: F401  (cfg is a fixture)

REVIEW = ["fleet:review", "fleet:attempt-1", "area:eval", "class:patch", "fleet:auto-ok"]


def test_a_continuation_dropped_by_the_unpriced_drain_is_not_a_failed_start(cfg, tmp_path):  # noqa: F811
    """Under an unpriced-model drain the daemon drops every Dispatch and
    Continue that decide returns, but decide has already recorded them in
    `FleetState.started`. Kept, each dropped start reads on the next tick as a
    start that produced no agent, and after `max_attempts` ticks of drain a task
    waiting at REVIEW is escalated for a start that never happened. Catches the
    daemon keeping decide's `started` after dropping the starts."""
    daemon, gh, herdr = _daemon(cfg, tmp_path)
    number = gh.create_issue("Fix LID", "b", REVIEW)
    herdr.unpriced_models = {"no price for model 'claude-new'"}
    for tick in range(daemon.policy.max_attempts + 2):
        daemon.tick(T0 + timedelta(minutes=tick))
    assert "Escalate" not in _kinds(tmp_path)
    assert "fleet:review" in gh.get_issue(number)["labels"]
