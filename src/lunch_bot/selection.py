"""Uniform restaurant sampling with cuisine diversity, independent of vote history."""

from __future__ import annotations

import random
from collections import defaultdict
from typing import Optional

from .models import Restaurant


def cuisine_key(cuisine: str | None) -> str:
    """Normalize cuisine labels, keeping unclassified restaurants in one bucket."""
    return (cuisine or "").strip().casefold() or "__unknown__"


def select_candidates(
    restaurants: list[Restaurant],
    n: int = 5,
    *,
    rng: Optional[random.Random] = None,
    exploration_c: float = 1.0,
    optimistic_prior: float = 1.0,
    selected_cuisines: tuple[str | None, ...] = (),
) -> list[Restaurant]:
    """Randomly pick restaurants, visiting unused cuisines before repeating any.

    Cuisines and restaurants within each cuisine are sampled uniformly. After
    every available cuisine has appeared, start another round with the remaining
    restaurants. Explicit inclusions can supply ``selected_cuisines`` so the
    automatic fill first covers cuisines they do not represent.

    Legacy weight arguments are accepted for compatibility but have no effect.
    Vote history and offer counts never affect sampling.
    """
    rng = rng or random.Random()
    by_cuisine: dict[str, list[Restaurant]] = defaultdict(list)
    for restaurant in restaurants:
        if restaurant.active:
            by_cuisine[cuisine_key(restaurant.cuisine)].append(restaurant)

    chosen: list[Restaurant] = []
    used = {cuisine_key(cuisine) for cuisine in selected_cuisines}
    while len(chosen) < n and by_cuisine:
        available = [key for key in by_cuisine if key not in used]
        if not available:
            used.clear()
            available = list(by_cuisine)
        key = rng.choice(available)
        bucket = by_cuisine[key]
        chosen.append(bucket.pop(rng.randrange(len(bucket))))
        used.add(key)
        if not bucket:
            del by_cuisine[key]
    return chosen
