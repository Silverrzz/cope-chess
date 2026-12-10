from itertools import combinations


def round_robin_pair_counts(
    participants: list[int],
    games_per_engine: int,
    initial_participants: list[int] | None = None,
) -> dict[tuple[int, int], int]:
    size = len(initial_participants) if initial_participants is not None else len(participants)
    base, extra = divmod(games_per_engine // 2, size - 1)
    counts = {}
    for left, right in combinations(range(size), 2):
        distance = min(right - left, size - (right - left))
        receives_extra = distance <= extra // 2 or (extra % 2 == 1 and distance == size // 2)
        pair = tuple(sorted((participants[left], participants[right])))
        counts[pair] = base + int(receives_extra)
    for index in range(size, len(participants)):
        base, extra = divmod(games_per_engine // 2, index)
        for opponent_index, opponent in enumerate(participants[:index]):
            pair = tuple(sorted((opponent, participants[index])))
            counts[pair] = base + int(opponent_index < extra)
    return counts
