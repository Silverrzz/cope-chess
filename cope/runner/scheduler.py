from __future__ import annotations

import random
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from cope.core.models import (
    GauntletFormatOptions,
    KnockoutFormatOptions,
    RoundRobinFormatOptions,
    SwissFormatOptions,
    TournamentConfig,
    TournamentFormat,
)
from cope.chat import announce_tournament_started
from cope.tournament.clock_scaling import pin_clock_profile
from cope.tournament.round_robin import round_robin_pair_counts
from cope.db import (
    GameRecord,
    TournamentParticipantGameRemoval,
    TournamentMatchRecord,
    TournamentRecord,
    count_games,
    create_game,
    create_tournament_match,
    finish_tournament_match,
    get_engine,
    get_tournament,
    invalidate_tournament_participant_games,
    list_due_scheduled_tournaments,
    list_games,
    list_suite_opening_ids,
    list_tournament_matches,
    lock_tournament,
    set_tournament_participants,
    set_tournament_status,
)


@dataclass(frozen=True, slots=True)
class TournamentPreparation:
    tournament_id: int
    tournament_name: str
    created_games: int
    skipped_reason: str | None = None


@dataclass(frozen=True, slots=True)
class TournamentAdvance:
    created_games: int = 0
    complete: bool = False


@dataclass(frozen=True, slots=True)
class LiveParticipantAddition:
    tournament: TournamentRecord
    scheduled_games: int


@dataclass(frozen=True, slots=True)
class LiveParticipantRemoval:
    tournament: TournamentRecord
    invalidated: TournamentParticipantGameRemoval
    scheduled_games: int


def add_running_tournament_participant(
    connection: sqlite3.Connection,
    tournament_id: int,
    engine_id: int,
) -> LiveParticipantAddition:
    tournament = _lock_live_roster_tournament(connection, tournament_id, allow_exact_addition=True)
    if engine_id in tournament.config.participants:
        raise ValueError("engine is already participating in this tournament")
    participants = [*tournament.config.participants, engine_id]
    updated = set_tournament_participants(connection, tournament, participants)
    if not _prepare_clock_reference(connection, updated):
        raise ValueError("The added participant needs an artifact-verified benchmark on the tournament's reference hardware")
    if updated.config.format == TournamentFormat.ROUND_ROBIN:
        scheduled_games = _generate_round_robin_participant_games(
            connection,
            updated,
            engine_id,
        )
    else:
        scheduled_games = _generate_gauntlet_participant_games(
            connection,
            updated,
            engine_id,
        )
    return LiveParticipantAddition(
        tournament=updated,
        scheduled_games=scheduled_games,
    )


def remove_running_tournament_participant(
    connection: sqlite3.Connection,
    tournament_id: int,
    engine_id: int,
) -> LiveParticipantRemoval:
    tournament = _lock_live_roster_tournament(connection, tournament_id)
    if engine_id not in tournament.config.participants:
        raise ValueError("engine is not participating in this tournament")
    if len(tournament.config.participants) <= 2:
        raise ValueError("a running tournament must keep at least two participants")
    participants = [
        participant
        for participant in tournament.config.participants
        if participant != engine_id
    ]
    invalidated = invalidate_tournament_participant_games(
        connection,
        tournament.id,
        engine_id,
    )
    hero_engine_id: int | None = None
    scheduled_games = 0
    options = tournament.config.format_options
    if isinstance(options, GauntletFormatOptions) and options.hero_engine_id == engine_id:
        hero_engine_id = participants[0]
    updated = set_tournament_participants(
        connection,
        tournament,
        participants,
        gauntlet_hero_engine_id=hero_engine_id,
    )
    if hero_engine_id is not None:
        scheduled_games = generate_gauntlet_games(connection, updated)
    return LiveParticipantRemoval(
        tournament=updated,
        invalidated=invalidated,
        scheduled_games=scheduled_games,
    )


def _lock_live_roster_tournament(
    connection: sqlite3.Connection,
    tournament_id: int,
    *,
    allow_exact_addition: bool = False,
) -> TournamentRecord:
    tournament = lock_tournament(connection, tournament_id)
    if tournament is None:
        raise ValueError("tournament does not exist")
    from cope.events.duck_vs_fish import odds_event

    if odds_event(connection, tournament_id) is not None:
        raise ValueError("Duck vs Fish odds participants cannot change")
    if tournament.status not in {"running", "paused"}:
        raise ValueError("participants can only be changed while the tournament is running or paused")
    options = tournament.config.format_options
    if isinstance(options, RoundRobinFormatOptions) and options.games_per_engine is not None and not allow_exact_addition:
        raise ValueError("The roster of a round robin with an exact game count is fixed once it starts")
    if tournament.config.format not in {
        TournamentFormat.ROUND_ROBIN,
        TournamentFormat.GAUNTLET,
    }:
        raise ValueError(
            "live participant changes are only available for round-robin and gauntlet tournaments"
        )
    return tournament


