from __future__ import annotations

from functools import lru_cache
from math import erfc, isfinite, sqrt

from cope.ratings import ELO_LOGISTIC_FACTOR, RatingCommitError, expected_score, fit_tournament_elo


@lru_cache(maxsize=32)
def tournament_los(
    results: tuple[tuple[int, int, str, int], ...],
    comparisons: tuple[tuple[int, int], ...],
) -> dict[int, float]:
    if not results or not comparisons:
        return {}

    import numpy as np

    try:
        ratings = fit_tournament_elo(results)
    except RatingCommitError:
        return {}
    if len(ratings) < 2:
        return {}

    index = {engine: position for position, engine in enumerate(ratings)}
    size = len(index)
    information = np.zeros((size, size))
    score_noise = np.zeros((size, size))
    laplacian = np.array(((1.0, -1.0), (-1.0, 1.0)))
    for white, black, result, count in results:
        if white == black or white not in index or black not in index:
            continue
        first, second = index[white], index[black]
        slot = np.ix_((first, second), (first, second))
        expected = expected_score(ratings[white], ratings[black])
        score = 1.0 if result == '1-0' else 0.0 if result == '0-1' else 0.5
        information[slot] += count * expected * (1.0 - expected) * laplacian
        score_noise[slot] += count * (score - expected) ** 2 * laplacian

    components: dict[int, int] = {}
    for node in range(size):
        if node in components:
            continue
        components[node] = node
        frontier = [node]
        while frontier:
            current = frontier.pop()
            for neighbor in np.flatnonzero(information[current] < 0):
                if neighbor not in components:
                    components[neighbor] = node
                    frontier.append(neighbor)

    try:
        inverse = np.linalg.pinv(information, hermitian=True)
    except np.linalg.LinAlgError:
        return {}
    covariance = inverse @ score_noise @ inverse.T

    values: dict[int, float] = {}
    for engine, opponent in comparisons:
        if engine not in index or opponent not in index:
            continue
        first, second = index[engine], index[opponent]
        if components[first] != components[second]:
            continue
        difference = ELO_LOGISTIC_FACTOR * (ratings[engine] - ratings[opponent])
        variance = float(covariance[first, first] + covariance[second, second] - 2 * covariance[first, second])
        if difference == 0.0:
            values[engine] = 50.0
        elif variance > 0.0 and isfinite(variance):
            values[engine] = 50.0 * erfc(-difference / sqrt(2.0 * variance))
    return values
