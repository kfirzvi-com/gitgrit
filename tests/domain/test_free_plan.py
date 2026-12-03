"""Free plan rules: the pricing page's numbers and when they bite."""
from app.domain.free_plan import FREE_PLAN


def test_numbers_match_the_pricing_page():
    assert (FREE_PLAN.projects, FREE_PLAN.runs_per_month, FREE_PLAN.history_days) == (3, 3_000, 14)


def test_room_for_a_project_until_the_limit():
    assert FREE_PLAN.has_room_for_project(2)
    assert not FREE_PLAN.has_room_for_project(3)


def test_runs_pause_at_the_limit():
    assert not FREE_PLAN.runs_paused(2_999)
    assert FREE_PLAN.runs_paused(3_000)


def test_warning_lines_are_crossed_once():
    assert FREE_PLAN.percent_reached(2_390, 2_400) == 80
    assert FREE_PLAN.percent_reached(2_400, 2_410) is None
    assert FREE_PLAN.percent_reached(2_990, 3_005) == 100
    assert FREE_PLAN.percent_reached(2_000, 3_100) == 100  # one batch over both: the bigger one
    assert FREE_PLAN.percent_reached(10, 20) is None