def prepare_scheduled_tournaments(
    connection: sqlite3.Connection,
) -> tuple[TournamentPreparation, ...]:
    from cope.events.engine_hand_brain import start_scheduled_hand_brain_events
    from cope.events.secret_queen_competition import start_due_competitions

    prepared: list[TournamentPreparation] = []
    now = datetime.now(UTC).isoformat(timespec="seconds")
    for tournament_id in start_scheduled_hand_brain_events(connection, now):
        tournament = get_tournament(connection, tournament_id)
        prepared.append(TournamentPreparation(tournament.id, tournament.name, 1))
    for tournament_id in start_due_competitions(connection, now):
        tournament = get_tournament(connection, tournament_id)
        prepared.append(TournamentPreparation(tournament.id, tournament.name, len(list_games(connection, tournament_id))))
    for tournament in list_due_scheduled_tournaments(connection, now):
        prepared.append(prepare_tournament(connection, tournament))
    return tuple(prepared)


def prepare_tournament(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> TournamentPreparation:
    current = lock_tournament(connection, tournament.id)
    if current is None or current.status != "scheduled":
        return TournamentPreparation(
            tournament_id=tournament.id,
            tournament_name=tournament.name,
            created_games=0,
            skipped_reason="tournament is no longer scheduled",
        )
    if not _prepare_clock_reference(connection, current):
        return TournamentPreparation(current.id, current.name, 0, "Waiting for exact-build reference benchmarks")
    return _start_tournament(connection, current)


def start_tournament(
    connection: sqlite3.Connection,
    tournament_id: int,
) -> TournamentPreparation:
    tournament = lock_tournament(connection, tournament_id)
    if tournament is None:
        raise ValueError("tournament does not exist")
    if (
        tournament.status not in {"draft", "scheduled"}
        or tournament.started_at is not None
    ):
        raise ValueError("only a draft or unstarted scheduled tournament can be started")
    if not _prepare_clock_reference(connection, tournament):
        raise ValueError("Every managed participant needs an artifact-verified benchmark on the reference hardware")
    return _start_tournament(connection, tournament)


def _prepare_clock_reference(connection, tournament):
    key = tournament.config.clock_reference_hardware_key
    if key is None:
        return True
    engines = {
        engine_id: get_engine(connection, engine_id, tournament_id=tournament.id)
        for engine_id in tournament.config.participants
    }
    if pin_clock_profile(connection, tournament, key, engines) is None:
        return False
    connection.executemany(
        """INSERT INTO control_tournament_builds (tournament_id, engine_version_id, build_hash, engine_spec)
           VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING""",
        [(tournament.id, engine_id, engine.build_hash, engine.model_dump_json()) for engine_id, engine in engines.items()],
    )
    return True


def _start_tournament(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> TournamentPreparation:
    preparation = materialize_tournament_schedule(connection, tournament)
    set_tournament_status(connection, tournament.id, "running")
    running = _refresh_tournament(connection, tournament)
    advance = advance_tournament(connection, running)
    record_games = count_games(connection, tournament.id)
    if record_games:
        announce_tournament_started(
            connection,
            running,
            scheduled_games=record_games,
        )
    return TournamentPreparation(
        tournament_id=tournament.id,
        tournament_name=tournament.name,
        created_games=preparation.created_games + advance.created_games,
    )


def materialize_tournament_schedule(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> TournamentPreparation:
    has_schedule = connection.execute(
        """SELECT EXISTS (SELECT 1 FROM games WHERE tournament_id = ?)
               OR EXISTS (SELECT 1 FROM tournament_matches WHERE tournament_id = ?) AS present""",
        (tournament.id, tournament.id),
    ).fetchone()["present"]
    created_games = 0

    if not has_schedule:
        from cope.events.duck_vs_fish import advance_odds

        odds_created = advance_odds(connection, tournament.id)
        if odds_created is not None:
            created_games = odds_created
        elif tournament.config.format == TournamentFormat.ROUND_ROBIN:
            created_games = generate_round_robin_games(connection, tournament)
        elif tournament.config.format == TournamentFormat.SWISS:
            created_games = generate_swiss_round(connection, tournament, 1)
        elif tournament.config.format == TournamentFormat.KNOCKOUT:
            created_games = generate_knockout_first_round(connection, tournament)
        elif tournament.config.format == TournamentFormat.GAUNTLET:
            created_games = generate_gauntlet_games(connection, tournament)
        else:
            raise ValueError("unsupported tournament format")
    return TournamentPreparation(
        tournament_id=tournament.id,
        tournament_name=tournament.name,
        created_games=created_games,
    )


def advance_tournament(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> TournamentAdvance:
    from cope.events.engine_hand_brain import advance_hand_brain

    hand_brain = advance_hand_brain(connection, tournament)
    if hand_brain is not None:
        return hand_brain
    if tournament.config.format in {TournamentFormat.ROUND_ROBIN, TournamentFormat.GAUNTLET}:
        row = connection.execute(
            """SELECT EXISTS (SELECT 1 FROM games WHERE tournament_id = ?)
                  AND NOT EXISTS (SELECT 1 FROM games WHERE tournament_id = ? AND status <> 'finished') AS complete""",
            (tournament.id, tournament.id),
        ).fetchone()
        return TournamentAdvance(complete=row["complete"])
    if tournament.config.format == TournamentFormat.SWISS:
        return _advance_swiss(connection, tournament)
    if tournament.config.format == TournamentFormat.KNOCKOUT:
        return _advance_knockout(connection, tournament)
    return TournamentAdvance()


def generate_round_robin_games(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> int:
    options = tournament.config.format_options
    if not isinstance(options, RoundRobinFormatOptions):
        raise ValueError("round robin tournament has invalid format options")

    participants = tournament.config.participants
    round_pairings = _round_robin_pairings(participants)
    rounds_per_cycle = len(round_pairings)
    pair_counts = (
        round_robin_pair_counts(participants, options.games_per_engine, options.initial_participants)
        if options.games_per_engine is not None else
        {tuple(sorted(pair)): options.cycles for pairs in round_pairings for pair in pairs}
    )
    opening_ids = _opening_ids(connection, tournament, sum(pair_counts.values()))

    def scheduled_rows():
        opening_offset = 0
        for cycle in range(max(pair_counts.values())):
            for base_round, pairings in enumerate(round_pairings, start=1):
                round_number = base_round + cycle * rounds_per_cycle
                for pair_index, (white, black) in enumerate(pairings, start=1):
                    if cycle >= pair_counts[tuple(sorted((white, black)))]:
                        continue
                    opening = opening_ids[opening_offset % len(opening_ids)] if opening_ids else None
                    opening_offset += 1
                    yield tournament.id, round_number, pair_index, white, black, cycle * 2 + 1, opening
                    yield tournament.id, round_number, pair_index, black, white, cycle * 2 + 2, opening

    connection.copy_rows(
        """COPY games (tournament_id, round, pair_index, white_engine_id, black_engine_id, game_number, opening_id)
           FROM STDIN""",
        scheduled_rows(),
    )
    return 2 * sum(pair_counts.values())


def extend_round_robin_schedule(
    connection: sqlite3.Connection,
    tournament_id: int,
    config: TournamentConfig,
) -> int:
    tournament = lock_tournament(connection, tournament_id)
    if tournament is None or tournament.status not in {"running", "paused"}:
        raise ValueError("Only running or paused round robins can be extended.")
    options = config.format_options
    if config.format != TournamentFormat.ROUND_ROBIN or not isinstance(options, RoundRobinFormatOptions):
        raise ValueError("Only round robins support a live exact game count.")
    if options.games_per_engine is None or options.initial_participants is not None:
        raise ValueError("Choose an exact game count for every current participant.")
    excluded = {"concurrency", "exclude_from_all_workers", "format_options"}
    if config.model_dump(exclude=excluded) != tournament.config.model_dump(exclude=excluded):
        raise ValueError("The participants and game settings must remain unchanged when extending the schedule.")
    expected = round_robin_pair_counts(config.participants, options.games_per_engine)
    existing = {}
    for row in connection.execute(
        """SELECT white_engine_id, black_engine_id, COUNT(*) AS count,
                  SUM(CASE WHEN record_eligible = 0 THEN 1 ELSE 0 END) AS invalid
           FROM games WHERE tournament_id = ? GROUP BY white_engine_id, black_engine_id""",
        (tournament_id,),
    ):
        if row["invalid"]:
            raise ValueError("Schedules containing invalidated games cannot be extended here.")
        pair = (int(row["white_engine_id"]), int(row["black_engine_id"]))
        if tuple(sorted(pair)) not in expected:
            raise ValueError("The existing schedule contains a non-participant pairing.")
        existing[pair] = int(row["count"])
    missing = {}
    for (white, black), target in expected.items():
        count = existing.get((white, black), 0)
        if count != existing.get((black, white), 0):
            raise ValueError("Existing pairings must have equal games in both colours.")
        if count > target:
            raise ValueError("This target would remove existing games. Choose a larger game count.")
        missing[white, black] = target - count
    opening_ids = _opening_ids(connection, tournament, sum(missing.values()))
    next_pair_index = {
        int(row["round"]): int(row["next_pair_index"])
        for row in connection.execute(
            "SELECT round, MAX(pair_index) + 1 AS next_pair_index FROM games WHERE tournament_id = ? GROUP BY round",
            (tournament_id,),
        )
    }
    round_pairings = _round_robin_pairings(config.participants)

    def scheduled_rows():
        opening_offset = 0
        for cycle in range(max(expected.values())):
            for base_round, pairings in enumerate(round_pairings, start=1):
                round_number = base_round + cycle * len(round_pairings)
                for white, black in pairings:
                    pair = tuple(sorted((white, black)))
                    if not existing.get((white, black), 0) <= cycle < expected[pair]:
                        continue
                    pair_index = next_pair_index.get(round_number, 1)
                    next_pair_index[round_number] = pair_index + 1
                    opening = opening_ids[opening_offset % len(opening_ids)] if opening_ids else None
                    opening_offset += 1
                    yield tournament_id, round_number, pair_index, white, black, cycle * 2 + 1, opening
                    yield tournament_id, round_number, pair_index, black, white, cycle * 2 + 2, opening

    connection.copy_rows(
        """COPY games (tournament_id, round, pair_index, white_engine_id, black_engine_id, game_number, opening_id)
           FROM STDIN""",
        scheduled_rows(),
    )
    connection.execute("UPDATE tournaments SET config = ? WHERE id = ?", (config.model_dump_json(), tournament_id))
    return 2 * sum(missing.values())


def _generate_round_robin_participant_games(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    engine_id: int,
) -> int:
    options = tournament.config.format_options
    if not isinstance(options, RoundRobinFormatOptions):
        raise ValueError("round robin tournament has invalid format options")
    round_pairings = _round_robin_pairings(tournament.config.participants)
    rounds_per_cycle = len(round_pairings)
    pair_counts = (
        {
            pair: count for pair, count in round_robin_pair_counts(
                tournament.config.participants, options.games_per_engine, options.initial_participants,
            ).items() if engine_id in pair
        }
        if options.games_per_engine is not None else
        {tuple(sorted((engine_id, opponent))): options.cycles
         for opponent in tournament.config.participants if opponent != engine_id}
    )
    opening_ids = _opening_ids(connection, tournament, sum(pair_counts.values()))
    next_pair_index = {
        int(row["round"]): int(row["next_pair_index"])
        for row in connection.execute(
            "SELECT round, MAX(pair_index) + 1 AS next_pair_index FROM games WHERE tournament_id = ? GROUP BY round",
            (tournament.id,),
        )
    }

    def scheduled_rows():
        opening_offset = 0
        for cycle_index in range(max(pair_counts.values())):
            for base_round, pairings in enumerate(round_pairings, start=1):
                pairing = next((item for item in pairings if engine_id in item), None)
                if pairing is None or cycle_index >= pair_counts[tuple(sorted(pairing))]:
                    continue
                round_number = base_round + cycle_index * rounds_per_cycle
                pair_index = next_pair_index.get(round_number, 1)
                next_pair_index[round_number] = pair_index + 1
                opening = opening_ids[opening_offset % len(opening_ids)] if opening_ids else None
                opening_offset += 1
                white, black = pairing
                yield tournament.id, round_number, pair_index, white, black, cycle_index * 2 + 1, opening
                yield tournament.id, round_number, pair_index, black, white, cycle_index * 2 + 2, opening

    connection.copy_rows(
        """COPY games (tournament_id, round, pair_index, white_engine_id, black_engine_id, game_number, opening_id)
           FROM STDIN""",
        scheduled_rows(),
    )
    return 2 * sum(pair_counts.values())


def generate_gauntlet_games(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> int:
    options = tournament.config.format_options
    if not isinstance(options, GauntletFormatOptions):
        raise ValueError("gauntlet tournament has invalid format options")

    hero = options.hero_engine_id
    opponents = [engine_id for engine_id in tournament.config.participants if engine_id != hero]
    created_games = 0
    opening_ids = _opening_ids(connection, tournament, options.cycles * len(opponents))
    for cycle_index in range(options.cycles):
        for leg_index in range(2):
            game_number = cycle_index * 2 + leg_index + 1
            for opponent_index, opponent in enumerate(opponents, start=1):
                round_number = (game_number - 1) * len(opponents) + opponent_index
                hero_is_white = (game_number + opponent_index) % 2 == 0
                white, black = (hero, opponent) if hero_is_white else (opponent, hero)
                _create_scheduled_game(
                    connection,
                    tournament,
                    round_number=round_number,
                    pair_index=1,
                    white_engine_id=white,
                    black_engine_id=black,
                    game_number=game_number,
                    opening_offset=cycle_index * len(opponents) + opponent_index - 1,
                    opening_ids=opening_ids,
                )
                created_games += 1
    return created_games


def _generate_gauntlet_participant_games(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    engine_id: int,
) -> int:
    options = tournament.config.format_options
    if not isinstance(options, GauntletFormatOptions):
        raise ValueError("gauntlet tournament has invalid format options")
    hero = options.hero_engine_id
    if engine_id == hero:
        raise ValueError("the gauntlet hero cannot be added as an opponent")
    opponents = [
        participant
        for participant in tournament.config.participants
        if participant != hero
    ]
    opponent_index = opponents.index(engine_id) + 1
    opening_ids = _opening_ids(connection, tournament, options.cycles)
    next_pair_index: dict[int, int] = {}
    for game in list_games(connection, tournament.id):
        next_pair_index[game.round] = max(
            next_pair_index.get(game.round, 1),
            game.pair_index + 1,
        )
    for cycle_index in range(options.cycles):
        for leg_index in range(2):
            game_number = cycle_index * 2 + leg_index + 1
            round_number = (game_number - 1) * len(opponents) + opponent_index
            pair_index = next_pair_index.get(round_number, 1)
            next_pair_index[round_number] = pair_index + 1
            hero_is_white = (game_number + opponent_index) % 2 == 0
            white, black = (hero, engine_id) if hero_is_white else (engine_id, hero)
            _create_scheduled_game(
                connection,
                tournament,
                round_number=round_number,
                pair_index=pair_index,
                white_engine_id=white,
                black_engine_id=black,
                game_number=game_number,
                opening_offset=cycle_index,
                opening_ids=opening_ids,
            )
    return options.cycles * 2


def generate_swiss_round(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    round_number: int,
) -> int:
    options = tournament.config.format_options
    if not isinstance(options, SwissFormatOptions):
        raise ValueError("Swiss tournament has invalid format options")
    if round_number < 1 or round_number > options.rounds:
        return 0

    games = list_games(connection, tournament.id)
    matches = list_tournament_matches(connection, tournament.id)
    points = _swiss_points(tournament, games, matches)
    buchholz = _swiss_buchholz(tournament, games, matches, points)
    seed = {engine_id: index for index, engine_id in enumerate(tournament.config.participants)}
    ranked = sorted(
        tournament.config.participants,
        key=lambda engine_id: (-points[engine_id], -buchholz[engine_id], seed[engine_id]),
    )

    bye: int | None = None
    if len(ranked) % 2:
        previous_byes = {
            match.engine1_id
            for match in matches
            if match.status == "bye" and match.engine2_id is None
        }
        bye = next((engine_id for engine_id in reversed(ranked) if engine_id not in previous_byes), ranked[-1])
        ranked.remove(bye)

    opponents = _opponent_history(games)
    if round_number == 1:
        midpoint = len(ranked) // 2
        pairings = list(zip(ranked[:midpoint], ranked[midpoint:], strict=True))
    else:
        pairings = _swiss_pairings(ranked, points, opponents)

    created_games = 0
    opening_ids = _opening_ids(connection, tournament, len(pairings))
    match_index = 1
    for first, second in pairings:
        white, black = _swiss_colours(first, second, games)
        match_id = create_tournament_match(
            connection,
            tournament_id=tournament.id,
            round=round_number,
            match_index=match_index,
            engine1_id=first,
            engine2_id=second,
        )
        for game_number, (game_white, game_black) in enumerate(
            ((white, black), (black, white)),
            start=1,
        ):
            _create_scheduled_game(
                connection,
                tournament,
                round_number=round_number,
                pair_index=match_index,
                white_engine_id=game_white,
                black_engine_id=game_black,
                match_id=match_id,
                game_number=game_number,
                opening_offset=match_index - 1,
                opening_ids=opening_ids,
            )
            created_games += 1
        match_index += 1

    if bye is not None:
        create_tournament_match(
            connection,
            tournament_id=tournament.id,
            round=round_number,
            match_index=match_index,
            engine1_id=bye,
            engine2_id=None,
            status="bye",
            winner_engine_id=bye,
        )
    return created_games


def generate_knockout_first_round(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> int:
    options = tournament.config.format_options
    if not isinstance(options, KnockoutFormatOptions):
        raise ValueError("knockout tournament has invalid format options")

    participants = tournament.config.participants
    bracket_size = 1
    while bracket_size < len(participants):
        bracket_size *= 2
    seeded = [
        participants[seed_number - 1] if seed_number <= len(participants) else None
        for seed_number in _bracket_seed_order(bracket_size)
    ]
    pairings = [(seeded[index], seeded[index + 1]) for index in range(0, bracket_size, 2)]
    return _create_knockout_round(connection, tournament, 1, pairings)


def _advance_swiss(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> TournamentAdvance:
    options = tournament.config.format_options
    if not isinstance(options, SwissFormatOptions):
        return TournamentAdvance()
    matches = list_tournament_matches(connection, tournament.id)
    if not matches:
        return TournamentAdvance(created_games=generate_swiss_round(connection, tournament, 1))

    current_round = max(match.round for match in matches)
    round_matches = [match for match in matches if match.round == current_round]
    games_by_match = _games_by_match(list_games(connection, tournament.id))
    if any(
        any(game.status != "finished" for game in games_by_match.get(match.id, ()))
        for match in round_matches
        if match.status != "bye"
    ):
        return TournamentAdvance()

    for match in round_matches:
        if match.status != "pending":
            continue
        games = games_by_match.get(match.id, ())
        if not games:
            return TournamentAdvance()
        first_points, second_points = _match_points(match, games)
        winner = (
            match.engine1_id if first_points > second_points
            else match.engine2_id if second_points > first_points
            else None
        )
        finish_tournament_match(connection, match.id, winner_engine_id=winner)

    if current_round >= options.rounds:
        return TournamentAdvance(complete=True)
    created = generate_swiss_round(connection, tournament, current_round + 1)
    return TournamentAdvance(created_games=created)


def _advance_knockout(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> TournamentAdvance:
    options = tournament.config.format_options
    if not isinstance(options, KnockoutFormatOptions):
        return TournamentAdvance()

    total_created = 0
    while True:
        matches = list_tournament_matches(connection, tournament.id)
        if not matches:
            return TournamentAdvance(
                created_games=generate_knockout_first_round(connection, tournament)
            )
        current_round = max(match.round for match in matches)
        round_matches = [match for match in matches if match.round == current_round]
        games = list_games(connection, tournament.id)
        games_by_match = _games_by_match(games)

        waiting = False
        for match in round_matches:
            if match.status != "pending":
                continue
            match_games = games_by_match.get(match.id, ())
            if not match_games or any(game.status != "finished" for game in match_games):
                waiting = True
                continue
            winner, created = _resolve_knockout_match(
                connection,
                tournament,
                match,
                match_games,
                options,
            )
            total_created += created
            if winner is None:
                waiting = True
            else:
                finish_tournament_match(connection, match.id, winner_engine_id=winner)

        round_matches = list_tournament_matches(connection, tournament.id, round=current_round)
        if waiting or any(match.status == "pending" for match in round_matches):
            return TournamentAdvance(created_games=total_created)
        if len(round_matches) == 1:
            return TournamentAdvance(created_games=total_created, complete=True)

        winners = [match.winner_engine_id for match in round_matches]
        if any(winner is None for winner in winners):
            return TournamentAdvance(created_games=total_created)
        next_pairings = [
            (winners[index], winners[index + 1])
            for index in range(0, len(winners), 2)
        ]
        total_created += _create_knockout_round(
            connection,
            tournament,
            current_round + 1,
            next_pairings,
        )


def _create_knockout_round(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    round_number: int,
    pairings: list[tuple[int | None, int | None]],
) -> int:
    options = tournament.config.format_options
    if not isinstance(options, KnockoutFormatOptions):
        raise ValueError("knockout tournament has invalid format options")
    created_games = 0
    pair_index = 1
    opening_ids = _opening_ids(connection, tournament, len(pairings))
    for match_index, (first, second) in enumerate(pairings, start=1):
        entrant = first if first is not None else second
        if entrant is None:
            continue
        is_bye = first is None or second is None
        match_id = create_tournament_match(
            connection,
            tournament_id=tournament.id,
            round=round_number,
            match_index=match_index,
            engine1_id=entrant if first is None else first,
            engine2_id=None if is_bye else second,
            status="bye" if is_bye else "pending",
            winner_engine_id=entrant if is_bye else None,
        )
        if is_bye:
            continue
        assert first is not None and second is not None
        for game_number in range(1, 3):
            white, black = (first, second) if game_number % 2 else (second, first)
            _create_scheduled_game(
                connection,
                tournament,
                round_number=round_number,
                pair_index=pair_index,
                white_engine_id=white,
                black_engine_id=black,
                match_id=match_id,
                game_number=game_number,
                opening_offset=match_index - 1,
                opening_ids=opening_ids,
            )
            pair_index += 1
            created_games += 1
    return created_games


def _resolve_knockout_match(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    match: TournamentMatchRecord,
    games: tuple[GameRecord, ...],
    options: KnockoutFormatOptions,
) -> tuple[int | None, int]:
    armageddon = next((game for game in games if game.tiebreak_kind == "armageddon"), None)
    if armageddon is not None:
        winner = _game_winner(armageddon)
        return (armageddon.black_engine_id if winner is None else winner), 0

    first_points, second_points = _match_points(match, games)
    extra_games = [game for game in games if game.tiebreak_kind == "extra_pair"]
    base_complete = len(games) >= 2
    extra_complete = not extra_games or len(extra_games) % 2 == 0
    if base_complete and extra_complete and first_points != second_points:
        return (match.engine1_id if first_points > second_points else match.engine2_id), 0

    if not base_complete or not extra_complete:
        return None, 0

    created = _append_knockout_games(
        connection,
        tournament,
        match,
        games,
        count=2,
        tiebreak_kind="extra_pair",
    )
    return None, created


def _append_knockout_games(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    match: TournamentMatchRecord,
    games: tuple[GameRecord, ...],
    *,
    count: int,
    tiebreak_kind: str,
) -> int:
    if match.engine2_id is None:
        return 0
    next_game_number = max(game.game_number for game in games) + 1
    tournament_games = list_games(connection, tournament.id)
    round_games = [game for game in tournament_games if game.round == match.round]
    next_pair_index = max((game.pair_index for game in round_games), default=0) + 1
    opening_ids = _opening_ids(connection, tournament, (count + 1) // 2)
    for offset in range(count):
        game_number = next_game_number + offset
        white, black = (
            (match.engine1_id, match.engine2_id)
            if game_number % 2
            else (match.engine2_id, match.engine1_id)
        )
        _create_scheduled_game(
            connection,
            tournament,
            round_number=match.round,
            pair_index=next_pair_index + offset,
            white_engine_id=white,
            black_engine_id=black,
            match_id=match.id,
            game_number=game_number,
            tiebreak_kind=tiebreak_kind,
            opening_offset=offset // 2,
            opening_ids=opening_ids,
        )
    return count


def _create_scheduled_game(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    *,
    round_number: int,
    pair_index: int,
    white_engine_id: int,
    black_engine_id: int,
    match_id: int | None = None,
    game_number: int = 1,
    tiebreak_kind: str | None = None,
    opening_offset: int | None = None,
    opening_ids: tuple[int, ...] | None = None,
) -> int:
    if opening_offset is None:
        opening_offset = 0
    if opening_ids is None:
        opening_ids = _opening_ids(connection, tournament, opening_offset + 1)
    opening_id = opening_ids[opening_offset % len(opening_ids)] if opening_ids else None
    return create_game(
        connection,
        tournament_id=tournament.id,
        round=round_number,
        pair_index=pair_index,
        white_engine_id=white_engine_id,
        black_engine_id=black_engine_id,
        match_id=match_id,
        game_number=game_number,
        tiebreak_kind=tiebreak_kind,
        opening_id=opening_id,
    )


def _swiss_points(
    tournament: TournamentRecord,
    games: tuple[GameRecord, ...],
    matches: tuple[TournamentMatchRecord, ...],
) -> dict[int, float]:
    points = {engine_id: 0.0 for engine_id in tournament.config.participants}
    for game in games:
        if game.result == "1-0":
            points[game.white_engine_id] += 1.0
        elif game.result == "0-1":
            points[game.black_engine_id] += 1.0
        elif game.result == "1/2-1/2":
            points[game.white_engine_id] += 0.5
            points[game.black_engine_id] += 0.5
    for match in matches:
        if match.status == "bye":
            points[match.engine1_id] += 1.0
    return points


def _swiss_buchholz(
    tournament: TournamentRecord,
    games: tuple[GameRecord, ...],
    matches: tuple[TournamentMatchRecord, ...],
    points: dict[int, float],
) -> dict[int, float]:
    buchholz = {engine_id: 0.0 for engine_id in tournament.config.participants}
    for game in games:
        if game.result is None:
            continue
        buchholz[game.white_engine_id] += points[game.black_engine_id]
        buchholz[game.black_engine_id] += points[game.white_engine_id]
    return buchholz


def _opponent_history(games: tuple[GameRecord, ...]) -> dict[int, set[int]]:
    opponents: dict[int, set[int]] = {}
    for game in games:
        opponents.setdefault(game.white_engine_id, set()).add(game.black_engine_id)
        opponents.setdefault(game.black_engine_id, set()).add(game.white_engine_id)
    return opponents


def _swiss_pairings(
    ranked: list[int],
    points: dict[int, float],
    opponents: dict[int, set[int]],
) -> list[tuple[int, int]]:
    rank = {engine_id: index for index, engine_id in enumerate(ranked)}

    def pair(remaining: tuple[int, ...], allow_rematches: bool) -> list[tuple[int, int]] | None:
        if not remaining:
            return []
        first = remaining[0]
        candidates = sorted(
            remaining[1:],
            key=lambda second: (
                second in opponents.get(first, set()),
                abs(points[first] - points[second]),
                abs(rank[first] - rank[second]),
            ),
        )
        for second in candidates:
            if not allow_rematches and second in opponents.get(first, set()):
                continue
            rest = tuple(engine_id for engine_id in remaining[1:] if engine_id != second)
            paired_rest = pair(rest, allow_rematches)
            if paired_rest is not None:
                return [(first, second), *paired_rest]
        return None

    return pair(tuple(ranked), False) or pair(tuple(ranked), True) or []


def _swiss_colours(
    first: int,
    second: int,
    games: tuple[GameRecord, ...],
) -> tuple[int, int]:
    balances = {first: 0, second: 0}
    histories: dict[int, list[str]] = {first: [], second: []}
    for game in games:
        if game.white_engine_id in balances:
            balances[game.white_engine_id] += 1
            histories[game.white_engine_id].append("white")
        if game.black_engine_id in balances:
            balances[game.black_engine_id] -= 1
            histories[game.black_engine_id].append("black")

    def cost(white: int, black: int) -> int:
        value = abs(balances[white] + 1) + abs(balances[black] - 1)
        if histories[white][-1:] == ["white"]:
            value += 2
        if histories[black][-1:] == ["black"]:
            value += 2
        if histories[white][-2:] == ["white", "white"]:
            value += 8
        if histories[black][-2:] == ["black", "black"]:
            value += 8
        return value

    return min(((first, second), (second, first)), key=lambda colours: cost(*colours))


def _match_points(
    match: TournamentMatchRecord,
    games: tuple[GameRecord, ...],
) -> tuple[float, float]:
    first_points = 0.0
    second_points = 0.0
    for game in games:
        if game.tiebreak_kind == "armageddon":
            continue
        if game.result == "1/2-1/2":
            first_points += 0.5
            second_points += 0.5
        elif _game_winner(game) == match.engine1_id:
            first_points += 1.0
        elif _game_winner(game) == match.engine2_id:
            second_points += 1.0
    return first_points, second_points


def _game_winner(game: GameRecord) -> int | None:
    if game.result == "1-0":
        return game.white_engine_id
    if game.result == "0-1":
        return game.black_engine_id
    return None


def _games_by_match(games: tuple[GameRecord, ...]) -> dict[int, tuple[GameRecord, ...]]:
    grouped: dict[int, list[GameRecord]] = {}
    for game in games:
        if game.match_id is not None:
            grouped.setdefault(game.match_id, []).append(game)
    return {
        match_id: tuple(sorted(match_games, key=lambda game: (game.game_number, game.id)))
        for match_id, match_games in grouped.items()
    }


def _bracket_seed_order(size: int) -> list[int]:
    order = [1, 2]
    while len(order) < size:
        mirror = len(order) * 2 + 1
        order = [seed for current in order for seed in (current, mirror - current)]
    return order[:size]


def _round_robin_pairings(participants: list[int]) -> tuple[tuple[tuple[int, int], ...], ...]:
    if len(participants) < 2:
        return ()
    players: list[int | None] = list(participants)
    if len(players) % 2 == 1:
        players.append(None)
    rounds: list[tuple[tuple[int, int], ...]] = []
    player_count = len(players)
    for round_index in range(player_count - 1):
        pairings: list[tuple[int, int]] = []
        for pair_index in range(player_count // 2):
            first = players[pair_index]
            second = players[player_count - 1 - pair_index]
            if first is None or second is None:
                continue
            if (round_index + pair_index) % 2 == 0:
                pairings.append((first, second))
            else:
                pairings.append((second, first))
        rounds.append(tuple(pairings))
        players = [players[0], players[-1], *players[1:-1]]
    return tuple(rounds)


def _opening_ids(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    limit: int,
) -> tuple[int, ...]:
    suite_id = tournament.config.opening_suite_id
    if suite_id is None or limit <= 0:
        return ()
    row = connection.execute(
        "SELECT COALESCE(MAX(position), 0) AS maximum FROM openings WHERE suite_id = ?",
        (suite_id,),
    ).fetchone()
    maximum = int(row["maximum"])
    if maximum <= 0:
        return ()
    return list_suite_opening_ids(
        connection,
        suite_id,
        limit=min(limit, maximum),
        start_position=random.randint(1, maximum),
    )


def _refresh_tournament(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> TournamentRecord:
    current = get_tournament(connection, tournament.id)
    if current is None:
        raise ValueError("tournament does not exist")
    return current
