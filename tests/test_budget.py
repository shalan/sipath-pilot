# SPDX-License-Identifier: Apache-2.0
"""Resource accounting (plan sections 4 A2 and 16)."""

from __future__ import annotations

import pytest

from pilot.controller.budget import Budget, less, total

LIMITS = {"max_turns": 24, "max_proposals": 6, "max_promotions": 2}


def test_total_adds_member_by_member_and_drops_zeros():
    assert total({"turns": 1}, {"turns": 2, "cpu_seconds": 1.5}, {"trials": 0}) == {
        "turns": 3,
        "cpu_seconds": 1.5,
    }
    with pytest.raises(ValueError):
        total({"favours": 1})


def test_less_never_goes_below_zero():
    assert less({"trials": 2, "promotions": 1}, {"trials": 1, "promotions": 1}) == {"trials": 1}
    with pytest.raises(ValueError):
        less({"trials": 1}, {"trials": 2})


def test_remaining_counts_what_is_charged_and_what_is_reserved():
    budget = Budget(LIMITS, {"turns": 4, "proposals": 1}, {"proposals": 1, "promotions": 1})
    assert budget.remaining() == {"turns": 20, "proposals": 4, "promotions": 1}
    assert budget.exhausted() is None


def test_a_reservation_that_does_not_fit_is_named_by_its_limit():
    budget = Budget(LIMITS, {"promotions": 1}, {"promotions": 1})
    assert budget.shortfall({"proposals": 1, "promotions": 1, "trials": 1}) == "max_promotions"
    assert budget.shortfall({"proposals": 1}) is None
    assert budget.exhausted() == "max_promotions"


def test_actual_cost_above_the_limit_reads_as_zero_not_negative():
    budget = Budget({**LIMITS, "max_cpu_seconds": 100.0}, {"cpu_seconds": 130.5})
    assert budget.remaining()["cpu_seconds"] == 0
    assert budget.exhausted() == "max_cpu_seconds"


def test_unlimited_resources_never_run_out():
    budget = Budget(LIMITS, {"trials": 10_000, "wall_seconds": 1e9})
    assert budget.exhausted() is None and "trials" not in budget.remaining()


def test_the_token_limit_covers_input_and_output_together():
    budget = Budget({**LIMITS, "max_tokens": 1000}, {"tokens_in": 700, "tokens_out": 200})
    assert budget.shortfall({"tokens_out": 100}) is None
    assert budget.shortfall({"tokens_in": 60, "tokens_out": 60}) == "max_tokens"
    assert "tokens_in" not in budget.remaining()
