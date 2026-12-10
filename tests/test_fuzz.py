"""Seeded property/fuzz tests: random nights and mutated payloads."""
from __future__ import annotations

import pytest

from fuzz import fuzz, mutation_fuzz


@pytest.mark.asyncio
async def test_random_nights_are_order_independent_and_well_formed():
    # ordered vs shuffled delivery must give identical per-seq answers,
    # and every response must respect the schema and balance invariants
    assert await fuzz(nights=5, seed=11) == 0


@pytest.mark.asyncio
async def test_mutated_payloads_never_crash():
    # broken events answer a known error code or a valid response, never a 5xx
    assert await mutation_fuzz(nights=1, per_night=25, seed=12) == 0
