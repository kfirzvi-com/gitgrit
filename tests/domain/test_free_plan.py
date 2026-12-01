"""Free plan rules: the pricing page's numbers and when they bite."""
from app.domain.free_plan import FREE_PLAN


def test_numbers_match_the_pricing_page():
    assert (FREE_PLAN.projects, FREE_PLAN.runs_per_month, FREE_PLAN.history_days) == (3, 3_000, 14)


def test_room_for_a_project_until_the_limit():
    assert FREE_PLAN.has_room_for_project(2)
    assert not FREE_PLAN.has_room_for_project(3)
