"""ScorecardService: telemetry rows to a HarnessScorecard (audit 8 WS7-10)."""

from __future__ import annotations

from reasoner.application.services.scorecard_service import ScorecardService


def _row(preset, phase, cost, duration):
    return {
        "preset": preset,
        "phase": phase,
        "models": None,
        "total_calls": 2,
        "total_cost_usd": cost,
        "total_duration_ms": duration,
        "avg_quality_score": 0.9,
        "quality_passed": 2,
        "quality_failed": 0,
        "fallback_count": 1,
        "total_retries": 0,
    }


class _Store:
    def __init__(self, fail_recovery: bool = False):
        self.windows = []
        self.fail_recovery = fail_recovery

    async def get_scorecard_rows(self, days):
        self.windows.append(days)
        return [
            _row("debate-budget", "phase2", 0.25, 100),
            _row("debate-budget", "phase5", 0.5, 300),
            _row("jury-premium", "phase2", 1.0, 50),
        ]

    async def get_scorecard_fallback_events(self, days):
        return {"debate-budget": [{"from": "a", "to": "b"}]}

    async def get_recovery_count(self, days):
        if self.fail_recovery:
            raise TimeoutError("db slow")
        return {"jury-premium": 3}

    async def get_run_counts(self, days):
        return {"debate-budget": {"total_runs": 4, "completed_runs": 3, "failed_runs": 1}}


async def test_rows_are_grouped_and_summed_per_preset():
    card = await ScorecardService(_Store()).get_scorecard(window_days=7)

    debate, jury = card.presets["debate-budget"], card.presets["jury-premium"]
    assert [pm.phase_name for pm in debate.phase_metrics] == ["phase2", "phase5"]
    assert debate.total_cost_usd == 0.75
    assert debate.total_duration_ms == 400
    assert (debate.total_runs, debate.completed_runs, debate.failed_runs) == (4, 3, 1)
    assert debate.fallback_events == [{"from": "a", "to": "b"}]
    assert debate.phase_metrics[0].model_id == ""
    assert jury.recovery_count == 3
    assert jury.total_runs == 0
    assert (card.total_cost_usd, card.total_runs, card.window_days) == (1.75, 4, 7)


async def test_one_failed_query_degrades_to_empty_not_an_error():
    card = await ScorecardService(_Store(fail_recovery=True)).get_scorecard(window_days=7)
    assert card.presets["jury-premium"].recovery_count == 0
    assert card.total_cost_usd == 1.75


async def test_default_window_comes_from_the_constant():
    from reasoner.core.scorecard_constants import SCORECARD_DEFAULT_WINDOW_DAYS

    store = _Store()
    card = await ScorecardService(store).get_scorecard()
    assert store.windows == [SCORECARD_DEFAULT_WINDOW_DAYS]
    assert card.window_days == SCORECARD_DEFAULT_WINDOW_DAYS


async def test_recovery_is_a_share_of_runs_not_of_fallback_events(tmp_path):
    """One completed run with three fallbacks read 0.333 instead of 1.0."""
    from reasoner.infrastructure.persistence.telemetry_store import TelemetryStore

    store = TelemetryStore(tmp_path / "events.db")
    phase = {"phase_name": "scoring", "cost_usd": 0.01, "duration_ms": 5, "models": ["m"]}
    events = [{"role": "scoring", "actual": "b"}] * 3
    try:
        await store.save_run("ok", "debate-budget", "debate", [phase], events, 0.01)
        card = await ScorecardService(store).get_scorecard()
        assert card.presets["debate-budget"].recovery_ability == 1.0

        await store.save_run("dead", "debate-budget", "debate", [phase], events[:1], 0.0)
        card = await ScorecardService(store).get_scorecard()
        assert card.presets["debate-budget"].recovery_ability == 0.5
    finally:
        store.close()
